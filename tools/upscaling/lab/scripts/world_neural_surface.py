#!/usr/bin/env python3
"""Reference-anchored neural 2.5D surface, with explicit support and raster diagnostics."""
import os

for _key in ('OMP_NUM_THREADS', 'OPENBLAS_NUM_THREADS', 'MKL_NUM_THREADS', 'NUMEXPR_NUM_THREADS'):
    os.environ[_key] = '2'

import argparse
import hashlib
import json
from pathlib import Path
import resource
import time
import uuid

import cv2
import numpy as np
from scipy.spatial import cKDTree
from scipy.sparse import coo_matrix
from scipy.sparse.csgraph import connected_components

from world_render_check import source_cameras, write_viewer

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_RUN = ROOT / 'data/world-reconstruction/mapanything-train-20261024T082831Z-1509259'


def digest(path):
    h = hashlib.sha256()
    with Path(path).open('rb') as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b''):
            h.update(block)
    return h.hexdigest()


def unproject(depth, intrinsic, pose):
    intrinsic, pose = np.asarray(intrinsic, dtype=float), np.asarray(pose, dtype=float)
    yy, xx = np.indices(depth.shape)
    rays = np.stack((xx, yy, np.ones_like(xx)), -1) @ np.linalg.inv(intrinsic).T
    return (rays * depth[..., None]) @ pose[:3, :3].T + pose[:3, 3]


def project(points, intrinsic, pose):
    intrinsic, pose = np.asarray(intrinsic, dtype=float), np.asarray(pose, dtype=float)
    inverse = np.linalg.inv(pose)
    local = points @ inverse[:3, :3].T + inverse[:3, 3]
    pixel = local @ intrinsic.T
    uv = np.divide(pixel[..., :2], pixel[..., 2:], out=np.full_like(pixel[..., :2], np.nan),
                   where=np.abs(pixel[..., 2:]) > 1e-12)
    return uv, local[..., 2]


def sample_indices(uv, z, shape):
    h, w = shape
    finite = np.isfinite(uv).all(-1) & np.isfinite(z) & (z > 0)
    xy = np.rint(np.where(np.isfinite(uv), uv, -1)).astype(np.int64)
    inside = finite & (xy[..., 0] >= 0) & (xy[..., 0] < w) & (xy[..., 1] >= 0) & (xy[..., 1] < h)
    return np.clip(xy[..., 1], 0, h - 1), np.clip(xy[..., 0], 0, w - 1), inside


def weighted_median(values, weights):
    order = np.argsort(values, axis=0)
    sorted_values = np.take_along_axis(values, order, axis=0)
    sorted_weights = np.take_along_axis(weights, order, axis=0)
    index = np.argmax(np.cumsum(sorted_weights, axis=0) >= weights.sum(axis=0)[None] / 2, axis=0)
    return np.take_along_axis(sorted_values, index[None], axis=0)[0]


def fuse_reference(depths, intrinsics, poses, reference, tolerance=.05):
    depth = depths[reference]
    valid = np.isfinite(depth) & (depth > 0)
    world = unproject(depth, intrinsics[reference], poses[reference])
    yy, xx = np.indices(depth.shape)
    pixel = np.stack((xx, yy), -1)
    values = [np.where(valid, depth, np.inf)]
    weights = [valid.astype(float) * 2]
    support = np.zeros(depth.shape, np.uint16)
    observations = []
    for i, other in enumerate(depths):
        if i == reference:
            continue
        uv, z = project(world, intrinsics[i], poses[i])
        sy, sx, inside = sample_indices(uv, z, depth.shape)
        observed = other[sy, sx]
        visible = valid & inside & np.isfinite(observed) & (observed > 0)
        agreement = visible & (np.abs(observed - z) <= tolerance * z)
        # A source depth must also return to the same reference ray, not just a nearby depth.
        source_world = unproject(other, intrinsics[i], poses[i])[sy, sx]
        back_uv, back_z = project(source_world, intrinsics[reference], poses[reference])
        agreement &= np.linalg.norm(back_uv - pixel, axis=-1) <= 1.5
        agreement &= np.abs(back_z - depth) <= tolerance * depth
        values.append(np.where(agreement, back_z, np.inf))
        weights.append(agreement.astype(float))
        support += agreement
        observations.append({'prediction_index': i, 'consistent_pixels': int(agreement.sum()),
                             'occluded_in_source_pixels': int((visible & (observed < z * (1-tolerance))).sum()),
                             'source_farther_pixels': int((visible & (observed > z * (1+tolerance))).sum())})
    fused = weighted_median(np.stack(values), np.stack(weights))
    fused[~valid] = np.nan
    return fused, support, observations


def grid_faces(depth, valid=None, jump=.10):
    h, w = depth.shape
    ids = np.arange(h * w).reshape(h, w)
    a, b, c, d = ids[:-1, :-1], ids[:-1, 1:], ids[1:, :-1], ids[1:, 1:]
    faces = np.stack((np.stack((a, b, c), -1), np.stack((b, d, c), -1)), -2).reshape(-1, 3)
    z = depth.ravel()[faces]
    keep = np.isfinite(z).all(1) & (z > 0).all(1)
    keep &= np.ptp(z, axis=1) <= jump * np.min(z, axis=1)
    if valid is not None:
        keep &= valid.ravel()[faces].all(1)
    return faces[keep]


def open_extra_mask(mask):
    """Remove sub-three-pixel novel-view ribbons without expanding observed support."""
    opened = cv2.morphologyEx(mask.astype(np.uint8), cv2.MORPH_OPEN, np.ones((3, 3), np.uint8),
                             borderType=cv2.BORDER_CONSTANT, borderValue=0)
    return mask & (opened > 0)


def triangle_quality(points, pixels, intrinsic):
    """Camera-local triangles: physical stretch, longest-edge/altitude, view incidence."""
    edge = np.stack((points[:, 1]-points[:, 0], points[:, 2]-points[:, 1], points[:, 0]-points[:, 2]), 1)
    pixel_edge = np.stack((pixels[:, 1]-pixels[:, 0], pixels[:, 2]-pixels[:, 1], pixels[:, 0]-pixels[:, 2]), 1)
    length = np.linalg.norm(edge, axis=-1)
    focal = np.asarray(intrinsic)[[0, 1], [0, 1]]
    footprint = points[:, :, 2].mean(1)[:, None] * np.linalg.norm(pixel_edge / focal, axis=-1)
    stretch = np.divide(length, footprint, out=np.full_like(length, np.inf), where=footprint > 0).max(1)
    normal = np.cross(edge[:, 0], -edge[:, 2])
    double_area = np.linalg.norm(normal, axis=-1)
    aspect = np.divide(length.max(1)**2, double_area, out=np.full_like(double_area, np.inf), where=double_area > 0)
    center = points.mean(1)
    denominator = double_area * np.linalg.norm(center, axis=-1)
    incidence = np.divide(np.abs(np.sum(normal * center, axis=-1)), denominator,
                          out=np.zeros_like(denominator), where=denominator > 0)
    return stretch, aspect, incidence


def boundary_faces(depth, intrinsic, valid=None, jump=.10, confidence=None, support=None):
    """Trim unsupported boundary noise; never extrapolate across an occluding contour."""
    limits = {'max_edge_pixel_footprints': 6., 'max_edge_over_altitude': 8.,
              'min_normal_view_cosine': .15, 'log_depth_median_residual': .01,
              'silhouette_band_radius_pixels': 1, 'confidence_quantile': .25,
              'thin_fringe_log_depth_tolerance': .015, 'min_same_depth_neighbors_3x3': 4,
              'thin_fringe_confidence_quantile': .5, 'weak_support_below': 2,
              'component_boundary_opening_pixels': 3, 'tiny_edge_component_below_triangles': 8}
    finite = np.isfinite(depth) & (depth > 0)
    if valid is None:
        valid = finite.copy()
    else:
        valid = valid & finite
    safe = np.where(finite, depth, np.median(depth[finite]) if finite.any() else 1.)
    log_depth = np.log(safe)
    derivative = np.zeros(depth.shape)
    dx = np.abs(np.diff(log_depth, axis=1)) * intrinsic[0, 0]
    dy = np.abs(np.diff(log_depth, axis=0)) * intrinsic[1, 1]
    derivative[:, :-1] = np.maximum(derivative[:, :-1], dx)
    derivative[:, 1:] = np.maximum(derivative[:, 1:], dx)
    derivative[:-1] = np.maximum(derivative[:-1], dy)
    derivative[1:] = np.maximum(derivative[1:], dy)
    seed = derivative > limits['max_edge_pixel_footprints']
    band = cv2.dilate(seed.astype(np.uint8), np.ones((3, 3), np.uint8)) > 0
    median = cv2.medianBlur(safe.astype(np.float32), 3)
    irregular = np.abs(np.log(safe / median)) > limits['log_depth_median_residual']
    weak = np.zeros(depth.shape, bool)
    fringe_weak = np.zeros(depth.shape, bool)
    confidence_cutoff = None
    if confidence is not None:
        usable = finite & np.isfinite(confidence)
        if usable.any():
            confidence_cutoff = float(np.quantile(confidence[usable], limits['confidence_quantile']))
            weak |= ~np.isfinite(confidence) | (confidence <= confidence_cutoff)
            fringe_weak |= ~np.isfinite(confidence) | (confidence <= np.quantile(confidence[usable], limits['thin_fringe_confidence_quantile']))
    if support is not None:
        weak |= support < limits['weak_support_below']
        fringe_weak |= support < limits['weak_support_below']
    padded = np.pad(log_depth, 1, mode='edge')
    neighbors = np.zeros(depth.shape, np.uint8)
    for y in range(3):
        for x in range(3):
            neighbors += np.abs(padded[y:y+depth.shape[0], x:x+depth.shape[1]]-log_depth) <= limits['thin_fringe_log_depth_tolerance']
    thin = neighbors < limits['min_same_depth_neighbors_3x3']
    ambiguous = band & valid & ((irregular & weak) | (thin & fringe_weak))
    before = grid_faces(depth, valid, jump)
    faces = before[~ambiguous.ravel()[before].any(1)]
    yy, xx = np.indices(depth.shape)
    pixels = np.stack((xx, yy), -1).reshape(-1, 2)
    points = unproject(depth, intrinsic, np.eye(4)).reshape(-1, 3)
    stretch, aspect, incidence = triangle_quality(points[faces], pixels[faces], intrinsic)
    good = np.ones(len(faces), bool)
    removed = {'ambiguous_boundary': len(before)-len(faces)}
    for name, test in (('stretched_edge', stretch <= limits['max_edge_pixel_footprints']),
                       ('skew_aspect', aspect <= limits['max_edge_over_altitude']),
                       ('grazing_normal', incidence >= limits['min_normal_view_cosine'])):
        removed[name] = int((good & ~test).sum())
        good &= test
    faces = faces[good]
    # Only prune tiny components adjacent to depth edges; preserve separate real surface objects.
    tiny = np.zeros(len(faces), bool)
    spur_faces = np.zeros(len(faces), bool)
    if len(faces):
        edges = np.concatenate((faces[:, :2], faces[:, 1:], faces[:, [2, 0]]))
        graph = coo_matrix((np.ones(len(edges), np.uint8), (edges[:, 0], edges[:, 1])),
                           shape=(depth.size, depth.size)).tocsr()
        count, labels = connected_components(graph, directed=False)
        face_labels = labels[faces[:, 0]]
        sizes = np.bincount(face_labels, minlength=count)
        on_edge = np.zeros(count, bool)
        np.logical_or.at(on_edge, face_labels, band.ravel()[faces].any(1))
        spurs = np.zeros(depth.shape, bool)
        for label in np.unique(face_labels[on_edge[face_labels]]):
            used = np.unique(faces[face_labels == label])
            py, px = np.unravel_index(used, depth.shape)
            y0, y1, x0, x1 = py.min(), py.max()+1, px.min(), px.max()+1
            mask = np.zeros((y1-y0, x1-x0), np.uint8)
            mask[py-y0, px-x0] = 1
            opened = cv2.morphologyEx(mask, cv2.MORPH_OPEN, np.ones((3, 3), np.uint8),
                                     borderType=cv2.BORDER_CONSTANT, borderValue=0)
            spurs[y0:y1, x0:x1] |= (mask > 0) & (opened == 0)
        # Opening is only a removal proposal within weak silhouette bands, never a depth fill.
        spurs &= band & fringe_weak
        spur_faces = spurs.ravel()[faces].any(1)
        tiny = (sizes[face_labels] < limits['tiny_edge_component_below_triangles']) & on_edge[face_labels]
        tiny &= ~spur_faces
    removed['weak_boundary_spur'] = int(spur_faces.sum())
    removed['tiny_edge_component'] = int(tiny.sum())
    retained = ~(tiny | spur_faces)
    faces = faces[retained]
    report = {'thresholds': limits, 'confidence_cutoff': confidence_cutoff,
              'depth_jump_filtered_input_triangles': len(before), 'triangles': len(faces),
              'removed_triangles_sequential': removed, 'ambiguous_pixels_trimmed': int(ambiguous.sum()),
              'thin_fringe_pixels_trimmed': int((ambiguous & thin & fringe_weak).sum()),
              'depth_edge_band_pixels': int(band.sum()),
              'retained_geometry': {'max_edge_pixel_footprints': float(stretch[good][retained].max()) if len(faces) else None,
                  'max_edge_over_altitude': float(aspect[good][retained].max()) if len(faces) else None,
                  'min_normal_view_cosine': float(incidence[good][retained].min()) if len(faces) else None}}
    return faces, ambiguous, report


def rasterize(vertices, colors, faces, intrinsic, pose, shape, supported=None):
    """Integer pixel-center, perspective-correct triangle z-buffer, bounded batches."""
    h, w = shape
    uv, z = project(vertices, intrinsic, pose)
    finite = np.isfinite(uv).all(1) & np.isfinite(z) & (z > 1e-8)
    faces = faces[finite[faces].all(1)]
    p = uv[faces]
    low = np.maximum(np.ceil(p.min(1) - 1e-7), [0, 0]).astype(int)
    high = np.minimum(np.floor(p.max(1) + 1e-7), [w - 1, h - 1]).astype(int)
    extent = np.maximum(high - low + 1, 0)
    counts = extent.prod(1)
    keep = counts > 0
    faces, p, low, extent, counts = [a[keep] for a in (faces, p, low, extent, counts)]
    image = np.zeros((h * w, 3), np.uint8)
    buffer = np.full(h * w, np.inf)
    measured = np.zeros(h * w, bool)
    start = 0
    while start < len(faces):
        end = start + int(np.searchsorted(np.cumsum(counts[start:]), 200000, side='right'))
        end = max(start + 1, end)
        n = counts[start:end]
        tri = np.repeat(np.arange(start, end), n)
        offset = np.arange(n.sum()) - np.repeat(np.cumsum(n) - n, n)
        x = low[tri, 0] + offset % extent[tri, 0]
        y = low[tri, 1] + offset // extent[tri, 0]
        a, b, c = p[tri, 0], p[tri, 1], p[tri, 2]
        determinant = (b[:, 1]-c[:, 1])*(a[:, 0]-c[:, 0]) + (c[:, 0]-b[:, 0])*(a[:, 1]-c[:, 1])
        safe = np.where(np.abs(determinant) > 1e-12, determinant, np.nan)
        wa = ((b[:, 1]-c[:, 1])*(x-c[:, 0]) + (c[:, 0]-b[:, 0])*(y-c[:, 1])) / safe
        wb = ((c[:, 1]-a[:, 1])*(x-c[:, 0]) + (a[:, 0]-c[:, 0])*(y-c[:, 1])) / safe
        bary = np.stack((wa, wb, 1-wa-wb), -1)
        inside = (bary >= -1e-6).all(1)
        reciprocal = bary / z[faces[tri]]
        denominator = reciprocal.sum(1)
        depth = np.divide(1., denominator, out=np.full_like(denominator, np.inf), where=denominator > 0)
        pixel = y*w+x
        good = inside & (depth < buffer[pixel])
        candidates = np.flatnonzero(good)
        order = np.lexsort((depth[candidates], pixel[candidates]))
        winners = candidates[order]
        winners = winners[np.r_[True, np.diff(pixel[winners]) != 0]] if len(winners) else winners
        pix = pixel[winners]
        buffer[pix] = depth[winners]
        rgb = (reciprocal[winners, :, None] * colors[faces[tri[winners]]]).sum(1) / denominator[winners, None]
        image[pix] = np.clip(np.rint(rgb), 0, 255).astype(np.uint8)
        if supported is not None:
            measured[pix] = supported[faces[tri[winners]]].all(1)
        start = end
    return image.reshape(h, w, 3), buffer.reshape(h, w), measured.reshape(h, w)


def write_mesh(output, vertices, colors, faces):
    with (output / 'surface.ply').open('w') as stream:
        stream.write(f'ply\nformat ascii 1.0\nelement vertex {len(vertices)}\n')
        stream.write('property float x\nproperty float y\nproperty float z\nproperty uchar red\nproperty uchar green\nproperty uchar blue\n')
        stream.write(f'element face {len(faces)}\nproperty list uchar int vertex_indices\nend_header\n')
        np.savetxt(stream, np.column_stack((vertices, colors)), fmt=['%.17g']*3 + ['%d']*3)
        np.savetxt(stream, np.column_stack((np.full(len(faces), 3), faces)), fmt='%d')
    with (output / 'surface.obj').open('w') as stream:
        stream.write('# XYZ plus vertex RGB in [0,1]; PLY is the canonical colored mesh.\n')
        np.savetxt(stream, np.column_stack((vertices, colors / 255)), fmt='v %.17g %.17g %.17g %.6f %.6f %.6f')
        np.savetxt(stream, faces + 1, fmt='f %d %d %d')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--run', type=Path, default=DEFAULT_RUN)
    parser.add_argument('--reference-frame', type=int, default=16)
    parser.add_argument('--depth-tolerance', type=float, default=.05)
    parser.add_argument('--discontinuity', type=float, default=.10)
    parser.add_argument('--reference-only', action='store_true')
    parser.add_argument('--no-extra-opening', action='store_true', help='Ablation: keep thin extra-view eligibility masks')
    args = parser.parse_args()
    cv2.setNumThreads(2)
    started = time.monotonic()
    run = args.run.resolve()
    metadata = json.loads((run / 'run.json').read_text())
    if metadata['status'] != 'completed' or metadata['mode'] != 'train':
        raise ValueError('Expected completed training predictions')
    prediction_hash = digest(run / 'predictions.npz')
    expected = metadata.get('artifacts', {}).get('predictions.npz', {}).get('sha256')
    if expected and expected != prediction_hash:
        raise ValueError('Prediction hash mismatch')
    world_hash = digest(run / 'world.npz') if (run / 'world.npz').exists() else None
    expected_world = metadata.get('artifacts', {}).get('world.npz', {}).get('sha256')
    if expected_world and expected_world != world_hash:
        raise ValueError('Fused world hash mismatch')
    with np.load(run / 'predictions.npz', allow_pickle=False) as archive:
        depths = archive['depth_z'][..., 0].astype(float)
        poses, intrinsics, rgb = [archive[k] for k in ('camera_poses', 'intrinsics', 'rgb')]
        source_frames = archive['source_frames']
        raw_world = archive['pts3d']
        confidence = archive['conf']
    if set(source_frames.tolist()) & set(range(11, 16)):
        raise ValueError('Excluded frames 11..15 must not enter geometry')
    reference = int(np.flatnonzero(source_frames == args.reference_frame).item())
    if [s['sourceFrame'] for s in metadata['samples']] != source_frames.tolist():
        raise ValueError('Prediction/source manifest order mismatch')
    shape = depths.shape[1:]
    if rgb.shape != (*depths.shape, 3) or not np.isfinite(poses).all() or not np.isfinite(intrinsics).all():
        raise ValueError('Invalid RGB or cameras')
    if not 0 < args.depth_tolerance < args.discontinuity < 1:
        raise ValueError('Require 0 < depth tolerance < discontinuity < 1')
    output = ROOT / 'data/world-reconstruction' / ('neural-surface-' + time.strftime('%Y%m%dT%H%M%SZ', time.gmtime()) + '-' + uuid.uuid4().hex[:8])
    output.mkdir(mode=0o700)
    fused, support, observations = fuse_reference(depths, intrinsics, poses, reference, args.depth_tolerance)
    world = unproject(fused, intrinsics[reference], poses[reference])
    valid = np.isfinite(world).all(-1) & np.isfinite(rgb[reference]).all(-1) & (fused > 0)
    # Invalid vertices are removed after triangulation. No confidence/non-ambiguity hard mask.
    vertices = world.reshape(-1, 3)
    colors = rgb[reference].reshape(-1, 3)
    original_faces = grid_faces(fused, valid, args.discontinuity)
    _, original_raster_depth, _ = rasterize(vertices, colors, original_faces, intrinsics[reference], poses[reference], shape)
    faces, ambiguous, reference_boundary = boundary_faces(fused, intrinsics[reference], valid, args.discontinuity,
                                                          confidence[reference], support)
    measured = support.ravel() > 0
    origin = np.full(len(vertices), reference, np.int16)
    additions = []
    if not args.reference_only:
        for i in np.argsort(np.abs(source_frames - args.reference_frame)):
            if i == reference:
                continue
            _, existing_depth, _ = rasterize(vertices, colors, faces, intrinsics[i], poses[i], shape)
            candidate = unproject(depths[i], intrinsics[i], poses[i])
            uv, z = project(candidate, intrinsics[reference], poses[reference])
            # Inside-reference additions must reveal a background hidden behind its nearer surface.
            outside = (z > 0) & np.isfinite(uv).all(-1) & ((uv[..., 0] < -1) | (uv[..., 0] > shape[1]) |
                       (uv[..., 1] < -1) | (uv[..., 1] > shape[0]))
            ry, rx, in_reference = sample_indices(uv, z, shape)
            hidden_in_reference = in_reference & np.isfinite(fused[ry, rx]) & (z > fused[ry, rx] * (1 + args.depth_tolerance))
            covered = cv2.dilate(np.isfinite(existing_depth).astype(np.uint8), np.ones((3, 3), np.uint8)) > 0
            allowed = (outside | hidden_in_reference) & ~covered & np.isfinite(candidate).all(-1) & (depths[i] > 0)
            indices = np.flatnonzero(allowed)
            if len(indices):
                tree = cKDTree(vertices[np.isfinite(vertices).all(1)])
                distance, _ = tree.query(candidate.reshape(-1, 3)[indices], workers=2)
                footprint = depths[i].ravel()[indices] / min(intrinsics[i, 0, 0], intrinsics[i, 1, 1])
                allowed.ravel()[indices[distance <= 1.5 * footprint]] = False
            before_opening = int(allowed.sum())
            before_opening_triangles = len(grid_faces(depths[i], allowed, args.discontinuity))
            if not args.no_extra_opening:
                allowed = open_extra_mask(allowed)
            extra_faces, _, extra_boundary = boundary_faces(depths[i], intrinsics[i], allowed, args.discontinuity,
                                                            confidence[i])
            used, inverse = np.unique(extra_faces, return_inverse=True)
            additions.append({'sourceFrame': int(source_frames[i]), 'vertices': len(used), 'triangles': len(extra_faces),
                              'previously_occluded_reference_pixels': int(hidden_in_reference.ravel()[used].sum()),
                              'outside_reference_pixels': int(outside.ravel()[used].sum()),
                              'extra_mask_opening': {'enabled': not args.no_extra_opening, 'kernel_wh': [3, 3],
                                  'eligible_pixels_before': before_opening, 'eligible_pixels_after': int(allowed.sum()),
                                  'removed_pixels': before_opening-int(allowed.sum()),
                                  'eligible_triangles_before': before_opening_triangles,
                                  'eligible_triangles_after': len(grid_faces(depths[i], allowed, args.discontinuity))},
                              'boundary_filter': extra_boundary})
            if not len(used):
                continue
            faces = np.vstack((faces, inverse.reshape(-1, 3) + len(vertices)))
            vertices = np.vstack((vertices, candidate.reshape(-1, 3)[used]))
            colors = np.vstack((colors, rgb[i].reshape(-1, 3)[used]))
            measured = np.r_[measured, np.zeros(len(used), bool)]
            origin = np.r_[origin, np.full(len(used), i, np.int16)]
    # Trimmed/isolated samples must not reappear as spikes when switching the viewer to points.
    keep = np.isfinite(vertices).all(1) & (np.bincount(faces.ravel(), minlength=len(vertices)) > 0)
    remap = np.cumsum(keep) - 1
    faces = remap[faces]
    vertices, colors, measured, origin = [a[keep] for a in (vertices, colors, measured, origin)]
    write_mesh(output, vertices, colors, faces)
    np.savez_compressed(output / 'mesh.npz', vertices=vertices, colors=colors, faces=faces.astype(np.int32))
    cameras = []
    tiles, frames = [], []
    clips = [sample.get('sourceClipHash', '020c1001') for sample in metadata['samples']]
    first_per_clip = {clips.index(clip) for clip in set(clips)}
    for i, source in enumerate(source_frames):
        image, depth, measured_raster = rasterize(vertices, colors, faces, intrinsics[i], poses[i], shape, measured)
        covered = np.isfinite(depth)
        error = np.abs(image.astype(float) - rgb[i]).mean(-1)
        relative = np.abs(depth[covered] - depths[i][covered]) / depths[i][covered]
        row = {'sourceFrame': int(source), 'role': 'reference' if i == reference else 'training_not_heldout',
               'sourceClipHash': clips[i], 'sourceVideoFrame': metadata['samples'][i].get('sourceVideoFrame', int(source)),
               'file': metadata['samples'][i]['file'],
               'raster_coverage': float(covered.mean()), 'remaining_hole_pixels': int((~covered).sum()),
               'multiview_consistent_raster_fraction': float(measured_raster.mean()),
               'inferred_only_raster_fraction': float((covered & ~measured_raster).mean()),
               'covered_rgb_mae_0_255': float(error[covered].mean()) if covered.any() else None,
               'median_relative_predicted_depth_error': float(np.median(relative)) if len(relative) else None}
        frames.append(row)
        prefix = f'frame-{source:03d}'
        cv2.imwrite(str(output / (prefix + '-render.png')), cv2.cvtColor(image, cv2.COLOR_RGB2BGR))
        cv2.imwrite(str(output / (prefix + '-coverage.png')), covered.astype(np.uint8)*255)
        labels = np.zeros_like(image)
        labels[covered & ~measured_raster] = (230, 160, 55)
        labels[measured_raster] = (65, 200, 120)
        cv2.imwrite(str(output / (prefix + '-support.png')), cv2.cvtColor(labels, cv2.COLOR_RGB2BGR))
        if i == reference or int(source) in (0, 10, 26) or i in first_per_clip:
            tile = np.hstack((rgb[i], image, labels))
            tile = cv2.copyMakeBorder(tile, 30, 0, 0, 0, cv2.BORDER_CONSTANT)
            cv2.putText(tile, f'{clips[i]} frame {row["sourceVideoFrame"]}: observed / render ({covered.mean():.1%}) / support', (4, 19),
                        cv2.FONT_HERSHEY_SIMPLEX, .4, (255, 255, 255), 1)
            if i == reference:
                tiles.insert(0, tile)
            else:
                tiles.append(tile)
        inverse = np.linalg.inv(poses[i])
        cameras.append({'image': metadata['samples'][i]['file'], 'sourceFrame': int(source),
                        'sourceClipHash': clips[i], 'sourceVideoFrame': row['sourceVideoFrame'],
                        'role': 'training_reference' if i == reference else 'training',
                        'R': inverse[:3, :3].tolist(), 't': inverse[:3, 3].tolist(), 'K': intrinsics[i].tolist()})
    cv2.imwrite(str(output / 'comparison.png'), cv2.cvtColor(np.vstack(tiles), cv2.COLOR_RGB2BGR))
    virtual_views = []
    virtual_tiles = []
    ref_inverse = np.linalg.inv(poses[reference].astype(float))
    ref_local = vertices @ ref_inverse[:3, :3].T + ref_inverse[:3, 3]
    center = np.median(ref_local, axis=0)
    ref_faces = faces[(origin[faces] == reference).all(1)]
    for degrees in (-15, 15, -35, 35):
        angle = np.deg2rad(degrees)
        rotation = np.array([[np.cos(angle), 0, -np.sin(angle)], [0, 1, 0], [np.sin(angle), 0, np.cos(angle)]])
        virtual_inverse = np.eye(4)
        virtual_inverse[:3, :3] = rotation @ ref_inverse[:3, :3]
        virtual_inverse[:3, 3] = rotation @ ref_inverse[:3, 3] + center - rotation @ center
        virtual_pose = np.linalg.inv(virtual_inverse)
        image, depth, _ = rasterize(vertices, colors, faces, intrinsics[reference], virtual_pose, shape)
        _, baseline_depth, _ = rasterize(vertices, colors, ref_faces, intrinsics[reference], virtual_pose, shape)
        covered = np.isfinite(depth)
        baseline_covered = np.isfinite(baseline_depth)
        virtual_views.append({'yaw_degrees': degrees, 'raster_coverage': float(covered.mean()),
                              'reference_only_raster_coverage': float(baseline_covered.mean()),
                              'newly_covered_pixels_from_observed_extensions': int((covered & ~baseline_covered).sum()),
                              'remaining_hole_pixels': int((~covered).sum()),
                              'interpretation': 'Synthetic orbit with no target photograph or ground-truth depth. Includes unknown FOV borders and disocclusions; uncovered pixels not fabricated.'})
        cv2.imwrite(str(output / f'virtual-yaw-{degrees:+03d}-render.png'), cv2.cvtColor(image, cv2.COLOR_RGB2BGR))
        cv2.imwrite(str(output / f'virtual-yaw-{degrees:+03d}-coverage.png'), covered.astype(np.uint8)*255)
        tile = cv2.copyMakeBorder(image, 30, 0, 0, 0, cv2.BORDER_CONSTANT)
        cv2.putText(tile, f'Synthetic yaw {degrees:+d}: coverage {covered.mean():.1%}; no target/GT', (4, 19),
                    cv2.FONT_HERSHEY_SIMPLEX, .4, (255, 255, 255), 1)
        virtual_tiles.append(tile)
    cv2.imwrite(str(output / 'virtual-orbit.png'), cv2.cvtColor(np.hstack(virtual_tiles), cv2.COLOR_RGB2BGR))
    np.savez_compressed(output / 'diagnostics.npz', reference_depth=fused, original_reference_depth=depths[reference],
                        reference_support_count=support, vertex_multiview_consistent=measured,
                        reference_ambiguous_boundary_mask=ambiguous,
                        vertex_source_prediction_index=origin, source_frames=source_frames,
                        camera_poses=poses, intrinsics=intrinsics)
    viewer_cameras = source_cameras(poses, intrinsics, metadata['samples'], reference, shape[::-1])
    (output / 'cameras.json').write_text(json.dumps({'camera_convention': 'world_to_camera R,t; preserved predicted K',
                                                   'processed_wh': list(shape[::-1]), 'cameras': cameras,
                                                   'viewer_reference_index': reference,
                                                   'viewer_relative_cameras': viewer_cameras}, indent=2) + '\n')
    # Display coordinates only: exported meshes remain in the original model world frame.
    inverse = np.linalg.inv(poses[reference])
    viewer_vertices = vertices @ inverse[:3, :3].T + inverse[:3, 3]
    write_viewer(output, viewer_vertices, colors, faces,
                 title='Dense Neural Scene',
                 note=f'Dense source-frame {args.reference_frame} neural 2.5D surface, with observed field-of-view and disocclusion extensions. Network-inferred visible surfaces, not a full world; unseen backsides are not reconstructed. Arbitrary scale. Initial perspective uses the preserved reference camera.',
                  intrinsics=intrinsics[reference], image_wh=shape[::-1], cameras=viewer_cameras)
    viewer = output / 'viewer.html'
    html = viewer.read_text()
    html = html.replace('Excluded Observations', 'Training Observations (Not Heldout)')
    html = html.replace('Original / rendered surface / supported overlay. Black in the middle column means missing geometry, not black scenery.',
                        'Observed RGB / triangle render / support labels. Green: agrees with another training prediction; amber: network-inferred only. Black: no rasterized geometry. Consistency is not measured ground-truth depth.')
    html = html.replace('Five excluded frames compared with the rendered partial surface', 'Training views and raster coverage/support masks')
    html = html.replace('</section>', '</section><section><h2>Synthetic Orbit / Unknown Regions</h2><p>Plus/minus 15 and 35 degrees, no target photograph or ground truth. Stretched/grazing boundary triangles are removed, not capped or filled. Newly exposed unsupported regions stay empty.</p><img src="virtual-orbit.png" alt="Synthetic orbit showing cleaned silhouettes and remaining unknown regions"></section>')
    angle_buttons = ''.join(f'<button data-yaw="{angle}">Yaw {angle:+d} deg</button>' for angle in (-35, -15, 15, 35))
    html = html.replace('<button id="reset">Reset View</button>', '<button id="reset">Reset View</button>' + angle_buttons)
    marker = 'onresize=draw;draw();window.meshViewer='
    if marker not in html:
        raise ValueError('Parent viewer control interface changed')
    html = html.replace(marker, "document.querySelectorAll('[data-yaw]').forEach(button=>button.onclick=()=>{yaw=Number(button.dataset.yaw)*Math.PI/180;pitch=0;zoom=1;draw()});" + marker)
    viewer.write_text(html)
    original = depths[reference][valid]
    reconstructed_raw = unproject(depths[reference], intrinsics[reference], poses[reference])
    world_error = np.linalg.norm(reconstructed_raw - raw_world[reference], axis=-1)
    raw_uv, _ = project(raw_world[reference], intrinsics[reference], poses[reference])
    yy, xx = np.indices(shape)
    raw_pixel_error = np.linalg.norm(raw_uv - np.stack((xx, yy), -1), axis=-1)
    edges = np.concatenate((faces[:, :2], faces[:, 1:], faces[:, [2, 0]]))
    graph = coo_matrix((np.ones(len(edges), np.uint8), (edges[:, 0], edges[:, 1])),
                       shape=(len(vertices), len(vertices))).tocsr()
    component_count, component_labels = connected_components(graph, directed=False)
    sizes = np.bincount(component_labels)
    referenced = np.unique(faces)
    face_component_sizes = np.bincount(component_labels[referenced], minlength=component_count)
    # A small lateral camera translation produces spatially varying disparity for nonplanar depth.
    delta = .03 * float(np.median(original))
    shift = intrinsics[reference, 0, 0] * delta / fused[valid]
    vertex_clips = np.asarray(clips)[origin]
    face_clips = vertex_clips[faces[:, 0]]
    clip_coverage = []
    for clip in sorted(set(clips)):
        rows = [row for row in frames if row['sourceClipHash'] == clip]
        values = [row['raster_coverage'] for row in rows]
        clip_coverage.append({'sourceClipHash': clip, 'views': len(rows),
                              'raster_coverage_min_mean_max': [min(values), float(np.mean(values)), max(values)],
                              'mesh_vertices': int((vertex_clips == clip).sum()),
                              'mesh_triangles': int((face_clips == clip).sum())})
    report = {'status': 'completed', 'output': str(output), 'input_run': str(run),
              'input_sha256': {'predictions.npz': prediction_hash, 'run.json': digest(run / 'run.json'),
                                'script': digest(__file__)},
              'input_world': {'source_kind': metadata.get('source_kind', 'Neural prediction run'),
                  'world_npz_sha256': world_hash, 'fused_points': metadata.get('fused_points'),
                  'accepted_runs': metadata.get('accepted_runs'), 'alignments': metadata.get('alignments'),
                  'mesh_coordinate_frame': 'Same common world coordinates as input canonical predictions and world.npz, when present.',
                  'method_caveat': 'Mesh constructed from aligned dense depth maps and preserved cameras, not a triangulation of every voxel-fused point.'},
              'reference': {'sourceFrame': args.reference_frame, 'prediction_index': reference,
                            'sample': metadata['samples'][reference], 'processed_wh': list(shape[::-1])},
              'method': 'Dense reference rays; weight-2 reference plus weight-1 visibility/roundtrip-consistent source depths; weighted median. Reference prediction retained without confidence masking. Extra triangles only uncovered in the current source-view mesh, spatially separated, and either outside reference FOV or hidden behind nearer reference geometry. Relative depth-jump triangle filter.',
              'thresholds': {'relative_depth_agreement': args.depth_tolerance, 'roundtrip_pixels': 1.5,
                             'relative_triangle_depth_jump': args.discontinuity, 'duplicate_pixel_footprints': 1.5},
              'vertices': len(vertices), 'triangles': len(faces), 'reference_finite_fraction': float(valid.mean()),
              'reference_mesh_vertices': int((origin == reference).sum()),
              'boundary_filter': {'reference': reference_boundary,
                  'original_reference_raster_coverage': float(np.isfinite(original_raster_depth).mean()),
                  'filtered_reference_raster_coverage': frames[reference]['raster_coverage'],
                  'reference_coverage_loss_percentage_points': float((np.isfinite(original_raster_depth).mean()-frames[reference]['raster_coverage'])*100),
                  'policy': 'Physical edge/pixel-footprint, 3D triangle aspect and normal/view-incidence limits on every view; local-median depth irregularity only trimmed in a one-pixel silhouette band when confidence or consistency is weak. Tiny edge-linked components only. No caps, walls, curtains or unknown-region fill.'},
              'reference_multiview_consistent_fraction': float(((support > 0) & valid).mean()),
              'reference_inferred_only_fraction': float(((support == 0) & valid).mean()),
              'reference_support_histogram': {str(k): int((support == k).sum()) for k in np.unique(support)},
              'reference_depth_percentiles_0_5_50_95_100': np.percentile(fused[valid], [0, 5, 50, 95, 100]).tolist(),
              'depth_standard_deviation_over_mean': float(np.std(fused[valid]) / np.mean(fused[valid])),
              'raw_worldpoint_unprojection_error_max': float(np.nanmax(world_error)),
              'raw_worldpoint_unprojection_error_p50_p95': np.nanpercentile(world_error, [50, 95]).tolist(),
              'raw_worldpoint_unprojection_error_over_depth_p50_p95': np.nanpercentile(world_error / depths[reference], [50, 95]).tolist(),
              'raw_worldpoint_pinhole_reprojection_error_pixels_p50_p95_max': np.nanpercentile(raw_pixel_error, [50, 95, 100]).tolist(),
              'ray_model': 'Predicted z-depth reparameterized on preserved predicted K pinhole rays and camera poses. Raw pts3d rays are not exactly the pinhole fit; residuals reported, not silently treated as exact. No SfM camera substitution.',
              'viewer': 'Offline parent WebGL viewer with perspective reference-K opening view; orbit around surface median, zoom via projection scale. Display vertices transformed to reference camera coordinates only; PLY/OBJ remain in original model world coordinates.',
              'connectivity': {'components_including_isolated_vertices': int(component_count),
                  'triangle_components': int((face_component_sizes > 0).sum()),
                  'isolated_vertices': int((sizes == 1).sum()),
                  'largest_component_vertices': int(sizes.max()),
                  'largest_component_vertex_fraction': float(sizes.max() / len(vertices)),
                  'largest_component_fraction_of_triangle_referenced_vertices': float(face_component_sizes.max() / len(referenced))},
              'synthetic_lateral_parallax': {'camera_translation_arbitrary_units': delta,
                  'disparity_pixels_p5_p50_p95': np.percentile(shift, [5, 50, 95]).tolist(),
                  'interpretation': 'Numerical depth-dependent disparity, not ground-truth motion validation'},
              'fusion_views': observations, 'extensions': additions, 'frames': frames, 'synthetic_orbit': virtual_views,
              'clip_coverage': clip_coverage,
              'extra_mask_opening': {'enabled': not args.no_extra_opening, 'kernel_wh': [3, 3],
                  'removed_eligible_pixels_total': sum(row['extra_mask_opening']['removed_pixels'] for row in additions),
                  'policy': 'Opening is removal-only on ALL extra eligibility masks after visibility/duplicate rejection, never on reference support. Broad regions retained; thin ribbons removed regardless of confidence. No unknown fill.'},
              'heldout': {'evaluated': False, 'reason': 'Frames 11..15 excluded from neural predictions; parent will render using separately localized neural cameras.'},
              'limitations': 'Visible 2.5D neural surface, not full 3D world. No unseen backsides, voxel-box filling or inpainting. Multiview-consistent means agreement among network predictions, not measured depth. Reference colors intentionally retained; training render accuracy is not independent validation. Conservative extensions may leave seams and heldout disocclusion holes. Original predicted cameras/calibration and arbitrary scale are not ground truth.',
              'threads': 2, 'elapsed_seconds': time.monotonic()-started,
              'peak_rss_mib': resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024}
    report['artifacts'] = {p.name: {'bytes': p.stat().st_size, 'sha256': digest(p)} for p in output.iterdir()}
    (output / 'report.json').write_text(json.dumps(report, indent=2, allow_nan=False) + '\n')
    print(json.dumps({'output': str(output), 'reference': frames[reference], 'vertices': len(vertices),
                      'triangles': len(faces), 'peak_rss_mib': report['peak_rss_mib']}, indent=2), flush=True)


if __name__ == '__main__':
    main()

#!/usr/bin/env python3
"""Observed-Z scalable TSDF fusion; no caps, extrapolation, or hidden backplanes."""
import os

for _key in ('OMP_NUM_THREADS', 'OPENBLAS_NUM_THREADS', 'MKL_NUM_THREADS', 'NUMEXPR_NUM_THREADS'):
    os.environ[_key] = '2'

import argparse
import gc
import hashlib
import json
from pathlib import Path
import resource
import shutil
import time
import uuid

import cv2
import numpy as np
import open3d as o3d

from world_neural_surface import digest, project, rasterize, sample_indices, write_mesh
from world_render_check import orbit_camera, source_cameras, write_viewer

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_RUN = ROOT / 'data/world-reconstruction/merged-world-20261024T092600Z-6a3f9ba2'


def clean_depth(depth, jump=.10):
    """Invalidate only the two samples straddling a sharp depth jump."""
    valid = np.isfinite(depth) & (depth > 0)
    boundary = np.zeros(depth.shape, bool)
    for axis in (0, 1):
        a = (slice(None, -1), slice(None)) if axis == 0 else (slice(None), slice(None, -1))
        b = (slice(1, None), slice(None)) if axis == 0 else (slice(None), slice(1, None))
        with np.errstate(invalid='ignore'):
            discontinuity = valid[a] & valid[b] & (np.abs(depth[a]-depth[b]) > jump*np.minimum(depth[a], depth[b]))
        boundary[a] |= discontinuity
        boundary[b] |= discontinuity
    return np.ascontiguousarray(np.where(valid & ~boundary, depth, 0), dtype=np.float32)


def sample_support_depth(depth, uv, z, mode='nearest', jump=.10):
    """Interpolate inverse Z only inside a valid continuous native 2x2 footprint."""
    if mode == 'nearest':
        y, x, valid = sample_indices(uv, z, depth.shape)
        sampled = depth[y, x]
        return sampled, valid & np.isfinite(sampled) & (sampled > 0)
    if mode != 'bilinear-inverse':
        raise ValueError('Unknown support sampling mode')
    h, w = depth.shape
    safe_uv = np.where(np.isfinite(uv), uv, 0)
    x = np.clip(np.floor(safe_uv[:, 0]), 0, w-2).astype(np.int32)
    y = np.clip(np.floor(safe_uv[:, 1]), 0, h-2).astype(np.int32)
    valid = np.isfinite(uv).all(1) & np.isfinite(z) & (z > 0)
    valid &= (uv[:, 0] >= 0) & (uv[:, 0] < w-1) & (uv[:, 1] >= 0) & (uv[:, 1] < h-1)
    native = np.stack((depth[y, x], depth[y, x+1], depth[y+1, x], depth[y+1, x+1]), 1)
    valid &= np.isfinite(native).all(1) & (native > 0).all(1)
    minimum, maximum = native.min(1), native.max(1)
    valid &= (maximum-minimum) <= jump*minimum
    dx, dy = safe_uv[:, 0]-x, safe_uv[:, 1]-y
    weights = np.stack(((1-dx)*(1-dy), dx*(1-dy), (1-dx)*dy, dx*dy), 1)
    inverse = np.divide(1., native, out=np.zeros_like(native, dtype=np.float64), where=np.isfinite(native) & (native > 0))
    reciprocal = np.sum(weights*inverse, axis=1)
    sampled = np.divide(1., reciprocal, out=np.zeros(len(uv)), where=valid & (reciprocal > 0))
    return sampled, valid & (sampled > 0)


def red_component_stats(vertices, colors, faces):
    """Color-selected diagnostic only, not an object identity or carving rule."""
    color = colors.astype(float)
    red = (color[:, 0] > 80) & (color[:, 1] < 100) & (color[:, 0] > 2*color[:, 1]) & (color[:, 0] > 2*color[:, 2])
    red_faces = faces[red[faces].all(1)]
    if not len(red_faces):
        return dict(red_vertices=int(red.sum()), red_triangles=0, components=0)
    mesh = o3d.geometry.TriangleMesh(o3d.utility.Vector3dVector(vertices), o3d.utility.Vector3iVector(red_faces))
    _, counts, areas = mesh.cluster_connected_triangles()
    return dict(red_vertices=int(red.sum()), red_triangles=len(red_faces), components=len(counts),
                largest_component_triangles=sorted(map(int, counts), reverse=True)[:20],
                largest_component_areas=sorted(map(float, areas), reverse=True)[:20],
                color_rule='R>80, G<100, R>2G and R>2B; all three face vertices. Not semantic cap labels.')


def component_stats(vertices, faces):
    mesh = o3d.geometry.TriangleMesh(o3d.utility.Vector3dVector(vertices), o3d.utility.Vector3iVector(faces))
    _, counts, _ = mesh.cluster_connected_triangles()
    return dict(count=len(counts), largest_triangle_counts=sorted(map(int, counts), reverse=True)[:20])


def observed_support(z,sampled,inside,voxel,relative=0.):
    return (inside & np.isfinite(z) & (z>0) & np.isfinite(sampled) & (sampled>0) &
            (np.abs(z-sampled)<=np.maximum(1.5*voxel,relative*sampled)))


def fuse(depths, rgb, intrinsics, poses, voxel, depth_max, trunc_voxels=4., jump=.10,
         support_sampling='nearest', diagnostics=None, support_relative=0.):
    if voxel <= 0 or depth_max <= 0 or trunc_voxels <= 0:
        raise ValueError('Positive voxel, depth maximum and truncation required')
    if not 0 <= support_relative <= .05:
        raise ValueError('Relative support tolerance must be between zero and five percent')
    volume = o3d.pipelines.integration.ScalableTSDFVolume(
        voxel_length=voxel, sdf_trunc=voxel*trunc_voxels,
        color_type=o3d.pipelines.integration.TSDFVolumeColorType.RGB8,
        volume_unit_resolution=16, depth_sampling_stride=1)
    h, w = depths.shape[1:]
    counts = []
    for depth, color, K, pose in zip(depths, rgb, intrinsics, poses):
        observed = clean_depth(depth, jump)
        observed[observed > depth_max] = 0
        counts.append(int(np.count_nonzero(observed)))
        image = o3d.geometry.RGBDImage.create_from_color_and_depth(
            o3d.geometry.Image(np.ascontiguousarray(color, dtype=np.uint8)),
            o3d.geometry.Image(observed), depth_scale=1., depth_trunc=depth_max,
            convert_rgb_to_intensity=False)
        calibration = o3d.camera.PinholeCameraIntrinsic(w, h, K[0, 0], K[1, 1], K[0, 2], K[1, 2])
        volume.integrate(image, calibration, np.linalg.inv(pose))
    mesh = volume.extract_triangle_mesh()
    vertices = np.asarray(mesh.vertices).copy()
    colors = np.clip(np.rint(np.asarray(mesh.vertex_colors)*255), 0, 255).astype(np.uint8)
    faces = np.asarray(mesh.triangles).copy()
    del mesh, volume
    gc.collect()
    if not len(faces):
        raise ValueError('Empty TSDF extraction')
    # Removal-only guard: every retained vertex must be near an actual observed Z.
    # This excludes zero crossings in a truncation band unsupported by a depth sample.
    supported = np.zeros(len(vertices), bool)
    nearest_supported = np.zeros(len(vertices), bool)
    for depth, K, pose in zip(depths, intrinsics, poses):
        observed = clean_depth(depth, jump)
        uv, z = project(vertices, K, pose)
        sampled, inside = sample_support_depth(observed, uv, z, support_sampling, jump)
        supported |= observed_support(z,sampled,inside & (sampled<=depth_max),voxel,support_relative)
        if support_sampling != 'nearest':
            nearest, nearest_valid = sample_support_depth(observed, uv, z)
            nearest_supported |= observed_support(z,nearest,nearest_valid & (nearest<=depth_max),voxel,support_relative)
    if support_sampling == 'nearest':
        nearest_supported = supported
    keep_faces = supported[faces].all(1)
    nearest_faces = nearest_supported[faces].all(1)
    removed = int((~keep_faces).sum())
    red = red_component_stats(vertices, colors, faces)
    red_selected = (colors[:, 0] > 80) & (colors[:, 1] < 100) & (colors[:, 0].astype(float) > 2.*colors[:, 1]) & (colors[:, 0].astype(float) > 2.*colors[:, 2])
    red_faces = red_selected[faces].all(1)
    report = {'retained_depth_pixels_per_view': counts, 'raw_triangles': len(keep_faces),
              'raw_vertices': len(vertices), 'raw_geometry_sha256': geometry_hash(vertices, faces),
              'support_sampling': support_sampling, 'nearest_retained_triangles': int(nearest_faces.sum()),
              'selected_retained_triangles': int(keep_faces.sum()),
              'nearest_lost_triangles': int((~nearest_faces).sum()),
              'selected_lost_triangles': removed,
              'nearest_lost_but_selected_retained_triangles': int((~nearest_faces & keep_faces).sum()),
              'nearest_retained_but_selected_lost_triangles': int((nearest_faces & ~keep_faces).sum()),
              'raw_red_components': red,
              'nearest_red_components': red_component_stats(vertices, colors, faces[nearest_faces]),
              'selected_red_components_before_recolor': red_component_stats(vertices, colors, faces[keep_faces]),
              'raw_connectivity': component_stats(vertices, faces),
              'nearest_connectivity': component_stats(vertices, faces[nearest_faces]),
              'selected_connectivity': component_stats(vertices, faces[keep_faces]),
              'red_triangles_lost_nearest': int((red_faces & ~nearest_faces).sum()),
              'red_triangles_lost_selected': int((red_faces & ~keep_faces).sum()),
              'unobserved_band_triangles_removed': removed,
               'vertex_observed_z_tolerance_voxels': 1.5,
               'vertex_observed_z_relative_tolerance': support_relative,
               'sampling_policy': 'Bilinear-inverse requires four cleaned finite positive samples and a continuous footprint. Support tolerance=max(1.5 voxels, declared relative tolerance*observed Z). Relative tolerance defaults to zero. No new raw TSDF faces, geometry movement, or unknown-pixel fill.'}
    if diagnostics is not None:
        diagnostics.update(raw_vertices=vertices, raw_faces=faces, raw_colors=colors,
                           selected_supported=supported, nearest_supported=nearest_supported,
                           selected_face_mask=keep_faces, nearest_face_mask=nearest_faces)
    faces = faces[keep_faces]
    used, remap = np.unique(faces, return_inverse=True)
    if diagnostics is not None:
        diagnostics['retained_raw_vertex_index'] = used
    return vertices[used], colors[used], remap.reshape(-1, 3).astype(np.int32), report


def geometry_stats(vertices, colors, faces, voxel):
    mesh = o3d.geometry.TriangleMesh(o3d.utility.Vector3dVector(vertices), o3d.utility.Vector3iVector(faces))
    labels, counts, areas = mesh.cluster_connected_triangles()
    lengths = np.linalg.norm(vertices[faces]-vertices[np.roll(faces, 1, axis=1)], axis=-1).ravel()
    return {'vertices': len(vertices), 'triangles': len(faces),
            'edge_length_percentiles_0_50_95_99_100': np.percentile(lengths, [0, 50, 95, 99, 100]).tolist(),
            'max_edge_in_voxels': float(lengths.max()/voxel),
            'triangle_components': len(counts), 'largest_component_triangles': int(max(counts)),
            'component_triangle_counts_descending': sorted(map(int, counts), reverse=True),
            'component_areas_descending': sorted(map(float, areas), reverse=True)}


def geometry_hash(vertices, faces):
    """Hash exact typed geometry arrays, independently of colors/export formatting."""
    h = hashlib.sha256()
    for array in (vertices, faces):
        array = np.ascontiguousarray(array)
        h.update(str((array.shape, array.dtype.str)).encode('ascii'))
        h.update(memoryview(array).cast('B'))
    return h.hexdigest()


def carve_free_space(vertices, colors, faces, depths, intrinsics, poses, samples, voxel, jump=.10):
    """Conservative clip-balanced evidence, never count occluded space as empty."""
    n = len(vertices)
    clips = [s.get('sourceClipHash', '020c1001') for s in samples]
    groups = sorted(set(clips))
    raw = {key: np.zeros(n, np.uint32) for key in ('support', 'free', 'occluded', 'unknown')}
    grouped = {key: np.zeros((len(groups), n), bool) for key in ('support', 'free', 'occluded')}
    h, w = depths.shape[1:]
    camera_rows = []
    for i, (depth, K, pose) in enumerate(zip(depths, intrinsics, poses)):
        uv, z = project(vertices, K, pose)
        safe_uv = np.where(np.isfinite(uv), uv, 0)
        x = np.clip(np.floor(safe_uv[:, 0]), 0, w-2).astype(np.int32)
        y = np.clip(np.floor(safe_uv[:, 1]), 0, h-2).astype(np.int32)
        inside = np.isfinite(uv).all(1) & np.isfinite(z) & (z > 0)
        inside &= (uv[:, 0] >= 0) & (uv[:, 0] < w-1) & (uv[:, 1] >= 0) & (uv[:, 1] < h-1)
        observed = clean_depth(depth, jump)
        neighbors = np.stack((observed[y, x], observed[y, x+1], observed[y+1, x], observed[y+1, x+1]), 1)
        valid = inside & (neighbors > 0).all(1)
        tolerance = np.maximum(1.5*voxel, .04*neighbors)
        delta = z[:, None]-neighbors
        masks = dict(support=valid & (np.abs(delta) <= tolerance).all(1),
                     free=valid & (delta < -tolerance).all(1),
                     occluded=valid & (delta > tolerance).all(1))
        masks['unknown'] = ~(masks['support'] | masks['free'] | masks['occluded'])
        group = groups.index(clips[i])
        for key, mask in masks.items():
            raw[key] += mask
            if key in grouped:
                grouped[key][group] |= mask
        camera_rows.append(dict(prediction_index=i, sample=samples[i], **{k: int(v.sum()) for k, v in masks.items()}))
    # One clip is one vote. Support anywhere in that clip vetoes its free vote.
    grouped['free'] &= ~grouped['support']
    grouped['occluded'] &= ~(grouped['support'] | grouped['free'])
    counts = {key: mask.sum(0).astype(np.uint32) for key, mask in grouped.items()}
    fraction = counts['free']/np.maximum(counts['free']+counts['support'], 1)
    rejected = (raw['free'] >= 3) & (counts['free'] >= 3) & (fraction >= .25)
    keep_faces = ~rejected[faces].any(1)
    retained_faces = faces[keep_faces]
    if not len(retained_faces):
        raise ValueError('Free-space consensus rejected entire mesh')
    used, remap = np.unique(retained_faces, return_inverse=True)
    reason = np.full(n, 2, np.uint8)
    reason[used] = 0
    reason[rejected] = 1
    diagnostics = dict(input_vertices=vertices, input_faces=faces, retained_input_index=used, rejected=rejected,
                       removal_reason=reason, free_clip_fraction=fraction.astype(np.float32),
                       **{key+'_view_count': value for key, value in raw.items()},
                       **{key+'_clip_count': value for key, value in counts.items()},
                       **{key+'_by_clip': value for key, value in grouped.items()})
    report = dict(enabled=True, tolerance='max(1.5 voxel, 0.04 observed Z), all four cleaned-depth footprint corners must agree',
        rule='At least 3 free views AND 3 distinct free clips AND free_clips/(support_clips+free_clips)>=0.25. Support in any frame of a clip vetoes its free vote. No minimum support. Occluded/invalid/outside/mixed footprint are not contradictions.',
        clips=groups, cameras=camera_rows, input_vertices=n, input_triangles=len(faces),
        rejected_vertices=int(rejected.sum()), isolated_vertices_removed=int((reason == 2).sum()),
        retained_vertices=len(used), removed_triangles=int((~keep_faces).sum()),
        removed_triangle_fraction=float((~keep_faces).mean()), retained_triangles=len(retained_faces),
        geometry_safety_gate_passed=bool((~keep_faces).mean() < .20 and (n-len(used))/n < .20),
        promotion='Not automatically promoted. At least 20% vertex/triangle removal fails the geometry safety gate, regardless of raster coverage. Visual coherence and independent evaluation still required.',
        reason_codes={'0': 'retained', '1': 'free_space_consensus', '2': 'unused_after_incident_face_removal'},
        per_clip=[dict(clip=clip, views=clips.count(clip), **{k: int(v[g].sum()) for k, v in grouped.items()}) for g, clip in enumerate(groups)],
        limitation='Clips are vote groups, not proof of independent baseline or accurate calibration. Neural depth/camera systematic errors can create false free-space evidence. No unseen surfaces inferred or filled.')
    return vertices[used], colors[used], remap.reshape(-1, 3).astype(np.int32), diagnostics, report


def compare_carving(output, vertices, colors, faces, baseline, K, poses, samples, reference, shape, variant='carved'):
    """Use one baseline-world pivot for both orbits, never recenter the carved mesh."""
    with np.load(baseline / 'mesh.npz', allow_pickle=False) as archive:
        old_vertices, old_colors, old_faces = [archive[key] for key in ('vertices', 'colors', 'faces')]
    inverse = np.linalg.inv(poses[reference])
    camera = dict(R=inverse[:3, :3], t=inverse[:3, 3], K=K[reference])
    pivot = np.median(old_vertices, axis=0)
    views = [(f'source-{i}', poses[i], K[i], samples[i]) for i in range(len(poses))]
    for angle in (-35, -15, 15, 35):
        virtual = orbit_camera(camera, pivot, angle)
        extrinsic = np.eye(4)
        extrinsic[:3, :3], extrinsic[:3, 3] = virtual['R'], virtual['t']
        views.append((f'yaw-{angle:+03d}', np.linalg.inv(extrinsic), K[reference], None))
    rows, orbit_tiles, source_tiles = [], [], []
    for name, pose, intrinsic, sample in views:
        old, old_z, _ = rasterize(old_vertices, old_colors, old_faces, intrinsic, pose, shape)
        new, new_z, _ = rasterize(vertices, colors, faces, intrinsic, pose, shape)
        before, after = np.isfinite(old_z), np.isfinite(new_z)
        row = dict(view=name, sample=sample, baseline_coverage=float(before.mean()), carved_coverage=float(after.mean()),
                   lost_coverage_percentage_points=float((before.mean()-after.mean())*100),
                   baseline_covered_pixels_lost_fraction=float((before & ~after).sum()/max(before.sum(), 1)))
        rows.append(row)
        if sample is None or sample == samples[reference] or sample.get('sourceClipHash') == '04291000':
            tile = label_image(np.hstack((old, new)), f'{name}: baseline {before.mean():.2%} / {variant} {after.mean():.2%}; same camera/pivot')
            if sample is None:
                orbit_tiles.append(tile)
                save_image(output / (name+'-baseline.png'), old)
                save_image(output / (name+'-'+variant+'.png'), new)
            else:
                source_tiles.append(tile)
    prefix = 'carving' if variant == 'carved' else 'support'
    save_image(output / (prefix+'-orbit-comparison.png'), np.vstack(orbit_tiles))
    save_image(output / (prefix+'-source-comparison.png'), np.vstack(source_tiles))
    return dict(baseline=str(baseline), baseline_mesh_sha256=digest(baseline / 'mesh.npz'),
                common_world_pivot=pivot.tolist(), comparison_variant=variant, views=rows,
                coverage_safety_gate_passed=all(row['baseline_covered_pixels_lost_fraction'] < .20 for row in rows),
                promotion='Coverage gate only; ghost removal must be visually inspected. Not automatically promoted.')


def compare_raw_support(output, evidence, K, poses, samples, reference, shape, pivot):
    """Render actual raw/nearest/inverse meshes with identical raw fused colors."""
    vertices, colors, faces = [evidence[key] for key in ('raw_vertices', 'raw_colors', 'raw_faces')]
    variants = [('raw extraction', faces), ('nearest guard', faces[evidence['nearest_face_mask']]),
                ('inverse guard', faces[evidence['selected_face_mask']])]
    inverse = np.linalg.inv(poses[reference])
    camera = dict(R=inverse[:3, :3], t=inverse[:3, 3], K=K[reference])
    views = [(f'source-{i}', poses[i], K[i]) for i in range(len(poses)) if i == reference or samples[i].get('sourceClipHash') == '04291000']
    for angle in (-35, -15, 15, 35):
        virtual = orbit_camera(camera, pivot, angle)
        extrinsic = np.eye(4)
        extrinsic[:3, :3], extrinsic[:3, 3] = virtual['R'], virtual['t']
        views.append((f'yaw-{angle:+03d}', np.linalg.inv(extrinsic), K[reference]))
    tiles, rows = [], []
    for name, pose, intrinsic in views:
        images, coverage = [], {}
        for title, triangles in variants:
            image, z, _ = rasterize(vertices, colors, triangles, intrinsic, pose, shape)
            images.append(image)
            coverage[title] = float(np.isfinite(z).mean())
        tiles.append(label_image(np.hstack(images), name+': raw / nearest / inverse; identical raw average RGB, camera, pivot'))
        rows.append(dict(view=name, coverage=coverage))
    save_image(output / 'support-raw-vs-guards.png', np.vstack(tiles))
    return rows


def best_view_colors(vertices, faces, average, depths, rgb, intrinsics, poses, voxel, jump=.10):
    """Select one actually observed bilinear RGB sample per vertex; never change XYZ."""
    mesh = o3d.geometry.TriangleMesh(o3d.utility.Vector3dVector(vertices), o3d.utility.Vector3iVector(faces))
    mesh.compute_vertex_normals()
    normals = np.asarray(mesh.vertex_normals).copy()
    del mesh
    colors = average.copy()
    chosen = np.full(len(vertices), -1, np.int32)
    valid_counts = np.zeros(len(vertices), np.uint32)
    best_score = np.zeros(len(vertices))
    chosen_uv = np.full((len(vertices), 2), np.nan, np.float32)
    chosen_z_error = np.full(len(vertices), np.nan, np.float32)
    h, w = depths.shape[1:]
    for i, (depth, image, K, pose) in enumerate(zip(depths, rgb, intrinsics, poses)):
        uv, z = project(vertices, K, pose)
        finite = np.isfinite(uv).all(1) & np.isfinite(z) & (z > 0)
        safe_uv = np.where(np.isfinite(uv), uv, 0)
        x = np.clip(np.floor(safe_uv[:, 0]), 0, w-2).astype(np.int32)
        y = np.clip(np.floor(safe_uv[:, 1]), 0, h-2).astype(np.int32)
        inside = finite & (uv[:, 0] >= 0) & (uv[:, 0] < w-1) & (uv[:, 1] >= 0) & (uv[:, 1] < h-1)
        observed = clean_depth(depth, jump)
        neighborhood = np.stack((observed[y, x], observed[y, x+1], observed[y+1, x], observed[y+1, x+1]), 1)
        # Require the whole bilinear footprint to be observed and at this surface.
        # A nearer occluder, zero/NaN sample, or masked depth edge rejects the view.
        residual = np.max(np.abs(neighborhood-z[:, None]), axis=1)
        visible = inside & (neighborhood > 0).all(1) & (residual <= 1.5*voxel)
        valid_counts += visible
        toward_camera = pose[:3, 3]-vertices
        direction_length = np.linalg.norm(toward_camera, axis=1)
        incidence = np.divide(np.abs(np.sum(normals*toward_camera, axis=1)), direction_length,
                              out=np.zeros(len(vertices)), where=direction_length > 0)
        border = np.minimum.reduce((safe_uv[:, 0], w-1-safe_uv[:, 0], safe_uv[:, 1], h-1-safe_uv[:, 1]))
        border_weight = np.clip(border/16., 0, 1)
        inverse_footprint = np.sqrt(K[0, 0]*K[1, 1])/np.maximum(z, 1e-12)
        score = incidence*inverse_footprint*border_weight
        update = visible & (score > best_score)
        ids = np.flatnonzero(update)
        if not len(ids):
            continue
        dx, dy = uv[ids, 0]-x[ids], uv[ids, 1]-y[ids]
        weights = np.stack(((1-dx)*(1-dy), dx*(1-dy), (1-dx)*dy, dx*dy), 1)
        samples = np.stack((image[y[ids], x[ids]], image[y[ids], x[ids]+1],
                            image[y[ids]+1, x[ids]], image[y[ids]+1, x[ids]+1]), 1)
        colors[ids] = np.clip(np.rint((samples*weights[..., None]).sum(1)), 0, 255).astype(np.uint8)
        chosen[ids] = i
        best_score[ids] = score[ids]
        chosen_uv[ids] = uv[ids]
        chosen_z_error[ids] = residual[ids]
    provenance = dict(chosen_prediction_index=chosen, valid_view_count=valid_counts,
                      chosen_uv=chosen_uv, chosen_max_z_error=chosen_z_error, chosen_score=best_score)
    return colors, provenance


def compare_colors(output, vertices, faces, average, selected, rgb, K, poses, samples, reference):
    """Same-camera, identical-geometry comparisons; no target-dependent selection."""
    tiles, crops, rows = [], [], []
    for i, sample in enumerate(samples):
        if i != reference and sample.get('sourceClipHash') != '04291000':
            continue
        old, old_z, _ = rasterize(vertices, average, faces, K[i], poses[i], rgb.shape[1:3])
        new, new_z, _ = rasterize(vertices, selected, faces, K[i], poses[i], rgb.shape[1:3])
        if not np.array_equal(old_z, new_z):
            raise AssertionError('Color change altered rasterized geometry')
        mask = np.isfinite(new_z)
        row = dict(prediction_index=i, sample=sample, coverage=float(mask.mean()),
                   average_rgb_mae=float(np.abs(old.astype(float)-rgb[i])[mask].mean()),
                   best_view_rgb_mae=float(np.abs(new.astype(float)-rgb[i])[mask].mean()))
        rows.append(row)
        label = f'{sample.get("sourceClipHash", "020c1001")} / {sample.get("sourceVideoFrame", sample["sourceFrame"])}: observed / average / best-view'
        tiles.append(label_image(np.hstack((rgb[i], old, new)), label))
        h, w = mask.shape
        # Fixed central crop, predeclared for every view rather than chosen by metric.
        y0, y1, x0, x1 = h//4, 3*h//4, w//4, 3*w//4
        crop = np.hstack([image[y0:y1, x0:x1] for image in (rgb[i], old, new)])
        crops.append(label_image(cv2.resize(crop, None, fx=2, fy=2, interpolation=cv2.INTER_NEAREST), label))
        prefix = f'frame-{int(sample["sourceFrame"]):03d}'
        save_image(output / (prefix+'-average-render.png'), old)
    save_image(output / 'average-vs-best-view.png', np.vstack(tiles))
    save_image(output / 'average-vs-best-view-crops-2x.png', np.vstack(crops))
    return rows


def save_image(path, rgb):
    if not cv2.imwrite(str(path), cv2.cvtColor(rgb, cv2.COLOR_RGB2BGR)):
        raise OSError(f'Could not write {path}')


def label_image(image, text):
    image = cv2.copyMakeBorder(image, 26, 0, 0, 0, cv2.BORDER_CONSTANT)
    cv2.putText(image, text, (5, 18), cv2.FONT_HERSHEY_SIMPLEX, .4, (255, 255, 255), 1)
    return image


def evaluate(output, vertices, colors, faces, depths, rgb, K, poses, samples, reference, patch):
    shape = depths.shape[1:]
    frames, tiles, contacts = [], [], []
    baseline = None
    if patch and (patch / 'mesh.npz').exists():
        with np.load(patch / 'mesh.npz', allow_pickle=False) as archive:
            baseline = [archive[key] for key in ('vertices', 'colors', 'faces')]
    for i, sample in enumerate(samples):
        image, z, _ = rasterize(vertices, colors, faces, K[i], poses[i], shape)
        covered = np.isfinite(z)
        valid = np.isfinite(depths[i]) & (depths[i] > 0)
        both = covered & valid
        row = dict(sample, prediction_index=i, raster_coverage=float(covered.mean()),
                   valid_depth_coverage=float((covered & valid).sum()/max(valid.sum(), 1)),
                   covered_rgb_mae_0_255=float(np.abs(image.astype(float)-rgb[i])[covered].mean()) if covered.any() else None,
                   median_relative_depth_error=float(np.median(np.abs(z[both]-depths[i][both])/depths[i][both])) if both.any() else None,
                   role='reference_training' if i == reference else 'training_not_heldout')
        frames.append(row)
        prefix = f'frame-{int(sample["sourceFrame"]):03d}'
        save_image(output / (prefix+'-render.png'), image)
        cv2.imwrite(str(output / (prefix+'-coverage.png')), covered.astype(np.uint8)*255)
        if i == reference or sample.get('sourceClipHash') in ('04291000', '008c0451'):
            tiles.append(label_image(np.hstack((rgb[i], image, np.repeat(covered[..., None]*np.uint8(255), 3, -1))),
                                     f'{sample.get("sourceClipHash", "020c1001")} / {sample.get("sourceVideoFrame", sample["sourceFrame"])}: RGB / TSDF {covered.mean():.2%} / coverage'))
        if baseline is not None and sample.get('sourceClipHash') == '04291000':
            old, old_z, _ = rasterize(*baseline, K[i], poses[i], shape)
            old_mask = np.isfinite(old_z)
            row['patch_raster_coverage'] = float(old_mask.mean())
            row['patch_holes_now_covered'] = int((covered & ~old_mask).sum())
            row['patch_covered_now_missing'] = int((~covered & old_mask).sum())
            contacts.append(label_image(np.hstack((rgb[i], old, image)),
                f'042 frame {sample.get("sourceVideoFrame")}: RGB / grid patch {old_mask.mean():.2%} / TSDF {covered.mean():.2%}'))
            diff = np.zeros_like(image)
            diff[covered & ~old_mask] = (60, 220, 100)
            diff[~covered & old_mask] = (255, 80, 80)
            contacts.append(label_image(np.hstack((np.repeat(old_mask[..., None]*np.uint8(255), 3, -1),
                np.repeat(covered[..., None]*np.uint8(255), 3, -1), diff)), 'Patch mask / TSDF mask / gained green; lost red'))
    save_image(output / 'comparison.png', np.vstack(tiles))
    if contacts:
        save_image(output / 'patch-vs-tsdf-042.png', np.vstack(contacts))
    inverse = np.linalg.inv(poses[reference])
    local = vertices @ inverse[:3, :3].T + inverse[:3, 3]
    camera = dict(R=inverse[:3, :3], t=inverse[:3, 3], K=K[reference])
    orbits, tiles = [], []
    for angle in (-35, -15, 15, 35):
        virtual = orbit_camera(camera, np.median(vertices, axis=0), angle)
        extrinsic = np.eye(4)
        extrinsic[:3, :3], extrinsic[:3, 3] = virtual['R'], virtual['t']
        image, z, _ = rasterize(vertices, colors, faces, K[reference], np.linalg.inv(extrinsic), shape)
        mask = np.isfinite(z)
        save_image(output / f'virtual-yaw-{angle:+03d}-render.png', image)
        cv2.imwrite(str(output / f'virtual-yaw-{angle:+03d}-coverage.png'), mask.astype(np.uint8)*255)
        orbits.append(dict(yaw_degrees=angle, raster_coverage=float(mask.mean()), ground_truth_available=False))
        tiles.append(label_image(image, f'Yaw {angle:+d}; coverage {mask.mean():.2%}; no target/GT'))
    save_image(output / 'virtual-orbit.png', np.hstack(tiles))
    cameras = source_cameras(poses, K, samples, reference, shape[::-1])
    write_viewer(output, local, colors, faces, title='Observed-Z TSDF Scene',
                 note='One global TSDF mesh from aligned predicted Z depths and preserved cameras. No caps or unseen backfill. Neural depths and arbitrary scale are not measured ground truth. Black holes remain unknown.',
                 intrinsics=K[reference], image_wh=shape[::-1], cameras=cameras)
    viewer = output / 'viewer.html'
    html = viewer.read_text().replace('Excluded Observations', 'Training Observations (Not Heldout)')
    html = html.replace('Original / rendered surface / supported overlay. Black in the middle column means missing geometry, not black scenery.',
                        'Training RGB / TSDF render / coverage mask. Black means no geometry; predictions are not ground truth.')
    viewer.write_text(html)
    world_cameras = []
    for pose, intrinsic, sample in zip(poses, K, samples):
        inverse = np.linalg.inv(pose)
        world_cameras.append(dict(sample, R=inverse[:3, :3].tolist(), t=inverse[:3, 3].tolist(), K=intrinsic.tolist()))
    (output / 'cameras.json').write_text(json.dumps(dict(camera_convention='world_to_camera R,t; +Z forward, +X right, +Y down',
        processed_wh=list(shape[::-1]), viewer_reference_index=reference, cameras=world_cameras,
        viewer_relative_cameras=cameras), indent=2)+'\n')
    return frames, orbits


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--run', type=Path, default=DEFAULT_RUN)
    parser.add_argument('--patch', type=Path, help='Optional baseline mesh already aligned in exactly the same coordinate frame')
    parser.add_argument('--voxel-factors', type=float, nargs='+', default=[1., 1.5])
    parser.add_argument('--trunc-voxels', type=float, default=4.)
    parser.add_argument('--depth-jump', type=float, default=.10)
    parser.add_argument('--reference-frame', type=int, default=16)
    parser.add_argument('--color-mode', choices=('average', 'best-view'), default='average')
    parser.add_argument('--carve-free-space', action='store_true', help='Remove clip-consensus free-space contradictions; no unseen fill')
    parser.add_argument('--support-sampling', choices=('nearest', 'bilinear-inverse'), default='nearest')
    args = parser.parse_args()
    cv2.setNumThreads(2)
    started = time.monotonic()
    run = args.run.resolve()
    metadata = json.loads((run / 'run.json').read_text())
    if metadata['status'] != 'completed' or metadata['mode'] != 'train':
        raise ValueError('Completed training run required')
    hashes = {name: digest(run / name) for name in ('predictions.npz', 'run.json')}
    expected = metadata.get('artifacts', {}).get('predictions.npz', {}).get('sha256')
    if expected and expected != hashes['predictions.npz']:
        raise ValueError('Prediction hash mismatch')
    with np.load(run / 'predictions.npz', allow_pickle=False) as archive:
        depths = archive['depth_z'][..., 0]
        rgb, K, poses, source = [archive[key] for key in ('rgb', 'intrinsics', 'camera_poses', 'source_frames')]
    samples = metadata['samples']
    if [s['sourceFrame'] for s in samples] != source.tolist() or len(source) != len(depths):
        raise ValueError('Prediction/source manifest mismatch')
    if set(source.tolist()) & set(range(11, 16)):
        raise ValueError('Excluded source frames entered training geometry')
    if rgb.shape != (*depths.shape, 3) or not np.isfinite(K).all() or not np.isfinite(poses).all():
        raise ValueError('Invalid color/cameras')
    if any(factor <= 0 for factor in args.voxel_factors) or not 0 < args.depth_jump < 1:
        raise ValueError('Invalid fusion settings')
    reference = int(np.flatnonzero(source == args.reference_frame).item())
    valid = depths[np.isfinite(depths) & (depths > 0)]
    footprint = float(np.median(valid)/np.median(K[:, [0, 1], [0, 1]]))
    # Robust upper tail plus a margin, but never silently discard a finite observation.
    depth_max = float(max(np.percentile(valid, 99.9)*1.05, valid.max()*1.00001))
    parent = ROOT / 'data/world-reconstruction'
    if shutil.disk_usage(parent).free < 13*1024**3:
        raise RuntimeError('Insufficient disk reserve')
    output = parent / ('tsdf-'+time.strftime('%Y%m%dT%H%M%SZ', time.gmtime())+'-'+uuid.uuid4().hex[:8])
    output.mkdir(mode=0o700)
    sweep = dict(status='running', output=str(output), input_run=str(run), input_sha256=hashes,
                 script_sha256=digest(__file__), open3d_version=o3d.__version__,
                 predeclared_voxel_factors=args.voxel_factors, color_mode=args.color_mode, pixel_footprint=footprint, candidates=[])
    (output / 'sweep.json').write_text(json.dumps(sweep, indent=2)+'\n')
    print(json.dumps(dict(output=str(output), voxels=[footprint*f for f in args.voxel_factors])), flush=True)
    for index, factor in enumerate(args.voxel_factors):
        tick = time.monotonic()
        voxel = footprint*factor
        candidate = output / f'candidate-{index+1}-voxel-{voxel:.6f}'
        candidate.mkdir(mode=0o700)
        support_evidence = {} if args.support_sampling != 'nearest' else None
        vertices, colors, faces, fusion = fuse(depths, rgb, K, poses, voxel, depth_max, args.trunc_voxels, args.depth_jump,
                                             args.support_sampling, support_evidence)
        if support_evidence is not None:
            np.savez_compressed(candidate / 'support-provenance.npz', **support_evidence)
        print(json.dumps(dict(candidate=str(candidate), vertices=len(vertices), faces=len(faces), fusion_seconds=time.monotonic()-tick)), flush=True)
        carving = dict(enabled=False)
        if args.carve_free_space:
            vertices, colors, faces, evidence, carving = carve_free_space(
                vertices, colors, faces, depths, K, poses, samples, voxel, args.depth_jump)
            np.savez_compressed(candidate / 'carving-provenance.npz', **evidence, source_frames=source)
            print(json.dumps(dict(carving={k: carving[k] for k in ('rejected_vertices', 'removed_triangle_fraction', 'retained_vertices')})), flush=True)
        original_geometry_hash = geometry_hash(vertices, faces)
        color_report = dict(mode=args.color_mode, geometry_sha256=original_geometry_hash)
        average = colors
        if args.color_mode == 'best-view':
            colors, provenance = best_view_colors(vertices, faces, average, depths, rgb, K, poses, voxel, args.depth_jump)
            if geometry_hash(vertices, faces) != original_geometry_hash:
                raise AssertionError('Best-view coloring modified geometry')
            average_output = candidate / 'average'
            average_output.mkdir(mode=0o700)
            write_mesh(average_output, vertices, average, faces)
            np.savez_compressed(average_output / 'mesh.npz', vertices=vertices, colors=average, faces=faces)
            np.savez_compressed(candidate / 'color-provenance.npz', **provenance, source_frames=source)
            chosen = provenance['chosen_prediction_index']
            counts = provenance['valid_view_count']
            color_report.update(average_geometry_sha256=original_geometry_hash, geometry_equal_average=True,
                average_surface='average/surface.ply', provenance='color-provenance.npz',
                supported_vertices=int((chosen >= 0).sum()), fallback_vertices=int((chosen < 0).sum()),
                valid_view_count_histogram={str(n): int((counts == n).sum()) for n in np.unique(counts)},
                chosen_views=[dict(prediction_index=i, sample=sample, vertices=int((chosen == i).sum())) for i, sample in enumerate(samples)],
                policy='No reference bias. Select maximum abs(normal dot vertex-to-camera unit direction) * sqrt(fx*fy)/Z * clip(border_pixels/16,0,1). Stable input-order ties. Bilinear RGB; all four cleaned-depth footprint pixels must be positive and within 1.5 voxels of projected vertex Z. Invalid/depth-jump borders excluded. No eligible score: preserve fused average RGB.',
                caveat='Only training RGB used. Color optimization and training photometric agreement are not independent validation or depth ground truth. View switches may create texture seams; per-vertex colors cannot restore detail finer than the mesh. No generated colors or hidden-region fill.')
        write_mesh(candidate, vertices, colors, faces)
        np.savez_compressed(candidate / 'mesh.npz', vertices=vertices, colors=colors, faces=faces)
        # Parent can begin independent heldout evaluation before training diagnostics finish.
        print('MESH_READY '+str(candidate / 'surface.ply'), flush=True)
        frames, orbits = evaluate(candidate, vertices, colors, faces, depths, rgb, K, poses, samples, reference, args.patch)
        if args.color_mode == 'best-view':
            color_report['comparison'] = compare_colors(candidate, vertices, faces, average, colors, rgb, K, poses, samples, reference)
        if args.carve_free_space and args.patch:
            carving['comparison'] = compare_carving(candidate, vertices, colors, faces, args.patch, K, poses, samples, reference, depths.shape[1:])
            carving['safety_gate_passed'] = carving['geometry_safety_gate_passed'] and carving['comparison']['coverage_safety_gate_passed']
        if args.support_sampling != 'nearest' and args.patch:
            fusion['same_camera_comparison'] = compare_carving(candidate, vertices, colors, faces, args.patch, K, poses, samples, reference, depths.shape[1:], 'bilinear-inverse')
            fusion['raw_same_color_comparison'] = compare_raw_support(candidate, support_evidence, K, poses, samples, reference,
                depths.shape[1:], np.asarray(fusion['same_camera_comparison']['common_world_pivot']))
            # This is a sampling comparison, not a carving promotion decision.
            (candidate / 'support-comparison.json').write_text(json.dumps(fusion['same_camera_comparison'], indent=2)+'\n')
        fusion['output_red_components'] = red_component_stats(vertices, colors, faces)
        (candidate / 'carving-report.json').write_text(json.dumps(carving, indent=2, allow_nan=False)+'\n')
        (candidate / 'color-report.json').write_text(json.dumps(color_report, indent=2, allow_nan=False)+'\n')
        report = dict(status='completed', output=str(candidate), input_run=str(run), input_sha256=hashes,
            script_sha256=digest(__file__), pose_convention='Input cam2world; integrate inverse(cam2world), observed Z (not ray range), depth_scale=1; +Z forward/+X right/+Y down. Export world vertices; viewer only transformed into reference16 camera.',
            method='Open3D ScalableTSDFVolume RGB8, stride1; uniform observation weights; observed-depth removal-only extraction guard; no caps/backfill/confidence cull.',
            settings=dict(voxel_length=voxel, pixel_footprint_factor=factor, sdf_trunc=voxel*args.trunc_voxels,
                          trunc_voxels=args.trunc_voxels, depth_max=depth_max, depth_scale=1., relative_depth_jump=args.depth_jump,
                          threads=2, source_views=len(source), color_mode=args.color_mode, carve_free_space=args.carve_free_space,
                          support_sampling=args.support_sampling),
            fusion=fusion, color=color_report, carving=carving,
            geometry=geometry_stats(vertices, colors, faces, voxel), frames=frames, synthetic_orbit=orbits,
            reference=frames[reference], reference_coverage_target_met=frames[reference]['raster_coverage'] >= .95,
            patch_comparison=dict(path=str(args.patch), mesh_sha256=digest(args.patch / 'mesh.npz')) if args.patch and (args.patch / 'mesh.npz').exists() else None,
            limitations='Training agreement is not independent validation. Aligned neural depths may retain cross-view offsets, layered surfaces and softened colors. TSDF cannot recover unseen backsides or unknown mushroom background. Finite voxel extraction and narrow boundary masks lose border pixels. Heldout evaluation belongs to parent; no heldout input fused.',
            elapsed_seconds=time.monotonic()-tick, peak_rss_mib=resource.getrusage(resource.RUSAGE_SELF).ru_maxrss/1024)
        report['artifacts'] = {str(p.relative_to(candidate)): dict(bytes=p.stat().st_size, sha256=digest(p))
                               for p in candidate.rglob('*') if p.is_file()}
        (candidate / 'report.json').write_text(json.dumps(report, indent=2, allow_nan=False)+'\n')
        sweep['candidates'].append(dict(path=str(candidate), voxel_length=voxel, reference_coverage=frames[reference]['raster_coverage'],
            extra_views=[dict(sourceFrame=row['sourceFrame'], coverage=row['raster_coverage'], patch_coverage=row.get('patch_raster_coverage')) for row in frames if row.get('sourceClipHash')],
            geometry=report['geometry'], elapsed_seconds=report['elapsed_seconds'], peak_rss_mib=report['peak_rss_mib']))
        (output / 'sweep.json').write_text(json.dumps(sweep, indent=2)+'\n')
        print(json.dumps({key: value for key, value in sweep['candidates'][-1].items() if key != 'geometry'}), flush=True)
        del vertices, colors, faces
        gc.collect()
    sweep.update(status='completed', elapsed_seconds=time.monotonic()-started,
                 peak_rss_mib=resource.getrusage(resource.RUSAGE_SELF).ru_maxrss/1024,
                 inputs_unchanged=all(digest(run / name) == value for name, value in hashes.items()))
    (output / 'sweep.json').write_text(json.dumps(sweep, indent=2, allow_nan=False)+'\n')


if __name__ == '__main__':
    main()

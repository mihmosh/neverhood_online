#!/usr/bin/env python3
"""Bounded edge-aware log-depth residual fields from inner-fit SfM landmarks."""
import os
for _key in ('OMP_NUM_THREADS', 'OPENBLAS_NUM_THREADS', 'MKL_NUM_THREADS', 'NUMEXPR_NUM_THREADS'):
    os.environ[_key] = '2'

import argparse
from collections import Counter
import copy
from pathlib import Path
import time
import uuid

import numpy as np
from scipy import sparse
from scipy.sparse.csgraph import connected_components
from scipy.sparse.linalg import spsolve

from world_hybrid_prior import bilinear, camera_pose, digest, read_json, unproject, write_json
from world_neighborhood_prior import landmark_split, quality

ROOT = Path(__file__).resolve().parents[1]
BASE = ROOT/'data/world-reconstruction'
DEFAULT_PRIOR = BASE/'neighborhood-prior-20261024T105045Z-a838fb2b'
DEFAULT_SFM = BASE/'neighborhood-sfm-20261024T105006Z-18fd20d0/neural-prior/component-0'
SETTINGS = {'smooth_lambda': 1., 'zero_prior_weight': 1e-4, 'sigma_rgb': .15,
            'sigma_log_depth': .10, 'edge_weight_cutoff': 1e-4,
            'anchor_weight': 10., 'huber_delta_log': .05, 'irls_sweeps': 3,
            'maximum_abs_log_correction': float(np.log(2.)),
            'minimum_track_length': 3, 'minimum_track_parallax_deg': 3.,
            'maximum_reprojection_native_px': 1.5,
            'edge_patch_radius': 2, 'maximum_patch_log_depth_range': .12}
SOURCE_KIND = 'MapAnything depth prior + joint SfM cameras + inner-fit edge-aware depth residual field'


def image_laplacian(depth, rgb, settings):
    h, w = depth.shape
    index = np.arange(h*w).reshape(h, w)
    logz, color = np.log(depth), rgb.astype(float)/255.
    aa, bb, ww = [], [], []
    for axis in (0, 1):
        left = (slice(None, -1), slice(None)) if axis == 0 else (slice(None), slice(None, -1))
        right = (slice(1, None), slice(None)) if axis == 0 else (slice(None), slice(1, None))
        dz = (logz[left]-logz[right])/settings['sigma_log_depth']
        dc = np.sum((color[left]-color[right])**2, axis=-1)/settings['sigma_rgb']**2
        weight = np.exp(-.5*(dz*dz+dc))
        keep = weight >= settings['edge_weight_cutoff']
        aa.append(index[left][keep]); bb.append(index[right][keep]); ww.append(weight[keep])
    a, b, weights = np.concatenate(aa), np.concatenate(bb), np.concatenate(ww)
    degree = np.bincount(np.r_[a, b], weights=np.r_[weights, weights], minlength=h*w)
    adjacency = sparse.coo_matrix((np.r_[weights, weights], (np.r_[a, b], np.r_[b, a])), shape=(h*w, h*w)).tocsr()
    return sparse.diags(degree)-adjacency, adjacency


def anchor_matrix(shape, xy):
    h, w = shape
    xy = np.asarray(xy, dtype=float).reshape(-1, 2)
    if not len(xy):
        return sparse.csr_matrix((0, h*w))
    if not ((xy >= 0).all() and (xy <= [w-1, h-1]).all()):
        raise ValueError('Anchor lies outside the image')
    x0, y0 = np.floor(xy).astype(int).T
    x1, y1 = np.minimum(x0+1, w-1), np.minimum(y0+1, h-1)
    dx, dy = xy[:, 0]-x0, xy[:, 1]-y0
    columns = np.stack((y0*w+x0, y0*w+x1, y1*w+x0, y1*w+x1), axis=1)
    weights = np.stack(((1-dx)*(1-dy), dx*(1-dy), (1-dx)*dy, dx*dy), axis=1)
    matrix = sparse.coo_matrix((weights.ravel(), (np.repeat(np.arange(len(xy)), 4), columns.ravel())),
                              shape=(len(xy), h*w)).tocsr()
    matrix.eliminate_zeros()
    return matrix


def reliability(depth, xy, point, reprojection_error, settings):
    reasons = []
    if len(point['observations']) < settings['minimum_track_length']:
        reasons.append('short_track')
    if point['max_parallax_deg'] < settings['minimum_track_parallax_deg']:
        reasons.append('low_parallax')
    if reprojection_error > settings['maximum_reprojection_native_px']:
        reasons.append('high_reprojection_error')
    x, y = np.rint(xy).astype(int)
    radius = settings['edge_patch_radius']
    if x < radius or y < radius or x+radius >= depth.shape[1] or y+radius >= depth.shape[0]:
        reasons.append('image_boundary_patch')
    else:
        patch = np.log(depth[y-radius:y+radius+1, x-radius:x+radius+1])
        if np.ptp(patch) > settings['maximum_patch_log_depth_range']:
            reasons.append('depth_edge_ambiguous')
    return reasons


def solve_field(depth, rgb, observations, settings=SETTINGS):
    """Only inner_fit targets influence the field; selection/test rows are ignored."""
    if not (np.isfinite(depth).all() and (depth > 0).all()):
        raise ValueError('Finite positive full-image input depth required')
    anchors = [o for o in observations if o['split'] == 'inner_fit' and o['reliable']]
    if not anchors:
        return np.zeros_like(depth, dtype=float), np.zeros_like(depth, dtype=float), np.zeros_like(depth, dtype=bool), {
            'anchors': 0, 'status': 'unchanged_no_reliable_inner_fit', 'clamped_pixels': 0, 'sweeps': []}
    L, adjacency = image_laplacian(depth, rgb, settings)
    C = anchor_matrix(depth.shape, [o['xy_processed'] for o in anchors])
    prior_z = np.array([bilinear(depth, o['xy_processed']) for o in anchors])
    residual = np.log(np.array([o['sfm_depth_z'] for o in anchors])/prior_z)
    base_weight = settings['anchor_weight']*np.array([o['anchor_quality'] for o in anchors])
    fixed = settings['smooth_lambda']*L+sparse.eye(depth.size, format='csr')*settings['zero_prior_weight']
    field = np.zeros(depth.size)
    sweeps = []
    cap = settings['maximum_abs_log_correction']
    for _ in range(settings['irls_sweeps']):
        error = C @ field-residual
        robust = np.minimum(1., settings['huber_delta_log']/np.maximum(np.abs(error), 1e-15))
        weights = base_weight*robust
        weighted = C.multiply(weights[:, None])
        A = (fixed+C.T @ weighted).tocsc()
        rhs = C.T @ (weights*residual)
        unconstrained = spsolve(A, rhs, permc_spec='MMD_AT_PLUS_A')
        field = np.clip(unconstrained, -cap, cap)
        sweeps.append({'median_abs_anchor_log_error': float(np.median(np.abs(C @ field-residual))),
                       'downweighted_anchors': int(np.sum(robust < 1)),
                       'linear_relative_residual': float(np.linalg.norm(A @ unconstrained-rhs)/max(np.linalg.norm(rhs), 1e-15)),
                       'pre_clamp_pixels': int(np.sum(np.abs(unconstrained) > cap))})
    _, labels = connected_components(adjacency, directed=False)
    supported_labels = np.unique(labels[C.indices])
    supported = np.isin(labels, supported_labels).reshape(depth.shape)
    support_weight = np.asarray(C.T @ weights).reshape(depth.shape)
    return field.reshape(depth.shape), support_weight, supported, {
        'status': 'solved', 'anchors': len(anchors), 'clamped_pixels': int(np.sum(np.abs(field) >= cap)),
        'supported_component_pixels': int(supported.sum()), 'sweeps': sweeps,
        'anchor_point_ids': [o['point_id'] for o in anchors], 'final_robust_weights': robust.tolist()}


def evaluate_rows(depth_before, depth_after, rows):
    for o in rows:
        o['before_depth_z'] = bilinear(depth_before, o['xy_processed'])
        o['after_depth_z'] = bilinear(depth_after, o['xy_processed'])


def aggregate(frames, reliable_only=False, clip=None):
    result = {}
    for split in ('inner_fit', 'inner_select', 'outer_test'):
        rows = [o for f in frames if clip is None or f['sample']['sourceClipHash'] == clip
                for o in f['observations'] if o['split'] == split and (not reliable_only or o['reliable'])]
        target = np.array([o['sfm_depth_z'] for o in rows])
        result[split] = {label: quality(np.array([o[f'{label}_depth_z'] for o in rows]), target)
                         for label in ('before', 'after')}
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--prior', type=Path, default=DEFAULT_PRIOR)
    parser.add_argument('--sfm', type=Path, default=DEFAULT_SFM)
    parser.add_argument('--budget-seconds', type=float, default=240.)
    args = parser.parse_args()
    started = time.monotonic()
    prior, sfm = args.prior.resolve(), args.sfm.resolve()
    metadata = read_json(prior/'run.json')
    calibration = read_json(prior/'calibration.json')
    paths = [prior/n for n in ('run.json', 'predictions.npz', 'calibration.json', 'heldout-evaluation.json')]
    paths += [sfm/n for n in ('cameras.json', 'points.json', 'heldout.json')]
    hashes = {str(p): digest(p) for p in paths}
    if hashes[str(prior/'predictions.npz')] != metadata['artifacts']['predictions.npz']['sha256']:
        raise ValueError('Prior archive hash mismatch')
    if metadata['status'] != 'completed' or len(metadata['samples']) != 53:
        raise ValueError('Expected completed53view prior')
    points = {p['id']: p for p in read_json(sfm/'points.json')}
    cameras = {c['image']: c for c in read_json(sfm/'cameras.json')['cameras']}
    frame_calibration = {r['sample']['sfm_image']: r for r in calibration['frames']}
    with np.load(prior/'predictions.npz', allow_pickle=False) as z:
        arrays = {key: z[key] for key in z.files if key not in ('pts3d', 'pts3d_cam')}
    before = arrays['depth_z'][..., 0].copy()
    if not (np.isfinite(before).all() and (before > 0).all()):
        raise ValueError('Cannot fill or cull invalid original depth')
    out = BASE/('field-prior-'+time.strftime('%Y%m%dT%H%M%SZ', time.gmtime())+'-'+uuid.uuid4().hex[:8])
    out.mkdir(mode=0o700)
    print('OUTPUT', out, flush=True)
    write_json(out/'settings.json', SETTINGS)
    fields = np.zeros_like(before)
    support = np.zeros_like(before)
    components = np.zeros_like(before, dtype=bool)
    frames = []
    transform = np.array(metadata['resolution']['pixel_center_matrix'])
    for i, sample in enumerate(metadata['samples']):
        if time.monotonic()-started > args.budget_seconds:
            write_json(out/'partial-report.json', {'frames': frames, 'status': 'failed_budget', 'seconds': time.monotonic()-started})
            raise RuntimeError('Field solve budget exceeded; partial output preserved')
        cam = cameras[sample['sfm_image']]
        if not np.array_equal(arrays['camera_poses'][i], camera_pose(cam)) or not np.array_equal(arrays['intrinsics'][i], transform @ cam['K']):
            raise ValueError('Prior camera/K not exact selected SfM camera')
        rows = copy.deepcopy(frame_calibration[sample['sfm_image']]['observations'])
        for o in rows:
            if o['split'] != landmark_split(o['point_id']):
                raise ValueError('Global landmark split mismatch')
            point = points[o['point_id']]
            xy = (transform @ [*o['xy_native'], 1])[:2]
            np.testing.assert_allclose(xy, o['xy_processed'], atol=1e-10)
            target = float((np.array(cam['R']) @ point['xyz']+cam['t'])[2])
            if target <= 0:
                raise ValueError('Nonpositive SfM measurement')
            o['sfm_depth_z'] = target
            o['excluded_reasons'] = reliability(before[i], xy, point, o['sfm_reprojection_error_native_px'], SETTINGS)
            o['reliable'] = not o['excluded_reasons']
            o['track_length'] = len(point['observations'])
            o['track_parallax_deg'] = point['max_parallax_deg']
            o['anchor_quality'] = float(max(.1, min(1., point['max_parallax_deg']/10.)*
                min(1., len(point['observations'])/8.)/(1+o['sfm_reprojection_error_native_px']**2)))
        field, weights, supported, diagnostic = solve_field(before[i], arrays['rgb'][i], rows)
        fields[i], support[i], components[i] = field, weights, supported
        after = (before[i].astype(float)*np.exp(field)).astype(np.float32)
        arrays['depth_z'][i, ..., 0] = after
        evaluate_rows(before[i], after, rows)
        frames.append({'sample': sample, 'solver': diagnostic, 'observations': rows,
                       'excluded_reason_counts': dict(Counter(reason for o in rows for reason in o['excluded_reasons'])),
                       'correction_percentiles': np.percentile(field, [0, 5, 50, 95, 100]).tolist()})
        if i % 10 == 0 or i == len(before)-1:
            print('VIEW', i+1, sample['sfm_image'], 'anchors', diagnostic['anchors'], 'seconds', round(time.monotonic()-started, 2), flush=True)
    after = arrays['depth_z'][..., 0]
    if not (np.isfinite(after).all() and (after > 0).all()):
        raise ValueError('Output must remain full positive finite Z')
    world = np.empty((*after.shape, 3), np.float32)
    local = np.empty_like(world)
    for i, (depth, K, pose) in enumerate(zip(after, arrays['intrinsics'], arrays['camera_poses'])):
        local[i] = unproject(depth, K, np.eye(4))
        world[i] = unproject(depth, K, pose)
    arrays.update(pts3d=world, pts3d_cam=local, pre_field_depth_z=before[..., None],
                  log_depth_correction=fields[..., None], field_anchor_weight=support,
                  field_anchor_supported_component=components)
    np.savez_compressed(out/'predictions.npz', **arrays)
    clips = sorted({s['sourceClipHash'] for s in metadata['samples']})
    report = {'settings_predeclared': SETTINGS, 'source_kind': SOURCE_KIND, 'frames': frames,
        'fit_policy': 'Only reliable GLOBAL inner_fit landmark targets enter the normal equations or IRLS. No inner_select/outer target tuning. Three robust sweeps, four-neighbor RGB/original-logZ Laplacian, weak zero prior, bilinear anchor terms.',
        'solver': 'SciPy sparse SPD direct normal-equation solve, MMD_AT_PLUS_A ordering; no model/GPU',
        'all_sparse_quality': aggregate(frames), 'reliable_sparse_quality': aggregate(frames, reliable_only=True),
        'per_clip_all_sparse_quality': {clip: aggregate(frames, clip=clip) for clip in clips},
        'views': len(frames), 'clips': len(clips), 'positive_finite_fraction': 1., 'positive_pixels': int(after.size),
        'depth_range_before': [float(before.min()), float(before.max())],
        'depth_range_after': [float(after.min()), float(after.max())],
        'clamped_pixels': sum(f['solver']['clamped_pixels'] for f in frames),
        'fit_anchor_count': sum(f['solver']['anchors'] for f in frames),
        'culled_pixels': 0, 'filled_pixels': 0,
        'limitations': 'Landmark-guided local prior correction, not depth ground truth or proven dense multiview coherence. Sparse SfM geometry already used training observations. Edge-aware interpolation is not observation of unseen surfaces. No new pixels, backsides, surfaces or inpainting. Ghost elimination requires parent mesh/orbit evaluation.'}
    write_json(out/'field-report.json', report)
    if not all(digest(path) == h for path, h in hashes.items()):
        raise ValueError('Input mutation detected')
    peak = next(int(line.split()[1])/1024 for line in Path('/proc/self/status').read_text().splitlines() if line.startswith('VmHWM:'))
    if peak >= 1024:
        raise RuntimeError(f'Peak memory exceeded1GiB: {peak}MiB')
    run = copy.deepcopy(metadata)
    run.update(source_kind=SOURCE_KIND, source_prior=str(prior), source_sfm=str(sfm),
               source_sha256=hashes, inputs_unchanged=True, script_sha256=digest(__file__),
               field_settings=SETTINGS, threads=2, device='cpu', peak_rss_mib=peak,
               elapsed_seconds=time.monotonic()-started,
               artifacts={name: {'sha256': digest(out/name), 'bytes': (out/name).stat().st_size}
                          for name in ('predictions.npz', 'field-report.json', 'settings.json')})
    write_json(out/'run.json', run)
    evaluation = copy.deepcopy(read_json(prior/'heldout-evaluation.json'))
    if evaluation['input_run_sha256'] != digest(prior/'run.json'):
        raise ValueError('Heldout source run hash mismatch')
    evaluation.update(input_run=str(out), input_run_sha256=digest(out/'run.json'), source_kind=SOURCE_KIND,
        source_evaluation=str(prior/'heldout-evaluation.json'), source_evaluation_sha256=digest(prior/'heldout-evaluation.json'),
        reuse_not_new_independent_test=True,
        field_reuse_reason='Camera coordinates and K unchanged exactly; original five fit-only PnP localizations and all fit/test errors preserved. Field did not use heldout pixels or targets.')
    write_json(out/'heldout-evaluation.json', evaluation)
    print({'output': str(out), 'views': len(frames), 'positive_pixels': after.size, 'fit_anchors': report['fit_anchor_count'],
           'outer_all': report['all_sparse_quality']['outer_test'], 'outer_reliable': report['reliable_sparse_quality']['outer_test'],
           'clamped_pixels': report['clamped_pixels'], 'peak_rss_mib': peak, 'seconds': time.monotonic()-started}, flush=True)


if __name__ == '__main__':
    main()

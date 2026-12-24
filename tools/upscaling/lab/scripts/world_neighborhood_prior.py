#!/usr/bin/env python3
"""Dense learned Z priors calibrated to joint cross-video feature SfM cameras."""
import os
for _key in ('OMP_NUM_THREADS', 'OPENBLAS_NUM_THREADS', 'MKL_NUM_THREADS', 'NUMEXPR_NUM_THREADS'):
    os.environ[_key] = '2'

import argparse
from collections import Counter, defaultdict
import copy
import hashlib
from pathlib import Path
import time
import uuid

import numpy as np
from scipy.optimize import least_squares

from world_hybrid_prior import (apply_model, bilinear, camera_pose, digest, read_json,
                                resize_matrix, unproject, write_json)

ROOT = Path(__file__).resolve().parents[1]
BASE = ROOT/'data/world-reconstruction'
SFM = BASE/'neighborhood-sfm-20261024T100249Z-f0905117'
PRIORS = [BASE/n for n in ['mapanything-train-20261024T084509Z-1525151',
          'mapanything-train-20261024T094105Z-1587680',
          'mapanything-train-20261024T094630Z-1592924',
          'mapanything-train-20261024T095002Z-1595908']]
PILOT = ROOT/'data/locations/mushroom-approach/020c1001'
SOURCE_KIND = 'MapAnything depth prior + joint cross-video SfM cameras'


def landmark_split(pid):
    def bucket(salt):
        return int(hashlib.sha256(f'{salt}:{pid}'.encode()).hexdigest()[:8], 16) % 5
    if bucket('neighborhood-outer-v1') == 0:
        return 'outer_test'
    return 'inner_select' if bucket('neighborhood-inner-v1') == 0 else 'inner_fit'


def quality(pred, target):
    pred, target = np.asarray(pred), np.asarray(target)
    if not len(target):
        return {'count': 0}
    relative = np.abs(pred-target)/target
    return {'count': len(target), 'median_abs_relative': float(np.median(relative)),
            'p90_abs_relative': float(np.percentile(relative, 90)),
            'rmse_arbitrary_units': float(np.sqrt(np.mean((pred-target)**2)))}


def calibrate_nested(raw, target, splits, full):
    raw, target, splits = np.asarray(raw), np.asarray(target), np.asarray(splits)
    fit, select = splits == 'inner_fit', splits == 'inner_select'
    if fit.sum() < 12 or select.sum() < 4 or (splits == 'outer_test').sum() < 4:
        raise ValueError('Insufficient globally disjoint inner-fit/select/outer-test landmarks')
    if not (np.isfinite(full).all() and (full > 0).all()):
        raise ValueError('Source depth must already be finite positive at every pixel')
    scale = float(np.median(target[fit]/raw[fit]))
    models = [{'method': 'positive_depth_scale', 'scale': scale}]
    inverse_min = float(1/full.max())
    def residual(parameters):
        a, c = parameters
        return (a*(1/raw[fit]-inverse_min)+c)*target[fit]-1
    solution = least_squares(residual, [1/scale, inverse_min/scale],
                             bounds=([1e-10, 1e-10], [np.inf, np.inf]),
                             loss='soft_l1', f_scale=.05, max_nfev=150)
    a, c = solution.x
    models.append({'method': 'positive_inverse_depth_affine', 'a': float(a),
                   'b': float(c-a*inverse_min), 'minimum_denominator': float(c),
                   'solver_success': bool(solution.success), 'solver_nfev': int(solution.nfev)})
    for model in models:
        calibrated = apply_model(full, model)
        model['full_image'] = {'positive_finite_fraction': float(np.mean(np.isfinite(calibrated) & (calibrated > 0))),
                               'min': float(calibrated.min()), 'max': float(calibrated.max())}
        model['inner_fit'] = quality(apply_model(raw[fit], model), target[fit])
        model['inner_select'] = quality(apply_model(raw[select], model), target[select])
    simple, affine = models
    chosen = int(affine['solver_success'] and affine['full_image']['positive_finite_fraction'] == 1. and
                 affine['inner_select']['median_abs_relative'] < .95*simple['inner_select']['median_abs_relative'] and
                 affine['inner_select']['p90_abs_relative'] <= simple['inner_select']['p90_abs_relative'])
    # Outer targets are accessed only after the model and its parameters are frozen.
    outer = splits == 'outer_test'
    for model in models:
        model['outer_test'] = quality(apply_model(raw[outer], model), target[outer])
    return models, chosen


def plan_sources(union, documents, directories):
    lookup = {}
    for document, directory in zip(documents, directories):
        for index, sample in enumerate(document['samples']):
            lookup.setdefault(sample['sha256'], {'run': str(directory.resolve()), 'index': index,
                                                 'original_sample': sample})
    selected, ids = [], set()
    for row in union:
        if row['sha256'] not in lookup:
            raise ValueError(f"Missing dense source SHA {row['sha256']}")
        ref = copy.deepcopy(lookup[row['sha256']])
        sample = copy.deepcopy(ref['original_sample'])
        alias = row['aliases'][0]
        original_id = sample['sourceFrame']
        if alias['clip'] == '020c1001':
            source_id = alias['frame']
        else:
            source_id = original_id
        if source_id in ids:
            raise ValueError(f'Input synthetic source ID collision: {source_id}; no silent remapping')
        ids.add(source_id)
        sample.update(sourceFrame=source_id, sourceClipHash=alias['clip'], sourceVideoFrame=alias['frame'],
                      sfm_image=row['file'], input_sourceFrame=original_id,
                      dense_source_run=ref['run'], dense_source_index=ref['index'])
        if sample['sha256'] != row['sha256']:
            raise ValueError('SHA/source mapping mismatch')
        selected.append({'sample': sample, 'source': ref, 'union': row})
    return selected


def pooled(reports, clip=None, cross_only=False):
    output = {}
    subset = [r for r in reports if r['status'] == 'calibrated' and (clip is None or r['sample']['sourceClipHash'] == clip)]
    for split in ('inner_fit', 'inner_select', 'outer_test'):
        output[split] = {}
        for label in ('positive_depth_scale', 'positive_inverse_depth_affine', 'selected'):
            pred, target = [], []
            for r in subset:
                model = r['models'][r['chosen_index']] if label == 'selected' else next(m for m in r['models'] if m['method'] == label)
                obs = [o for o in r['observations'] if o['split'] == split and (not cross_only or o['cross_clip_landmark'])]
                pred.extend(apply_model(np.array([o['raw_prior_depth_z'] for o in obs]), model))
                target.extend(o['sfm_depth_z'] for o in obs)
            output[split][label] = quality(pred, target)
    return output


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--sfm', type=Path, default=SFM, help='JointSfM run containing union.json and report.json')
    parser.add_argument('--component', type=Path, default=Path('fixed-200/component-0'), help='Component relative to --sfm, or an absolute component directory')
    args = parser.parse_args()
    started = time.monotonic()
    sfm_run = args.sfm.resolve()
    sfm = args.component if args.component.is_absolute() else sfm_run/args.component
    union = read_json(sfm_run/'union.json')
    sfm_report = read_json(sfm_run/'report.json')
    calibration_prior = sfm_report['settings'].get('calibration_prior')
    cameras = read_json(sfm/'cameras.json')['cameras']
    byname = {c['image']: c for c in cameras}
    training_cameras = [c for c in cameras if c['role'] == 'train']
    common_native_K = np.array(training_cameras[0]['K'])
    if not all(np.array_equal(c['K'], common_native_K) for c in training_cameras):
        raise ValueError('Expected one shared fixed native calibration')
    missing = set(r['file'] for r in union)-{c['image'] for c in training_cameras}
    if missing:
        raise ValueError(f'Component does not register all union views: {sorted(missing)}')
    points = read_json(sfm/'points.json')
    held_rows = read_json(sfm/'heldout.json')
    documents = [read_json(d/'run.json') for d in PRIORS]
    planned = plan_sources(union, documents, PRIORS)
    if len(planned) != 53 or sum(r['sample']['sourceClipHash'] == '020c1001' for r in planned) != 20:
        raise ValueError('Expected all53 train views, including all20 primary views')
    heldout = documents[0]['heldout']
    forbidden = {s['sha256'] for s in heldout}
    if forbidden & {r['sample']['sha256'] for r in planned}:
        raise ValueError('Heldout contamination')
    inputs = [sfm_run/'union.json', sfm_run/'report.json', sfm/'cameras.json', sfm/'points.json', sfm/'heldout.json', PILOT/'manifest.json']
    expected = {}
    for d, document in zip(PRIORS, documents):
        if document['status'] != 'completed' or document['mode'] != 'train':
            raise ValueError('Dense source must be a completed training run')
        inputs.extend([d/'run.json', d/'predictions.npz'])
        expected[str(d/'predictions.npz')] = document['artifacts']['predictions.npz']['sha256']
        pilot = Path(document.get('input_pilot', PILOT))
        inputs.append(pilot/'manifest.json')
        expected[str(pilot/'manifest.json')] = document['manifest_sha256']
        for sample in document['samples']+document['heldout']:
            path = pilot/'images'/sample['file']
            expected[str(path)] = sample['sha256']
        for original in document.get('originals', []):
            path = Path(original['path'])
            if not path.is_absolute():
                path = pilot/path
            expected[str(path.resolve())] = original['sha256']
    for r in union:
        expected[str(sfm_run/'images'/r['file'])] = r['sha256']
    for path in inputs:
        actual = digest(path)
        if str(path) in expected and actual != expected[str(path)]:
            raise ValueError(f'Input hash mismatch: {path}')
        expected[str(path)] = actual
    for path, h in expected.items():
        if digest(path) != h:
            raise ValueError(f'Input hash mismatch: {path}')
    out = BASE/('neighborhood-prior-'+time.strftime('%Y%m%dT%H%M%SZ', time.gmtime())+'-'+uuid.uuid4().hex[:8])
    out.mkdir(mode=0o700)
    print('OUTPUT', out, flush=True)
    n, h, w = len(planned), 252, 336
    raw = np.empty((n, h, w), np.float32)
    rgb = np.empty((n, h, w, 3), np.uint8)
    conf = np.empty((n, h, w), np.float32)
    mask = np.empty((n, h, w), bool)
    for directory in PRIORS:
        with np.load(directory/'predictions.npz', allow_pickle=False) as archive:
            values = {k: archive[k] for k in ('depth_z', 'rgb', 'conf', 'non_ambiguous_mask', 'source_frames')}
            for i, r in enumerate(planned):
                if r['source']['run'] != str(directory.resolve()):
                    continue
                j = r['source']['index']
                if int(values['source_frames'][j]) != r['source']['original_sample']['sourceFrame']:
                    raise ValueError('Raw archive/source sample index mismatch')
                raw[i], rgb[i], conf[i], mask[i] = values['depth_z'][j, ..., 0], values['rgb'][j], values['conf'][j], values['non_ambiguous_mask'][j]
        del values
    resize = resize_matrix([320, 240], [336, 252])
    point_clips = {p['id']: {byname[o['image']]['provenance']['aliases'][0]['clip'] for o in p['observations']} for p in points}
    observations = defaultdict(list)
    for p in points:
        for o in p['observations']:
            cam = byname[o['image']]
            depth = float((np.array(cam['R']) @ p['xyz']+cam['t'])[2])
            xy = (resize @ [*o['xy'], 1])[:2]
            observations[o['image']].append({'point_id': p['id'], 'split': landmark_split(p['id']),
                'xy_native': o['xy'], 'xy_processed': xy.tolist(), 'sfm_depth_z': depth,
                'cross_clip_landmark': len(point_clips[p['id']]) > 1,
                'sfm_reprojection_error_native_px': o['error_px']})
    depth = np.empty_like(raw)
    poses, intrinsics, reports, kept = [], [], [], []
    fit_started = time.monotonic()
    for i, r in enumerate(planned):
        sample = r['sample']
        cam = byname[sample['sfm_image']]
        if cam['role'] != 'train' or not np.array_equal(cam['K'], common_native_K):
            raise ValueError('Expected shared fixed native training calibration')
        rows = observations[sample['sfm_image']]
        for row in rows:
            row['raw_prior_depth_z'] = bilinear(raw[i], row['xy_processed'])
        report = {'sample': sample, 'source': r['source'], 'observations': rows}
        reports.append(report)
        try:
            models, chosen = calibrate_nested([o['raw_prior_depth_z'] for o in rows], [o['sfm_depth_z'] for o in rows],
                                               [o['split'] for o in rows], raw[i].astype(float))
        except ValueError as exc:
            report.update(status='rejected_insufficient_fit_support', error=str(exc))
            continue
        depth[i] = apply_model(raw[i].astype(float), models[chosen]).astype(np.float32)
        report.update(status='calibrated', models=models, chosen_index=chosen, selected_method=models[chosen]['method'],
                      split_counts=dict(Counter(o['split'] for o in rows)))
        poses.append(camera_pose(cam))
        intrinsics.append(resize @ np.array(cam['K']))
        kept.append(i)
    fit_seconds = time.monotonic()-fit_started
    # Failed views are explicitly listed, never assigned an arbitrary fallback scale.
    depth, raw, rgb, conf, mask = [a[kept] for a in (depth, raw, rgb, conf, mask)]
    selected = [planned[i] for i in kept]
    poses, intrinsics = np.array(poses), np.array(intrinsics)
    if not len(selected):
        write_json(out/'rejected.json', reports)
        raise ValueError('No view has sufficient nested calibration support')
    world = np.empty((*depth.shape, 3), np.float32)
    local = np.empty_like(world)
    for i, (d, K, pose) in enumerate(zip(depth, intrinsics, poses)):
        local[i] = unproject(d, K, np.eye(4)).astype(np.float32)
        world[i] = unproject(d, K, pose).astype(np.float32)
    if not (np.isfinite(depth).all() and (depth > 0).all() and np.isfinite(world).all() and np.isfinite(local).all()):
        raise ValueError('Full-image positive finite output required; no culling or filling permitted')
    samples = [r['sample'] for r in selected]
    np.savez_compressed(out/'predictions.npz', depth_z=depth[..., None], raw_depth_z=raw[..., None],
                        rgb=rgb, conf=conf, non_ambiguous_mask=mask, camera_poses=poses,
                        intrinsics=intrinsics, pts3d=world, pts3d_cam=local,
                        source_frames=np.array([s['sourceFrame'] for s in samples], np.int32))
    clips = sorted({s['sourceClipHash'] for s in samples})
    calibration = {'source_kind': SOURCE_KIND, 'frames': reports, 'fit_seconds': fit_seconds,
        'split_policy': 'GLOBAL pointID SHA256 neighborhood-outer-v1 modulo5==0 outer_test; others use independent neighborhood-inner-v1 modulo5==0 inner_select, else inner_fit',
        'selection_policy': 'Both models fitted on inner_fit only; affine chosen only for >=5% inner_select median relative improvement with no p90 worsening; frozen models evaluated on untouched outer_test, no refit',
        'positive_affine': 'a>0,c>0; denominator=a*(1/depth-1/full_raw_max)+c guarantees positive over every original pixel',
        'test_caveat': 'Outer targets unused for depth fit/selection, but landmarks and camera geometry themselves were optimized by training-only SfM; not independent depth ground truth.',
        'attempted_views': n, 'calibrated_views': len(samples), 'rejected_views': n-len(samples),
        'per_clip_views': dict(Counter(s['sourceClipHash'] for s in samples)),
        'selected_models': dict(Counter(r.get('selected_method') for r in reports if r['status'] == 'calibrated')),
        'full_image_positive_finite_fraction': 1., 'positive_depth_pixels': int(depth.size),
        'culled_pixels': 0, 'filled_pixels': 0, 'depth_min_max': [float(depth.min()), float(depth.max())],
        'pooled_sparse_quality': pooled(reports), 'cross_clip_landmark_quality': pooled(reports, cross_only=True),
        'per_clip_sparse_quality': {clip: pooled(reports, clip=clip) for clip in clips},
        'native_K': common_native_K.tolist(), 'calibration_prior': calibration_prior,
        'limitations': 'Per-view depth calibration does not enforce exact dense multiview agreement. Unknown assumed focal, arbitrary SfM scale, learned prior uncertainty and unobserved backsides remain. No surface built.'}
    write_json(out/'calibration.json', calibration)
    write_json(out/'rejected.json', [r for r in reports if r['status'] != 'calibrated'])
    unchanged = all(digest(path) == value for path, value in expected.items())
    if not unchanged:
        raise ValueError('Input mutation detected')
    peak = next(int(line.split()[1])/1024 for line in Path('/proc/self/status').read_text().splitlines() if line.startswith('VmHWM:'))
    if peak >= 1024:
        raise RuntimeError(f'Exceeded1GiB process memory: {peak}MiB')
    metadata = {'status': 'completed', 'mode': 'train', 'source_kind': SOURCE_KIND,
        'samples': samples, 'heldout': heldout, 'input_pilot': str(PILOT.resolve()),
        'manifest_sha256': digest(PILOT/'manifest.json'), 'source_sfm': str(sfm),
        'source_prior_runs': [str(d) for d in PRIORS], 'source_sha256': expected, 'inputs_unchanged': unchanged,
        'source_references': [r['source'] for r in selected],
        'resolution': {'native_wh': [320, 240], 'processed_wh': [336, 252], 'pixel_center_matrix': resize.tolist(),
                       'source_to_processed_matrix': resize.tolist(), 'camera_resize': 'Kprocessed = halfpixel resize matrix @ Knative'},
        'scale': 'arbitrary joint SfM units, NOT metric',
        'focal': 'NEURAL-INFERRED shared PINHOLE prior, NOT known FOV or ground truth' if calibration_prior else 'fixed shared SfM calibration ASSUMPTION, NOT known/recovered FOV',
        'native_K': common_native_K.tolist(), 'calibration_prior': calibration_prior,
        'camera_convention': 'camera_poses cam2world +Zforward +Ydown; fullimage pinhole unprojection of calibratedZ',
        'script_sha256': digest(__file__), 'threads': 2, 'device': 'cpu',
        'positive_depth_pixels': int(depth.size), 'positive_finite_fraction': 1.,
        'fit_seconds': fit_seconds, 'elapsed_seconds': time.monotonic()-started, 'peak_rss_mib': peak,
        'artifacts': {name: {'sha256': digest(out/name), 'bytes': (out/name).stat().st_size}
                      for name in ('predictions.npz', 'calibration.json', 'rejected.json')}}
    write_json(out/'run.json', metadata)
    point_lookup = {p['id']: p['xyz'] for p in points}
    evaluation = {'input_run': str(out), 'input_run_sha256': digest(out/'run.json'), 'source_kind': SOURCE_KIND,
        'intrinsics': intrinsics[0].tolist(), 'reuse_not_new_independent_test': True,
        'source_heldout_sha256': digest(sfm/'heldout.json'), 'source_cameras_sha256': digest(sfm/'cameras.json'),
        'method': 'Reuse five separately fit-only PnP-localized joint-SfM cameras and their original disjoint fit/test observations without refit',
        'limits': 'Conditional reused localization, not new camera/depth ground truth. PnP outliers preserved; no heldout image was used for depth calibration or neural inference.', 'frames': []}
    for sample in heldout:
        cam = byname[sample['file']]
        row = next(r for r in held_rows if r['file'] == sample['file'])
        obs = row['correspondences']
        evaluation['frames'].append({'sample': sample, 'localized': row['status'] == 'localized',
            'world_to_camera_rotation': cam['R'], 'world_to_camera_translation': cam['t'],
            'intrinsics': (resize @ np.array(cam['K'])).tolist(),
            'fit_ids': [o['keypoint'] for o in obs if o['split'] == 'fit'],
            'test_ids': [o['keypoint'] for o in obs if o['split'] == 'test'],
            'feature_ids': [o['keypoint'] for o in obs], 'points3d': [point_lookup[o['point_id']] for o in obs],
            'observations_processed': [(resize @ [*o['xy'], 1])[:2].tolist() for o in obs],
            'correspondences': obs, 'source_localization': row,
            'test_summary_native': row['test_reprojection_px'], 'test_positive_depth_fraction': row['test_positive_depth_fraction']})
    write_json(out/'heldout-evaluation.json', evaluation)
    print({'output': str(out), 'views': len(samples), 'clips': len(clips), 'positive_pixels': depth.size,
           'positive_fraction': 1., 'selected_models': calibration['selected_models'],
           'outer_quality': calibration['pooled_sparse_quality']['outer_test'],
           'peak_rss_mib': peak, 'elapsed_seconds': time.monotonic()-started}, flush=True)


if __name__ == '__main__':
    main()

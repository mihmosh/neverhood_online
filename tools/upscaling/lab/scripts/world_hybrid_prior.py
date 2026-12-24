#!/usr/bin/env python3
"""Full-image MapAnything depth prior anchored to exported SfM cameras/points only."""
import os

for _key in ('OMP_NUM_THREADS', 'OPENBLAS_NUM_THREADS', 'MKL_NUM_THREADS', 'NUMEXPR_NUM_THREADS'):
    os.environ[_key] = '2'

import argparse
import hashlib
import json
from pathlib import Path
import time
import uuid

import numpy as np
from scipy.optimize import least_squares

ROOT = Path(__file__).resolve().parents[1]
BASE = ROOT / 'data/world-reconstruction'
PRIOR = BASE / 'mapanything-train-20261024T084509Z-1525151'
SFM = BASE / '020c1001-cpu-20261024T082653Z-2c4f489f/focal-200'
MANIFEST = ROOT / 'data/locations/mushroom-approach/020c1001/manifest.json'


def digest(path):
    h = hashlib.sha256()
    with Path(path).open('rb') as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b''):
            h.update(block)
    return h.hexdigest()


def read_json(path):
    return json.loads(Path(path).read_text())


def write_json(path, value):
    Path(path).write_text(json.dumps(value, indent=2, allow_nan=False) + '\n')


def resize_matrix(native_wh, processed_wh):
    sx, sy = np.asarray(processed_wh, float) / native_wh
    return np.array([[sx, 0, (sx - 1) / 2], [0, sy, (sy - 1) / 2], [0, 0, 1.]])


def camera_pose(camera):
    rotation, translation = np.asarray(camera['R']), np.asarray(camera['t'])
    pose = np.eye(4)
    pose[:3, :3] = rotation.T
    pose[:3, 3] = -rotation.T @ translation
    return pose


def unproject(depth, intrinsic, pose):
    yy, xx = np.indices(depth.shape)
    rays = np.stack((xx, yy, np.ones_like(xx)), -1) @ np.linalg.inv(intrinsic).T
    return (rays * depth[..., None]) @ pose[:3, :3].T + pose[:3, 3]


def is_test(point_id):
    # Partition globally by landmark, so repeated observations cannot cross the split.
    return int(hashlib.sha256(f'hybrid-v1:{point_id}'.encode()).hexdigest()[:8], 16) % 3 == 0


def bilinear(depth, xy):
    xy = np.asarray(xy)
    h, w = depth.shape
    if not ((xy >= 0).all() and (xy <= [w - 1, h - 1]).all()):
        raise ValueError('Sparse observation outside processed image')
    x, y = xy
    x0, y0 = int(np.floor(x)), int(np.floor(y))
    x1, y1 = min(x0 + 1, w - 1), min(y0 + 1, h - 1)
    return float((1-y+y0)*((1-x+x0)*depth[y0, x0]+(x-x0)*depth[y0, x1]) +
                 (y-y0)*((1-x+x0)*depth[y1, x0]+(x-x0)*depth[y1, x1]))


def metrics(predicted, target):
    relative = np.abs(predicted - target) / target
    return {'count': len(target), 'median_abs_relative': float(np.median(relative)),
            'p90_abs_relative': float(np.percentile(relative, 90)),
            'rmse_arbitrary_units': float(np.sqrt(np.mean((predicted-target)**2))),
            'median_abs_log_ratio': float(np.median(np.abs(np.log(predicted/target))))}


def apply_model(depth, model):
    if model['method'] == 'positive_depth_scale':
        return depth * model['scale']
    return 1 / (model['a'] / depth + model['b'])


def calibrate(raw, target, test, full_depth):
    raw, target, test = np.asarray(raw), np.asarray(target), np.asarray(test, bool)
    if (~test).sum() < 8 or test.sum() < 4:
        raise ValueError('Insufficient disjoint sparse fit/test observations')
    if not (np.isfinite(full_depth).all() and (full_depth > 0).all()):
        raise ValueError('Prior must already have finite positive full-image depth; no filling/culling')
    scale = float(np.median(target[~test] / raw[~test]))
    models = [{'method': 'positive_depth_scale', 'scale': scale}]
    minimum_inverse = float(1 / full_depth.max())
    # a>0 and c>0 guarantee a/d+b = a*(1/d-min_inverse)+c >0 on every pixel.
    def residual(parameters):
        a, c = parameters
        return (a * (1/raw[~test] - minimum_inverse) + c) * target[~test] - 1
    result = least_squares(residual, [1/scale, minimum_inverse/scale],
                           bounds=([1e-10, 1e-10], [np.inf, np.inf]),
                           loss='soft_l1', f_scale=.05, max_nfev=100)
    a, c = result.x
    models.append({'method': 'positive_inverse_depth_affine', 'a': float(a),
                   'b': float(c-a*minimum_inverse), 'minimum_denominator': float(c),
                   'solver_success': bool(result.success), 'solver_nfev': result.nfev})
    for model in models:
        calibrated = apply_model(full_depth, model)
        model['full_image'] = {'positive_finite_fraction': float(np.mean(np.isfinite(calibrated) & (calibrated > 0))),
                               'min': float(calibrated.min()), 'max': float(calibrated.max()),
                               'max_min_ratio': float(calibrated.max()/calibrated.min())}
        predicted = apply_model(raw, model)
        model['fit'] = metrics(predicted[~test], target[~test])
        model['test'] = metrics(predicted[test], target[test])
    simple, affine = models
    # Prefer the simpler fit unless test median improves >=5% without worsening test tail.
    choose_affine = (affine['solver_success'] and affine['full_image']['positive_finite_fraction'] == 1 and
                     affine['test']['median_abs_relative'] < .95*simple['test']['median_abs_relative'] and
                     affine['test']['p90_abs_relative'] <= simple['test']['p90_abs_relative'])
    return models, int(choose_affine)


def pooled_quality(reports):
    summary = {}
    for method in ('positive_depth_scale', 'positive_inverse_depth_affine', 'selected'):
        summary[method] = {}
        for split in ('fit', 'test'):
            predicted, target = [], []
            for row in reports:
                name = row['selected_method'] if method == 'selected' else method
                model = next(m for m in row['models'] if m['method'] == name)
                observations = [r for r in row['correspondences'] if r['split'] == split]
                predicted.extend(apply_model(np.array([r['raw_prior_depth_z'] for r in observations]), model))
                target.extend(r['sfm_depth_z'] for r in observations)
            summary[method][split] = metrics(np.array(predicted), np.array(target))
    return summary


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--prior', type=Path, default=PRIOR)
    parser.add_argument('--sfm', type=Path, default=SFM)
    parser.add_argument('--manifest', type=Path, default=MANIFEST)
    parser.add_argument('--output-root', type=Path, default=BASE)
    args = parser.parse_args()
    started = time.monotonic()
    source_paths = [args.prior/'run.json', args.prior/'predictions.npz', args.manifest,
                    args.sfm/'cameras.json', args.sfm/'points.json', args.sfm/'heldout.json']
    source_hashes = {str(p.resolve()): digest(p) for p in source_paths}
    prior = read_json(args.prior/'run.json')
    if prior['status'] != 'completed' or prior['mode'] != 'train':
        raise ValueError('Expected completed native training prior')
    prediction_hash = digest(args.prior/'predictions.npz')
    expected = prior.get('artifacts', {}).get('predictions.npz', {}).get('sha256')
    if expected and prediction_hash != expected:
        raise ValueError('Native prediction hash mismatch')
    manifest_hash = digest(args.manifest)
    if manifest_hash != prior['manifest_sha256']:
        raise ValueError('Original manifest hash mismatch')
    original = {s['file']: s for s in read_json(args.manifest)['samples']}
    for sample in prior['samples'] + prior['heldout']:
        if any(original[sample['file']][k] != sample[k] for k in ('sourceFrame', 'sha256')):
            raise ValueError('Manifest sample mismatch')
    cameras = {c['image']: c for c in read_json(args.sfm/'cameras.json')['cameras']}
    points = read_json(args.sfm/'points.json')
    heldout = read_json(args.sfm/'heldout.json')
    with np.load(args.prior/'predictions.npz', allow_pickle=False) as data:
        raw = data['depth_z'][..., 0].copy()
        rgb, frames = data['rgb'].copy(), data['source_frames'].copy()
    if len(raw) != 20 or frames.tolist() != [s['sourceFrame'] for s in prior['samples']]:
        raise ValueError('Expected original 20 training samples in order')
    if len(prior['heldout']) != 5 or set(frames.tolist()) & {s['sourceFrame'] for s in prior['heldout']}:
        raise ValueError('Train/heldout contamination')
    native_wh = prior['resolution']['native_wh']
    processed_wh = list(raw.shape[1:][::-1])
    if processed_wh != prior['resolution']['processed_wh'] or rgb.shape != (*raw.shape, 3):
        raise ValueError('Resolution/RGB mismatch')
    resize = resize_matrix(native_wh, processed_wh)
    observations = {s['file']: [] for s in prior['samples']}
    for point in points:
        for observation in point['observations']:
            name = observation['image']
            if name not in observations:
                continue
            cam = cameras[name]
            z = float((np.asarray(cam['R']) @ point['xyz'] + cam['t'])[2])
            if z <= 0:
                raise ValueError('Nonpositive exported sparse depth')
            xy = (resize @ [*observation['xy'], 1])[:2]
            observations[name].append({'point_id': point['id'], 'keypoint': observation['keypoint'],
                'xy_native': observation['xy'], 'xy_processed': xy.tolist(), 'sfm_depth_z': z,
                'sfm_reprojection_error_native_px': observation['error_px'],
                'split': 'test' if is_test(point['id']) else 'fit'})
    calibrated, poses, intrinsics, reports = [], [], [], []
    fit_started = time.monotonic()
    for i, sample in enumerate(prior['samples']):
        cam, rows = cameras[sample['file']], observations[sample['file']]
        if cam['role'] != 'train':
            raise ValueError('Camera role mismatch')
        for row in rows:
            row['raw_prior_depth_z'] = bilinear(raw[i], row['xy_processed'])
        values = np.array([r['raw_prior_depth_z'] for r in rows])
        target = np.array([r['sfm_depth_z'] for r in rows])
        test = np.array([r['split'] == 'test' for r in rows])
        models, chosen = calibrate(values, target, test, raw[i].astype(float))
        calibrated.append(apply_model(raw[i].astype(float), models[chosen]).astype(np.float32))
        poses.append(camera_pose(cam))
        intrinsics.append(resize @ cam['K'])
        reports.append({'sample': sample, 'models': models, 'selected_method': models[chosen]['method'],
                        'correspondences': rows})
    fit_seconds = time.monotonic()-fit_started
    if fit_seconds > 10:
        raise RuntimeError(f'Calibration exceeded 10 second budget: {fit_seconds}')
    depth, poses, intrinsics = np.stack(calibrated), np.stack(poses), np.stack(intrinsics)
    world = np.stack([unproject(d, k, p) for d, k, p in zip(depth, intrinsics, poses)]).astype(np.float32)
    if not (np.isfinite(depth).all() and (depth > 0).all() and np.isfinite(world).all()):
        raise ValueError('Invalid full-image output')
    output = args.output_root / ('hybrid-prior-'+time.strftime('%Y%m%dT%H%M%SZ', time.gmtime())+'-'+uuid.uuid4().hex[:8])
    output.mkdir(mode=0o700)
    np.savez_compressed(output/'predictions.npz', depth_z=depth[..., None], raw_depth_z=raw[..., None],
                        camera_poses=poses, intrinsics=intrinsics, pts3d=world, rgb=rgb, source_frames=frames)
    report = {'source_kind': 'MapAnything-depth+SfM-cameras', 'fit_seconds': fit_seconds,
        'split': 'SHA256(hybrid-v1:point_id) first32bits modulo3 == 0 test; otherwise fit; global landmark disjoint',
        'selection': 'Inverse-depth affine only if test median relative error improves >=5% and p90 does not worsen; no test refit',
        'test_caveat': 'Sparse selection-validation only, used to choose model, not independent final evaluation. SfM geometry itself was fit using these observations; not real depth ground truth.',
        'full_image_positive_finite_fraction': 1.0, 'culled_pixels': 0, 'filled_pixels': 0,
        'depth_min_max': [float(depth.min()), float(depth.max())], 'frames': reports,
        'pooled_sparse_quality': pooled_quality(reports),
        'limitations': 'Arbitrary scale and assumed native focal 200, physical focal unknown. Full-image prior coverage does not establish coherent multiview geometry or render coverage. No mesh or heldout render computed here.'}
    write_json(output/'calibration.json', report)
    if source_hashes != {str(p.resolve()): digest(p) for p in source_paths}:
        raise ValueError('Source files changed during execution')
    resolution = dict(prior['resolution'], source_to_processed_matrix=resize.tolist(),
                      pixel_center_matrix=resize.tolist(), camera_resize='K_processed = pixel_center_matrix @ K_native',
                      depth_shape=list(depth[..., None].shape), rgb_shape=list(rgb.shape))
    metadata = {'mode': 'train', 'status': 'completed', 'source_kind': 'MapAnything-depth+SfM-cameras',
        'samples': prior['samples'], 'heldout': prior['heldout'], 'manifest_sha256': manifest_hash,
        'resolution': resolution, 'source_prior': str(args.prior.resolve()), 'source_sfm': str(args.sfm.resolve()),
        'source_hashes': source_hashes, 'source_hashes_unchanged_after_compute': True,
        'script_sha256': digest(__file__), 'threads': 2, 'device': 'cpu',
        'scale': 'arbitrary SfM units, not metric', 'focal': 'assumed native 200; true focal unknown',
        'camera_convention': 'camera_poses cam2world; +z forward, +y down; pinhole pts3d unprojection',
        'raw_depth': 'raw_depth_z preserves native MapAnything full-image z prior without camera estimates',
        'fit_seconds': fit_seconds, 'elapsed_seconds_before_heldout_export': time.monotonic()-started,
        'artifacts': {n: {'sha256': digest(output/n), 'bytes': (output/n).stat().st_size}
                      for n in ('predictions.npz', 'calibration.json')}}
    write_json(output/'run.json', metadata)
    point_lookup = {p['id']: p['xyz'] for p in points}
    evaluation = {'input_run': str(output.resolve()), 'input_run_sha256': digest(output/'run.json'),
        'source_kind': metadata['source_kind'], 'intrinsics': intrinsics[0].tolist(),
        'method': 'Reuse already separately localized SfM heldout cameras and original correspondence fit/test split; no new fitting',
        'reuse_not_new_independent_test': True, 'source_heldout_sha256': digest(args.sfm/'heldout.json'),
        'source_cameras_sha256': digest(args.sfm/'cameras.json'),
        'limits': 'Conditional reused SfM localization residuals, not ground-truth geometry or independent test; no heldout neural inference.',
        'frames': []}
    for sample in prior['heldout']:
        cam = cameras[sample['file']]
        row = next(r for r in heldout if r['file'] == sample['file'])
        if cam['role'] != 'heldout_localization_only' or row['status'] != 'localized' or row['sourceFrame'] != sample['sourceFrame']:
            raise ValueError('Expected separately localized heldout camera')
        common_k = resize @ cam['K']
        np.testing.assert_allclose(common_k, intrinsics[0], atol=1e-12)
        correspondence = row['correspondences']
        fit_ids = [r['keypoint'] for r in correspondence if r['split'] == 'fit']
        test_ids = [r['keypoint'] for r in correspondence if r['split'] == 'test']
        if set(fit_ids) & set(test_ids):
            raise ValueError('Heldout correspondence split overlap')
        evaluation['frames'].append({'sample': sample, 'localized': True,
            'world_to_camera_rotation': cam['R'], 'world_to_camera_translation': cam['t'],
            'fit_ids': fit_ids, 'test_ids': test_ids, 'feature_ids': [r['keypoint'] for r in correspondence],
            'points3d': [point_lookup[r['point_id']] for r in correspondence],
            'observations_processed': [(resize @ [*r['xy'], 1])[:2].tolist() for r in correspondence],
            'correspondences': correspondence, 'source_localization': row,
            'test_summary_native': row['test_reprojection_px'],
            'test_positive_depth_fraction': row['test_positive_depth_fraction'],
            'source_reference': {'path': str((args.sfm/'heldout.json').resolve()), 'file': sample['file']}})
    write_json(output/'heldout-evaluation.json', evaluation)
    print(json.dumps({'output': str(output), 'fit_seconds': fit_seconds,
        'selected_methods': [r['selected_method'] for r in reports],
        'pooled_sparse_quality': report['pooled_sparse_quality'],
        'depth_min_max': report['depth_min_max'],
        'positive_finite_fraction': 1.0, 'elapsed_seconds': time.monotonic()-started}, indent=2))


if __name__ == '__main__':
    main()

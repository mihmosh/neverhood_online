#!/usr/bin/env python3
"""Anchor additional learned-depth views to immutable primary image correspondences."""
import os

for _key in ('OMP_NUM_THREADS', 'OPENBLAS_NUM_THREADS', 'MKL_NUM_THREADS', 'NUMEXPR_NUM_THREADS'):
    os.environ[_key] = '2'

import argparse
import copy
import hashlib
from pathlib import Path
import resource
import time
import uuid

import cv2
import numpy as np

from world_hybrid_prior import (BASE, PRIOR, apply_model, bilinear, calibrate,
                                digest, metrics, read_json, resize_matrix,
                                unproject, write_json)

DEFAULT = BASE/'merged-world-20261024T094642Z-5798e0dd'


def split_group(group, salt='outer-v1'):
    return int(hashlib.sha256(f'{salt}:{group}'.encode()).hexdigest()[:8], 16) % 3 == 0


def summarize(values):
    values = np.asarray(values)
    if not len(values):
        return {'count': 0}
    return {'count': len(values), 'median': float(np.median(values)),
            'p90': float(np.percentile(values, 90)), 'rmse': float(np.sqrt(np.mean(values**2)))}


def peak_memory_mib():
    # ru_maxrss can include the pre-exec launcher high-water mark on this host.
    for line in Path('/proc/self/status').read_text().splitlines():
        if line.startswith('VmHWM:'):
            return int(line.split()[1])/1024
    raise RuntimeError('Cannot verify process memory cap')


def project(points, k, pose):
    inverse = np.linalg.inv(pose)
    local = points @ inverse[:3, :3].T + inverse[:3, 3]
    pixels = local @ k.T
    return pixels[:, :2]/pixels[:, 2:], local[:, 2]


def fit_pose(points, pixels, k, test, scale_xy):
    fit = ~test
    if fit.sum() < 12 or test.sum() < 12:
        return None
    cv2.setRNGSeed(20261024)
    ok, rvec, tvec, inliers = cv2.solvePnPRansac(
        points[fit], pixels[fit], k, None, iterationsCount=1500,
        reprojectionError=3*float(min(scale_xy)), confidence=.999,
        flags=cv2.SOLVEPNP_EPNP)
    if not ok or inliers is None or len(inliers) < 12:
        return None
    ids = np.flatnonzero(fit)[inliers.ravel()]
    rvec, tvec = cv2.solvePnPRefineLM(points[ids], pixels[ids], k, None, rvec, tvec)
    rotation = cv2.Rodrigues(rvec)[0]
    pose = np.eye(4)
    pose[:3, :3], pose[:3, 3] = rotation.T, -rotation.T @ tvec.ravel()
    uv, z = project(points, k, pose)
    error = np.linalg.norm((uv-pixels)/scale_xy, axis=1)
    fit_inliers = fit & (error < 3) & (z > 0)
    accepted = registration_gate(int(fit_inliers.sum()), error[test], z[test])
    return {'pose': pose, 'errors_native': error, 'depths': z,
            'fit_inliers': fit_inliers, 'accepted': accepted,
            'ransac_fit_inlier_ids': ids.tolist()}


def registration_gate(fit_inliers, test_errors, test_depths):
    return bool(fit_inliers >= 12 and len(test_errors) >= 12 and
                np.mean(test_depths > 0) >= .95 and np.mean(test_errors < 3) >= .5)


def matches_to_base(features, query, depths, intrinsics, poses):
    keypoints, descriptors = query
    if descriptors is None:
        return []
    matcher = cv2.BFMatcher(cv2.NORM_L2)
    candidates = []
    for view, (base_keypoints, base_descriptors) in enumerate(features):
        if base_descriptors is None:
            continue
        for pair in matcher.knnMatch(descriptors, base_descriptors, k=2):
            if len(pair) != 2 or pair[0].distance >= .75*pair[1].distance:
                continue
            m = pair[0]
            uv, base_uv = keypoints[m.queryIdx].pt, base_keypoints[m.trainIdx].pt
            candidates.append((m.distance, m.queryIdx, view, m.trainIdx, uv, base_uv))
    rows, used_query, used_target_group, used_base_group = [], set(), set(), set()
    for distance, feature, view, base_feature, uv, base_uv in sorted(candidates):
        group = tuple((np.asarray(uv)//4).astype(int).tolist())
        base_group = (view, *tuple((np.asarray(base_uv)//4).astype(int).tolist()))
        if feature in used_query or group in used_target_group or base_group in used_base_group:
            continue
        z = bilinear(depths[view], base_uv)
        ray = np.linalg.solve(intrinsics[view], [*base_uv, 1.])
        point = (ray*z) @ poses[view, :3, :3].T + poses[view, :3, 3]
        if not np.isfinite(point).all() or z <= 0:
            continue
        used_query.add(feature)
        used_target_group.add(group)
        used_base_group.add(base_group)
        rows.append({'feature_id': feature, 'pixel_group': list(group), 'base_view': view,
            'base_feature_id': base_feature, 'base_pixel_group': list(base_group),
            'xy_processed': list(uv), 'base_xy_processed': list(base_uv),
            'point3d': point.tolist(), 'descriptor_distance': float(distance),
            'split': 'test' if split_group(group) else 'fit'})
    return rows


def calibrate_inliers(raw, rows, fit_result):
    eligible = np.flatnonzero(fit_result['fit_inliers'])
    values = np.array([bilinear(raw, rows[j]['xy_processed']) for j in eligible])
    target = fit_result['depths'][eligible]
    inner_test = np.array([split_group(rows[j]['pixel_group'], 'inner-v1') for j in eligible])
    if inner_test.sum() < 4 or (~inner_test).sum() < 8:
        raise ValueError('Insufficient fit-inlier inner split for calibration')
    models, chosen = calibrate(values, target, inner_test, raw.astype(float))
    result = apply_model(raw.astype(float), models[chosen]).astype(np.float32)
    sampled_raw = np.array([bilinear(raw, row['xy_processed']) for row in rows])
    for model in models:
        # Outer test never contributes to depth fitting or model choice.
        positive_test = [j for j, row in enumerate(rows) if row['split'] == 'test' and fit_result['depths'][j] > 0]
        observed = np.array([bilinear(raw, rows[j]['xy_processed']) for j in positive_test])
        model['outer_test_positive_depth'] = metrics(apply_model(observed, model), fit_result['depths'][positive_test])
        model['calibrated_sparse_depths_all_correspondences'] = apply_model(sampled_raw, model).tolist()
        model['sparse_depth_residuals_all_correspondences'] = (apply_model(sampled_raw, model)-fit_result['depths']).tolist()
    return result, {'models': models, 'selected_method': models[chosen]['method'],
                    'raw_sparse_depths_all_correspondences': sampled_raw.tolist(),
                    'target_sparse_depths_all_correspondences': fit_result['depths'].tolist(),
                    'fit_inlier_correspondence_indices': eligible.tolist(),
                    'inner_test_correspondence_indices': eligible[inner_test].tolist(),
                    'inner_fit_correspondence_indices': eligible[~inner_test].tolist(),
                    'selection': '5% inner-test median improvement and no p90 worsening; no outer-test tuning/refit'}


def plan_sources(documents, directories, heldout):
    """First exact image wins; preserve source identities independently of global IDs."""
    records, duplicates, seen, identities, used_ids = [], [], {}, {}, set()
    excluded = {s['sha256'] for s in heldout}
    for source, (document, directory) in enumerate(zip(documents, directories)):
        for index, original in enumerate(document['samples']):
            sample = dict(original)
            sha = sample['sha256']
            reference = {'run': str(directory.resolve()), 'input_index': index,
                         'input_sourceFrame': sample['sourceFrame'], 'original_sample': original}
            if sha in excluded or (sample.get('sourceClipHash') == '020c1001' and
                                   sample.get('sourceVideoFrame') in range(11, 16)):
                raise ValueError('Heldout image cannot enter source fitting')
            if sha in seen:
                duplicates.append(dict(reference, retained_combined_index=seen[sha], reason='Exact image SHA256 duplicate'))
                continue
            if source or sample.get('sourceClipHash'):
                clip, frame = sample.get('sourceClipHash'), sample.get('sourceVideoFrame')
                if not clip or type(frame) is not int or frame < 0:
                    raise ValueError('Extra source requires sourceClipHash and integer sourceVideoFrame')
                identity = (clip, frame)
                if identity in identities and identities[identity] != sha:
                    raise ValueError('Same clip/frame identity has conflicting image hashes')
                identities[identity] = sha
                sample['inputSourceFrame'] = sample.get('inputSourceFrame', sample.get('input_sourceFrame', sample['sourceFrame']))
                if sample['sourceFrame'] in used_ids:
                    sample['sourceFrame'] = 100000 + int(hashlib.sha256(f'{clip}:{frame}'.encode()).hexdigest()[:8], 16)
                    while sample['sourceFrame'] in used_ids:
                        sample['sourceFrame'] += 1
            if sample['sourceFrame'] in used_ids:
                raise ValueError('Non-extra global source frame collision')
            seen[sha] = len(records)
            used_ids.add(sample['sourceFrame'])
            records.append(dict(reference, source_number=source, sample=sample))
    return records, duplicates


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--run', type=Path, default=DEFAULT)
    parser.add_argument('--base', type=Path, default=PRIOR)
    parser.add_argument('--extra-runs', type=Path, nargs='*', default=[])
    args = parser.parse_args()
    cv2.setNumThreads(2)
    started = time.monotonic()
    inputs = [args.run/'run.json', args.run/'predictions.npz', args.base/'run.json',
              args.base/'predictions.npz', args.base/'heldout-evaluation.json']
    directories = [args.run, *args.extra_runs]
    inputs.extend(p for directory in args.extra_runs for p in (directory/'run.json', directory/'predictions.npz'))
    hashes = {str(p.resolve()): digest(p) for p in inputs}
    metadata, baseline = read_json(inputs[0]), read_json(inputs[2])
    documents = [metadata, *[read_json(d/'run.json') for d in args.extra_runs]]
    for directory, document in [*zip(directories, documents), (args.base, baseline)]:
        if document['status'] != 'completed' or document['mode'] != 'train':
            raise ValueError('Expected completed training run')
        if digest(directory/'predictions.npz') != document['artifacts']['predictions.npz']['sha256']:
            raise ValueError('Predictions hash mismatch')
    records, duplicates = plan_sources(documents, directories, baseline['heldout'])
    keys = ('depth_z', 'camera_poses', 'intrinsics', 'rgb', 'source_frames')
    chunks = {key: [] for key in keys}
    for source, (directory, document) in enumerate(zip(directories, documents)):
        if document['resolution']['processed_wh'] != baseline['resolution']['processed_wh'] or document['resolution']['native_wh'] != baseline['resolution']['native_wh']:
            raise ValueError('Source resolution mismatch; no implicit resize allowed')
        indices = [r['input_index'] for r in records if r['source_number'] == source]
        with np.load(directory/'predictions.npz', allow_pickle=False) as archive:
            np.testing.assert_array_equal(archive['source_frames'], [s['sourceFrame'] for s in document['samples']])
            for key in keys:
                chunks[key].append(archive[key][indices])
    arrays = {key: np.concatenate(chunks[key]) for key in keys}
    del chunks
    arrays['source_frames'] = np.array([r['sample']['sourceFrame'] for r in records], dtype=np.int64)
    with np.load(inputs[3], allow_pickle=False) as archive:
        base = {key: archive[key] for key in arrays}
    if len(base['depth_z']) != 20 or len(arrays['depth_z']) != len(records):
        raise ValueError('Invalid input view counts')
    resize = resize_matrix(baseline['resolution']['native_wh'], baseline['resolution']['processed_wh'])
    scale_xy = np.diag(resize)[:2]
    if arrays['rgb'].shape[1:3] != base['rgb'].shape[1:3] or arrays['rgb'].shape[1:3] != (252, 336):
        raise ValueError('Expected native processed 336x252, no further resizing')
    sift = cv2.SIFT_create(nfeatures=2500, contrastThreshold=.02)
    features = [sift.detectAndCompute(cv2.cvtColor(im, cv2.COLOR_RGB2GRAY), None) for im in base['rgb']]
    feature_seconds = time.monotonic()-started
    primary_lookup = {s['file']: i for i, s in enumerate(baseline['samples'])}
    selected, samples, reports = [], [], []
    for index, source_record in enumerate(records):
        sample = source_record['sample']
        if sample['sourceFrame'] <= 26 and not sample.get('sourceClipHash'):
            primary = primary_lookup[sample['file']]
            if sample != baseline['samples'][primary]:
                raise ValueError('Primary sample provenance mismatch')
            for key in arrays:
                np.testing.assert_array_equal(arrays[key][index], base[key][primary])
            selected.append(index)
            samples.append(sample)
            continue
        if not sample.get('sourceClipHash'):
            raise ValueError('New view lacks source clip identity')
        query = sift.detectAndCompute(cv2.cvtColor(arrays['rgb'][index], cv2.COLOR_RGB2GRAY), None)
        rows = matches_to_base(features, query, base['depth_z'][..., 0], base['intrinsics'], base['camera_poses'])
        row = {'sample': sample, 'input_index': index, 'accepted': False,
               'source_reference': source_record, 'reference_policy': 'Authoritative primary20 only; no accepted-new fallback',
               'initial_pose_in_base_gauge': source_record['source_number'] == 0,
               'intrinsics_policy': 'Unchanged source predicted processed intrinsics; no known FOV assumed',
               'correspondences': rows}
        reports.append(row)
        if not rows:
            row['rejection'] = 'No ratio-filtered deduplicated image correspondences'
            continue
        points = np.array([r['point3d'] for r in rows], np.float64)
        pixels = np.array([r['xy_processed'] for r in rows], np.float64)
        test = np.array([r['split'] == 'test' for r in rows])
        k = arrays['intrinsics'][index].astype(float)
        if row['initial_pose_in_base_gauge']:
            initial_uv, initial_z = project(points, k, arrays['camera_poses'][index])
            initial_error = np.linalg.norm((initial_uv-pixels)/scale_xy, axis=1)
            row.update(initial_errors_native=initial_error.tolist(), initial_test=summarize(initial_error[test]),
                       initial_test_positive_fraction=float(np.mean(initial_z[test] > 0)) if test.any() else None)
        else:
            row['initial_pose_caveat'] = 'Raw batch gauge ignored; no meaningful base-world initial reprojection comparison'
        result = fit_pose(points, pixels, k, test, scale_xy)
        if result is None:
            row['rejection'] = 'Insufficient fit/test matches or fit RANSAC inliers'
            continue
        row.update(refined_errors_native=result['errors_native'].tolist(),
                   refined_point_depths=result['depths'].tolist(),
                   fit_inlier_indices=np.flatnonzero(result['fit_inliers']).tolist(),
                   ransac_fit_inlier_ids=result['ransac_fit_inlier_ids'],
                   refined_fit=summarize(result['errors_native'][~test]),
                   refined_test=summarize(result['errors_native'][test]),
                   test_under3_native=float(np.mean(result['errors_native'][test] < 3)),
                   test_positive_fraction=float(np.mean(result['depths'][test] > 0)),
                   refined_camera_pose=result['pose'].tolist())
        if not result['accepted']:
            row['rejection'] = 'Declared outer-test registration gate failed; no fallback merge'
            continue
        try:
            depth, calibration = calibrate_inliers(arrays['depth_z'][index, ..., 0], rows, result)
        except ValueError as error:
            row['rejection'] = str(error)
            continue
        arrays['depth_z'][index, ..., 0] = depth
        arrays['camera_poses'][index] = result['pose']
        row.update(accepted=True, depth_calibration=calibration)
        selected.append(index)
        samples.append(sample)
        print(f'ACCEPT {sample["file"]}: refined test {row["refined_test"]["median"]:.3f} native px', flush=True)
    if len([s for s in samples if not s.get('sourceClipHash')]) != 20:
        raise ValueError('Must preserve every authoritative primary view')
    output = BASE/('camera-refined-'+time.strftime('%Y%m%dT%H%M%SZ', time.gmtime())+'-'+uuid.uuid4().hex[:8])
    output.mkdir(mode=0o700)
    arrays = {key: value[selected] for key, value in arrays.items()}
    depth = arrays['depth_z'][..., 0]
    if not (np.isfinite(depth).all() and (depth > 0).all()):
        raise ValueError('Cannot cull or fill invalid depths')
    world, local = [], []
    for d, k, p in zip(depth, arrays['intrinsics'], arrays['camera_poses']):
        world.append(unproject(d, k, p).astype(np.float32))
        local.append(unproject(d, k, np.eye(4)).astype(np.float32))
    arrays.update(pts3d=np.stack(world), pts3d_cam=np.stack(local))
    np.savez_compressed(output/'predictions.npz', **arrays)
    accepted = [r for r in reports if r['accepted']]
    pooled = {}
    for label in ('all_attempted', 'accepted', 'original_input_accepted', 'extra_runs_accepted'):
        subset = reports if label == 'all_attempted' else accepted
        if label == 'original_input_accepted':
            subset = [r for r in accepted if r['initial_pose_in_base_gauge']]
        if label == 'extra_runs_accepted':
            subset = [r for r in accepted if not r['initial_pose_in_base_gauge']]
        initial, refined = [], []
        for r in subset:
            if 'refined_errors_native' not in r:
                continue
            test = [i for i, c in enumerate(r['correspondences']) if c['split'] == 'test']
            if 'initial_errors_native' in r:
                initial.extend(r['initial_errors_native'][i] for i in test)
            refined.extend(r['refined_errors_native'][i] for i in test)
        pooled[label] = {'initial_test_native': summarize(initial), 'refined_test_native': summarize(refined)}
    peak_rss = peak_memory_mib()
    if peak_rss >= 1024:
        raise RuntimeError(f'Process peak RSS exceeded 1 GiB: {peak_rss}')
    report = {'frames': reports, 'pooled': pooled, 'attempted_new_views': len(reports), 'accepted_new_views': len(accepted),
        'exact_sha_duplicates': duplicates, 'unique_input_views': len(records),
        'raw_pose_gauge_policy': 'Extra raw source poses/worldpoints never used in localization, calibration or acceptance; only source K/RGB/depth',
        'accepted_clips': sorted({r['sample']['sourceClipHash'] for r in accepted}),
        'fit_policy': 'SIFT ratio .75 all20 baseviews; one query feature/4px targetgroup/baseview4px group; targetgroup SHA256 modulo3 outer test; FIT-only PnP RANSAC+LM',
        'gate': '>=12 fit inliers, >=12 test, >=95% positive test, >=50% test <3 native pixels (3.15 processed)',
        'depth_policy': 'Only outer FIT PnP inliers, disjoint inner fit/test for scale vs inverse affine selection, positive over full image; no outer-test tuning',
        'feature_cache_seconds_including_input_loading': feature_seconds,
        'limitations': 'Hybrid learned geometry not GT. Outer-test gate is selection validation, not independent final test. Primary learned-depth inconsistencies remain; low sparse reprojection does not establish dense crossclip coherence. No hidden backside or filling.',
        'rejected_views': 'Excluded from predictions.npz; original full arrays remain immutable in source archive at input_index',
        'peak_rss_mib': peak_rss, 'memory_measurement': '/proc/self/status VmHWM, excludes inherited launcher maxrss',
        'ru_maxrss_including_launcher_mib': resource.getrusage(resource.RUSAGE_SELF).ru_maxrss/1024,
        'elapsed_seconds': time.monotonic()-started}
    write_json(output/'refinement.json', report)
    write_json(output/'unmerged.json', [r for r in reports if not r['accepted']])
    if hashes != {str(p.resolve()): digest(p) for p in inputs}:
        raise ValueError('Input mutation detected')
    run = {'status': 'completed', 'mode': 'train', 'source_kind': 'Hybrid learned-depth+feature-PnP-cameras',
        'samples': samples, 'heldout': baseline['heldout'], 'resolution': dict(baseline['resolution'],
            pixel_center_matrix=resize.tolist(), source_to_processed_matrix=resize.tolist()),
        'manifest_sha256': baseline['manifest_sha256'], 'input_pilot': metadata.get('input_pilot'),
        'source_run': str(args.run.resolve()), 'extra_runs': [str(d.resolve()) for d in args.extra_runs],
        'authoritative_base': str(args.base.resolve()),
        'input_hashes': hashes, 'inputs_unchanged': True, 'original_arrays': {
            'combined_indices': selected, 'per_view_source': 'original_array_references; run/predictions.npz and input_index',
            'raw_archives_duplicated': False},
        'original_array_references': [records[i] for i in selected],
        'primary_policy': 'Original20 poses/intrinsics/depth/RGB unchanged exactly; explicit pinhole pts3d/pts3d_cam recomputed for all views',
        'scale': 'Arbitrary primary learned scale; unknown true focal, not raw neural output or ground truth',
        'threads': 2, 'device': 'cpu', 'script_sha256': digest(__file__), 'runtime': report['elapsed_seconds'],
        'artifacts': {name: {'sha256': digest(output/name), 'bytes': (output/name).stat().st_size}
                      for name in ('predictions.npz', 'refinement.json', 'unmerged.json')}}
    write_json(output/'run.json', run)
    evaluation = copy.deepcopy(read_json(args.base/'heldout-evaluation.json'))
    if evaluation['input_run_sha256'] != digest(args.base/'run.json'):
        raise ValueError('Baseline heldout run hash mismatch')
    evaluation.update(input_run=str(output), input_run_sha256=digest(output/'run.json'),
        source_evaluation=str((args.base/'heldout-evaluation.json').resolve()),
        source_evaluation_sha256=digest(args.base/'heldout-evaluation.json'),
        reuse_not_new_independent_test=True,
        reuse_reason='Primary camera/depth coordinate system unchanged; reuse baseline five localizations without refit')
    write_json(output/'heldout-evaluation.json', evaluation)
    print({'output': str(output), 'accepted_new': len(accepted), 'rejected_new': len(reports)-len(accepted),
           'pooled': pooled, 'peak_rss_mib': report['peak_rss_mib'], 'elapsed_seconds': time.monotonic()-started})


if __name__ == '__main__':
    main()

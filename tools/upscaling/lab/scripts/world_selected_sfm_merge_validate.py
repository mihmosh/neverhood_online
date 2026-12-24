#!/usr/bin/env python3
"""One landmark-disjoint validation of component001, conditional merge only."""
import json
from pathlib import Path
import shutil
import time
import uuid

import numpy as np
import pycolmap

from world_selected_sfm import DATA, SELECTED, finalize
from world_selected_sfm_calibrated import ba_options
from world_selected_sfm_merge import (export_merged, identity_index, incorporate,
                                      read_root, rotation_error, similarity, write_classic)
from world_sparse import dump, sha256, stats

BASE = DATA / 'selected-sfm-merge-20261025T113346Z-d4daaeb5'
REFERENCE = DATA / 'selected-sfm-calibrated-20261025T112341Z-8728de83'


def physical_groups(pairs, source_points, target_points, images):
    """Conservatively group even different SIFT orientations within3 native px."""
    parents = list(range(len(pairs)))
    def root(i):
        while parents[i] != i:
            parents[i] = parents[parents[i]]
            i = parents[i]
        return i
    observations = []
    for a, b in pairs:
        ob = {}
        for track in (target_points[b]['obs'], source_points[a]['obs']):
            for iid, k in track.items():
                ob.setdefault(iid, set()).add(k)
        observations.append(ob)
    for i, ob in enumerate(observations):
        for j in range(i):
            common = set(ob) & set(observations[j])
            if any(np.linalg.norm(images[k]['xy'][a] - images[k]['xy'][b]) <= 3
                   for k in common for a in ob[k] for b in observations[j][k]):
                parents[root(i)] = root(j)
    grouped = {}
    for i in range(len(pairs)):
        grouped.setdefault(root(i), []).append(i)
    return list(grouped.values())


def disjoint_split(groups, n):
    rng = np.random.default_rng(42)
    subsets = {0: []}
    for i in rng.permutation(len(groups)):
        for count, used in list(subsets.items()):
            subsets.setdefault(count + len(groups[i]), used + [int(i)])
    possible = [k for k in subsets if k >= 15 and n - k >= 8]
    if not possible:
        return None
    chosen = min(possible, key=lambda k: (abs(k - 19), k))
    fit_groups = set(subsets[chosen])
    fit = sorted(i for g, members in enumerate(groups) if g in fit_groups for i in members)
    test = sorted(set(range(n)) - set(fit))
    return fit, test


def extent(X):
    return float(np.median(np.linalg.norm(X - np.median(X, axis=0), axis=1)))


def diagnose(target_images, target_points, source_images, source_points, focal):
    index = identity_index(target_points)
    hits = {(pid, index[(iid, k)]) for pid, p in source_points.items()
            for iid, k in p['obs'].items() if (iid, k) in index}
    forward, reverse = {}, {}
    for a, b in hits:
        forward.setdefault(a, set()).add(b)
        reverse.setdefault(b, set()).add(a)
    pairs = sorted((a, b) for a, b in hits if len(forward[a]) == len(reverse[b]) == 1)
    X = np.array([source_points[a]['xyz'] for a, b in pairs])
    Y = np.array([target_points[b]['xyz'] for a, b in pairs])
    images = {**source_images, **target_images}
    groups = physical_groups(pairs, source_points, target_points, images)
    split = disjoint_split(groups, len(pairs))
    report = {'semantics': 'New physical-landmark-disjoint validation, NOT a claim the old30-pair gate passed. No heldout point, pixel or camera enters Sim3 fitting. Source SfM models used all observations previously; validation is conditional on those models, not independent ground-truth geometry.',
              'pair_count': len(pairs), 'pairs': [list(p) for p in pairs], 'physical_groups': groups,
              'split_rule': 'seed42 physical-group subset sum,19fit10test preferred; >=15fit and >=8test; native<=3px neighboring observations are grouped to prevent duplicate-feature leakage',
              'all_source_overlap_spread': extent(X), 'all_target_overlap_spread': extent(Y),
              'thresholds': {'heldout_max_native_reprojection_px': 2., 'heldout_median_relative_3d': .03,
                             'heldout_p90_relative_3d': .1, 'max_common_camera_rotation_deg': 2.,
                             'median_center_error_relative_overlap': .03, 'p90_center_error_relative_overlap': .1,
                             'fit_sigma2_over_sigma1': .02, 'fit_extent_over_all_overlap': .5,
                             'fit_extent_over_root_extent': .05,
                             'bootstrap_p90_relative_scale': .1, 'bootstrap_p90_rotation_deg': 2.,
                             'bootstrap_p90_point_shift_relative_overlap': .1}}
    if split is None:
        report.update(passed=False, failure='Cannot form disjoint >=15fit/>=8test physical landmark groups', model_rerun=False)
        return report, None
    fit_ids, test_ids = split
    report.update(fit_indices=fit_ids, heldout_indices=test_ids)
    fit = similarity(X[fit_ids], Y[fit_ids])
    if fit is None:
        report.update(passed=False, failure='Fit-only positive noncollinear Sim3 failed', model_rerun=False)
        return report, None
    scale, R, t = fit
    spread = extent(Y[fit_ids])
    src_singular = np.linalg.svd(X[fit_ids] - X[fit_ids].mean(0), compute_uv=False)
    tgt_singular = np.linalg.svd(Y[fit_ids] - Y[fit_ids].mean(0), compute_uv=False)
    geometry = {'source_fit_singular_values': src_singular.tolist(), 'target_fit_singular_values': tgt_singular.tolist(),
                'source_fit_extent': extent(X[fit_ids]), 'target_fit_extent': spread,
                'source_extent_fraction_overlap': extent(X[fit_ids]) / extent(X),
                'target_extent_fraction_overlap': spread / extent(Y),
                'source_extent_fraction_root': extent(X[fit_ids]) / extent(np.array([p['xyz'] for p in source_points.values()])),
                'target_extent_fraction_root': spread / extent(np.array([p['xyz'] for p in target_points.values()]))}
    errors3d = np.linalg.norm(scale * X @ R.T + t - Y, axis=1)
    transformed = {}
    camera_rows = []
    for iid, im in source_images.items():
        newR = im['R'] @ R.T
        center = scale * R @ im['center'] + t
        transformed[iid] = {**im, 'R': newR, 'center': center, 't': -newR @ center}
        if iid in target_images:
            assert np.array_equal(im['xy'], target_images[iid]['xy'])
            camera_rows.append({'image_id': iid, 'image': im['image'],
                                'rotation_error_deg': rotation_error(newR, target_images[iid]['R']),
                                'center_error': float(np.linalg.norm(center - target_images[iid]['center'])),
                                'relative_center_error': float(np.linalg.norm(center - target_images[iid]['center']) / spread)})
    heldout = []
    pixel_errors, positive = [], []
    for i in test_ids:
        a, b = pairs[i]
        row = {'index': i, 'source_point_id': a, 'target_point_id': b, 'source_xyz': X[i].tolist(),
               'target_xyz': Y[i].tolist(), 'aligned_xyz': (scale * R @ X[i] + t).tolist(),
               'error_3d': float(errors3d[i]), 'relative_error_3d': float(errors3d[i] / spread), 'pixels': []}
        for direction, point, observations, cameras in [
                ('source_to_target', scale * R @ X[i] + t, target_points[b]['obs'], target_images),
                ('target_to_source', R.T @ (Y[i] - t) / scale, source_points[a]['obs'], source_images)]:
            for iid, k in observations.items():
                im = cameras[iid]
                q = im['R'] @ point + im['t']
                pred = focal * q[:2] / q[2] + [160, 120]
                error = float(np.linalg.norm(pred - im['xy'][k]))
                row['pixels'].append({'direction': direction, 'image_id': iid, 'image': im['image'],
                                      'keypoint': k, 'xy': im['xy'][k].tolist(), 'predicted_xy': pred.tolist(),
                                      'depth': float(q[2]), 'error_px': error})
                pixel_errors.append(error)
                positive.append(q[2] > 0)
        heldout.append(row)
    # Fit-only grouped bootstrap measures transform uncertainty, never chooses or refits using heldout data.
    fit_groups = [g for g in groups if set(g) <= set(fit_ids)]
    rng = np.random.default_rng(47)
    uncertainties = []
    for _ in range(200):
        indices = [i for g in rng.integers(len(fit_groups), size=len(fit_groups)) for i in fit_groups[g]]
        boot = similarity(X[indices], Y[indices])
        if boot is None:
            continue
        bs, bR, bt = boot
        shifted = bs * X[fit_ids] @ bR.T + bt
        uncertainties.append([abs(bs / scale - 1), rotation_error(bR, R),
                              float(np.median(np.linalg.norm(shifted - (scale * X[fit_ids] @ R.T + t), axis=1)) / spread)])
    uncertainty = {'successful_group_bootstraps': len(uncertainties),
                   'p90_relative_scale': float(np.percentile(np.array(uncertainties)[:, 0], 90)) if uncertainties else 1e30,
                   'p90_rotation_deg': float(np.percentile(np.array(uncertainties)[:, 1], 90)) if uncertainties else 1e30,
                   'p90_relative_point_shift': float(np.percentile(np.array(uncertainties)[:, 2], 90)) if uncertainties else 1e30,
                   'samples_relative_scale_rotation_deg_relative_shift': uncertainties}
    relative = errors3d[test_ids] / spread
    checks = {'positive_proper_similarity': scale > 0 and abs(np.linalg.det(R) - 1) < 1e-8,
              'noncollinear_support': src_singular[1] / src_singular[0] >= .02 and tgt_singular[1] / tgt_singular[0] >= .02,
              'well_spread_fit': min(geometry['source_extent_fraction_overlap'], geometry['target_extent_fraction_overlap']) >= .5
                                 and min(geometry['source_extent_fraction_root'], geometry['target_extent_fraction_root']) >= .05,
              'heldout_positive_depth': all(positive),
              'heldout_all_native_pixels_under2': bool(pixel_errors) and max(pixel_errors) <= 2,
              'heldout_relative_3d_median_under3percent': np.median(relative) <= .03,
              'heldout_relative_3d_p90_under10percent': np.percentile(relative, 90) <= .1,
              'common_camera_rotation_under2deg': bool(camera_rows) and max(r['rotation_error_deg'] for r in camera_rows) <= 2,
              'common_camera_center_spread_guard': bool(camera_rows) and np.median([r['relative_center_error'] for r in camera_rows]) <= .03
                                                  and np.percentile([r['relative_center_error'] for r in camera_rows], 90) <= .1,
              'fit_only_transform_stability': len(uncertainties) >= 180 and uncertainty['p90_relative_scale'] <= .1
                                              and uncertainty['p90_rotation_deg'] <= 2 and uncertainty['p90_relative_point_shift'] <= .1}
    report.update(scale=scale, R=R.tolist(), t=t.tolist(), geometry=geometry,
                  fit_relative_3d=stats(errors3d[fit_ids] / spread), heldout_relative_3d=stats(relative),
                  heldout_native_reprojection_px=stats(pixel_errors), common_cameras=camera_rows,
                  heldout=heldout, transform_uncertainty=uncertainty, checks={k: bool(v) for k, v in checks.items()},
                  passed=all(checks.values()), failure=[k for k, v in checks.items() if not v], model_rerun=False)
    return report, (scale, R, t, transformed)


def main():
    start = time.monotonic()
    original = json.loads((BASE / 'report.json').read_text())
    rows = {r['id']: r for r in original['components']}
    target_images, accepted_target = read_root(BASE, rows['component-000'])
    source_images, source_points = read_root(BASE, rows['component-001'])
    # Preserve the original29-pair question; post-BA raw model retains their point IDs even if export filtering changed.
    reference_report = json.loads((REFERENCE / 'report.json').read_text())
    refrow = next(r for r in reference_report['components'] if r['id'] == 'component-000')
    _, target_points = read_root(REFERENCE, refrow)
    current = pycolmap.Reconstruction(BASE / rows['component-000']['path'] / 'model')
    for pid in target_points:
        target_points[pid]['xyz'] = current.points3D[pid].xyz.copy()
    out = DATA / ('selected-sfm-validate29-' + time.strftime('%Y%m%dT%H%M%SZ', time.gmtime()) + '-' + uuid.uuid4().hex[:8])
    out.mkdir(mode=0o700)
    expected = {str(p): sha256(p) for directory in (BASE, REFERENCE) for p in directory.rglob('*') if p.is_file()}
    dump(out / 'source-artifact-sha256.json', expected)
    print('OUTPUT', out, flush=True)
    focal = original['settings']['common_focal_px']
    diagnostic, alignment = diagnose(target_images, target_points, source_images, source_points, focal)
    dump(out / 'diagnostic.json', diagnostic)
    if not diagnostic['passed']:
        report = {'status': 'validation_failed_no_model_rerun', 'source': str(BASE), 'output': str(out),
                  'selectedVideos': SELECTED, 'diagnostic': diagnostic, 'elapsed_seconds': time.monotonic() - start,
                  'source_artifact_unchanged': all(sha256(Path(p)) == h for p, h in expected.items()),
                  'reason': 'Independent heldout guards failed; stopped without merging or BA. Existing126-camera output remains unchanged.'}
        dump(out / 'report.json', report)
        print('STOP_NO_MODEL_RERUN', diagnostic['failure'], flush=True)
        return
    for name in ('source-snapshot.json', 'union.json', 'native-feature-graph.json'):
        shutil.copy2(BASE / name, out / name)
    shutil.copytree(BASE / 'images', out / 'images')
    for suffix in ('', '-wal', '-shm'):
        src = BASE / ('database.db' + suffix)
        if src.exists():
            shutil.copy2(src, out / src.name)
    snapshot = json.loads((out / 'source-snapshot.json').read_text())
    counts = incorporate(target_images, accepted_target, source_images, source_points, alignment, focal)
    dump(out / 'landmark-lineage.json', {str(pid): {'origins': p['origins'], 'observations': [[i, k] for i, k in p['obs'].items()]}
                                        for pid, p in accepted_target.items()})
    folder = out / 'component-000'
    folder.mkdir()
    rec = write_classic(folder / 'classic-input', target_images, accepted_target, focal)
    raw = folder / 'raw-mapper-model'
    raw.mkdir()
    rec.write(raw)
    config = pycolmap.BundleAdjustmentConfig()
    for iid in rec.reg_image_ids():
        config.add_image(iid)
    config.set_constant_cam_intrinsics(1)
    config.fix_gauge(pycolmap.BundleAdjustmentGauge.TWO_CAMS_FROM_WORLD)
    solver = pycolmap.create_default_bundle_adjuster(ba_options(max(1., 55. - (time.monotonic() - start))), config, rec)
    summary = solver.solve()
    export_merged(rec, folder, {r['file']: r for r in snapshot['uniqueImages']}, focal)
    for name, row in rows.items():
        if name not in ('component-000', 'component-001'):
            shutil.copytree(BASE / row['path'], out / row['path'])
    diagnostic['model_rerun'] = True
    dump(out / 'diagnostic.json', diagnostic)
    report = {'status': 'joint_ba_complete', 'source': str(BASE), 'components': [], 'selectedVideos': SELECTED,
              'settings': {'common_focal_px': focal, 'refine_focal': False, 'cpu_threads': 2},
              'validation': diagnostic, 'incorporation': counts, 'bundle_adjustment_summary': str(summary),
              'elapsed_seconds': time.monotonic() - start,
              'source_artifact_unchanged': all(sha256(Path(p)) == h for p, h in expected.items())}
    assert report['source_artifact_unchanged']
    finalize(out, snapshot, report)
    print('MERGED_AFTER_INDEPENDENT_VALIDATION', out, flush=True)


if __name__ == '__main__':
    main()

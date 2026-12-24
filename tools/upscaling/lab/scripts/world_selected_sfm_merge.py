#!/usr/bin/env python3
"""Merge fixed-lens roots by exact native feature identity, then one joint BA."""
import argparse
from collections import Counter
import itertools
import json
from pathlib import Path
import shutil
import time
import uuid

import numpy as np
import pycolmap

from world_selected_sfm import DATA, SELECTED, finalize
from world_selected_sfm_calibrated import ba_options
from world_sparse import checked_points, dump, sha256, stats

SOURCE = DATA / 'selected-sfm-calibrated-20261025T112341Z-8728de83'


def similarity(X, Y):
    """Positive, proper Umeyama similarity; reject collinear support."""
    mx, my = X.mean(0), Y.mean(0)
    A, B = X - mx, Y - my
    singular = np.linalg.svd(A, compute_uv=False)
    if singular[0] <= 1e-12 or singular[1] / singular[0] < .02:
        return None
    U, values, Vt = np.linalg.svd(B.T @ A / len(X))
    signs = np.ones(3)
    signs[-1] = np.linalg.det(U @ Vt)
    R = (U * signs) @ Vt
    scale = float(values @ signs / np.mean(np.sum(A * A, axis=1)))
    if not np.isfinite(scale) or scale <= 0:
        return None
    return scale, R, my - scale * R @ mx


def robust_similarity(X, Y, threshold, trials=300):
    if len(X) < 30:
        return None
    rng = np.random.default_rng(42)
    best = None
    for _ in range(trials):
        pick = rng.choice(len(X), 3, replace=False)
        fit = similarity(X[pick], Y[pick])
        if fit is None:
            continue
        s, R, t = fit
        errors = np.linalg.norm(s * X @ R.T + t - Y, axis=1)
        inside = errors <= threshold
        score = (int(inside.sum()), -float(np.median(errors[inside])) if inside.any() else -1e9)
        if best is None or score > best[0]:
            best = (score, inside, fit)
    if best is None:
        return None
    inside, fit = best[1:]
    for _ in range(3):
        if inside.sum() < 30:
            return None
        fit = similarity(X[inside], Y[inside])
        if fit is None:
            return None
        s, R, t = fit
        inside = np.linalg.norm(s * X @ R.T + t - Y, axis=1) <= threshold
    if inside.sum() < 30 or inside.mean() < .6:
        return None
    return fit, inside


def union_observations(groups):
    result = {}
    for observations in groups:
        for image, feature in observations.items():
            if image in result and result[image] != feature:
                return None
            result[image] = feature
    return result


def read_root(source, row):
    folder = source / row['path']
    model = pycolmap.Reconstruction(folder / 'model')
    images = {}
    for iid in model.reg_image_ids():
        im = model.images[iid]
        pose = im.cam_from_world()
        images[int(iid)] = {'image': im.name, 'R': pose.rotation.matrix(),
                            't': pose.translation.copy(), 'center': im.projection_center(),
                            'xy': np.array([p.xy for p in im.points2D])}
    names = {v['image']: k for k, v in images.items()}
    points = {}
    for p in json.loads((folder / 'points.json').read_text()):
        points[int(p['id'])] = {'xyz': np.array(p['xyz']), 'rgb': p['rgb'],
                                'obs': {names[o['image']]: o['keypoint'] for o in p['observations']},
                                'origins': [[row['id'], p['id']]]}
    return images, points


def identity_index(points):
    index = {}
    for pid, p in points.items():
        for image, feature in p['obs'].items():
            assert (image, feature) not in index
            index[(image, feature)] = pid
    return index


def rotation_error(A, B):
    return float(np.degrees(np.arccos(np.clip((np.trace(A @ B.T) - 1) / 2, -1, 1))))


def point_errors(X, observations, images, focal):
    errors = []
    for iid, feature in observations.items():
        im = images[iid]
        q = im['R'] @ X + im['t']
        if q[2] <= 0:
            return [1e30]
        uv = focal * q[:2] / q[2] + [160, 120]
        errors.append(float(np.linalg.norm(uv - im['xy'][feature])))
    return errors


def assess_alignment(images, points, source_images, source_points, focal):
    index = identity_index(points)
    votes = Counter((pid, index[(iid, k)]) for pid, p in source_points.items()
                    for iid, k in p['obs'].items() if (iid, k) in index)
    forward, reverse = {}, {}
    for a, b in votes:
        forward.setdefault(a, set()).add(b)
        reverse.setdefault(b, set()).add(a)
    pairs = [(a, b) for a, b in votes if len(forward[a]) == len(reverse[b]) == 1]
    evidence = {'common_landmark_pairs': len(pairs), 'common_images': sorted(set(images) & set(source_images))}
    if len(pairs) < 30:
        return None, {**evidence, 'reason': 'fewer_than30_unambiguous_exact_feature_landmark_pairs'}
    X = np.array([source_points[a]['xyz'] for a, b in pairs])
    Y = np.array([points[b]['xyz'] for a, b in pairs])
    spread = float(np.median(np.linalg.norm(Y - np.median(Y, axis=0), axis=1)))
    fit = robust_similarity(X, Y, max(1e-9, .02 * spread))
    if fit is None:
        return None, {**evidence, 'reason': 'positive_sim3_robust_inliers_or_noncollinear_spread_failed'}
    (scale, R, t), inside = fit
    transformed = {}
    rotations, centers, residuals = [], [], []
    for iid, im in source_images.items():
        newR = im['R'] @ R.T
        center = scale * R @ im['center'] + t
        transformed[iid] = {**im, 'R': newR, 'center': center, 't': -newR @ center}
        if iid in images:
            assert im['image'] == images[iid]['image']
            assert np.array_equal(im['xy'], images[iid]['xy']), 'Source feature indices/XY mismatch'
            rotations.append(rotation_error(newR, images[iid]['R']))
            centers.append(float(np.linalg.norm(center - images[iid]['center'])))
    for (a, b), good in zip(pairs, inside):
        if good:
            ob = {iid: k for iid, k in source_points[a]['obs'].items() if iid in images}
            residuals.extend(point_errors(scale * R @ source_points[a]['xyz'] + t, ob, images, focal))
    errors3d = np.linalg.norm(scale * X @ R.T + t - Y, axis=1)
    evidence.update(scale=scale, R=R.tolist(), t=t.tolist(), inliers=int(inside.sum()),
                    pair_point_ids=[list(p) for p in pairs], inlier_mask=inside.tolist(),
                    support_spread=spread, alignment_error=stats(errors3d[inside]),
                    common_camera_rotation_deg=stats(rotations), common_camera_center_error=stats(centers),
                    common_native_reprojection_px=stats(residuals))
    valid = (rotations and max(rotations) <= 5 and np.median(rotations) <= 2
             and max(centers) <= .1 * spread and np.median(centers) <= .03 * spread
             and residuals and np.median(residuals) <= 1.5 and np.mean(np.array(residuals) <= 3) >= .8)
    evidence['reason'] = 'accepted' if valid else 'common_camera_or_native_pixel_consistency_failed'
    return ((scale, R, t, transformed) if valid else None), evidence


def incorporate(images, points, other_images, other_points, alignment, focal):
    scale, R, t, transformed = alignment
    combined_images = {**transformed, **images}  # Existing source image is ONE authoritative camera variable.
    index = identity_index(points)
    next_id = max(points, default=0) + 1
    counters = Counter()
    for source_id, p in other_points.items():
        overlapping = {index[(iid, k)] for iid, k in p['obs'].items() if (iid, k) in index}
        old = [points[pid] for pid in sorted(overlapping)]
        observations = union_observations([q['obs'] for q in old] + [p['obs']])
        if observations is None:
            counters['rejected_image_feature_conflict'] += 1
            continue
        transformed_xyz = scale * R @ p['xyz'] + t
        weights = [len(q['obs']) for q in old] + [len(p['obs'])]
        xyz = np.average([q['xyz'] for q in old] + [transformed_xyz], axis=0, weights=weights)
        if max(point_errors(xyz, observations, combined_images, focal), default=1e30) > 3:
            counters['rejected_initial_pixel_or_depth_conflict'] += 1
            continue
        pid = min(overlapping) if overlapping else next_id
        next_id += not overlapping
        origins = [origin for q in old for origin in q['origins']] + p['origins']
        for oid in overlapping:
            for identity in points[oid]['obs'].items():
                index.pop(identity)
            del points[oid]
        points[pid] = {'xyz': xyz, 'rgb': old[0]['rgb'] if old else p['rgb'],
                       'obs': observations, 'origins': origins}
        for identity in observations.items():
            index[identity] = pid
        counters['fused_source_points' if overlapping else 'new_points'] += 1
    support = Counter(iid for p in points.values() for iid in p['obs'])
    added = {iid for iid in other_images if iid not in images and support[iid] >= 15}
    images.update({iid: transformed[iid] for iid in added})
    for pid in list(points):
        points[pid]['obs'] = {iid: k for iid, k in points[pid]['obs'].items() if iid in images}
        if len(points[pid]['obs']) < 2:
            del points[pid]
    counters['added_cameras'] = len(added)
    counters['shared_landmark_variables'] = sum(len(p['origins']) > 1 for p in points.values())
    return dict(counters)


def write_classic(folder, images, points, focal):
    """Keep every native feature index, including untriangulated features."""
    folder.mkdir()
    (folder / 'cameras.txt').write_text(f'1 SIMPLE_PINHOLE 320 240 {focal:.17g} 160 120\n')
    index = identity_index(points)
    with (folder / 'images.txt').open('w') as f:
        for iid, im in sorted(images.items()):
            q = pycolmap.Rotation3d(im['R']).quat
            pose = [q[3], *q[:3], *im['t']]
            f.write(f'{iid} ' + ' '.join(f'{v:.17g}' for v in pose) + f' 1 {im["image"]}\n')
            f.write(' '.join(f'{xy[0]:.17g} {xy[1]:.17g} {index.get((iid, k), -1)}'
                             for k, xy in enumerate(im['xy'])) + '\n')
    with (folder / 'points3D.txt').open('w') as f:
        for pid, p in sorted(points.items()):
            f.write(f'{pid} ' + ' '.join(f'{v:.17g}' for v in p['xyz']) + ' '
                    + ' '.join(str(v) for v in p['rgb']) + ' 0 '
                    + ' '.join(f'{iid} {k}' for iid, k in sorted(p['obs'].items())) + '\n')
    rec = pycolmap.Reconstruction(folder)
    assert len(rec.reg_image_ids()) == len(images) and len(rec.points3D) == len(points)
    return rec


def export_merged(rec, folder, provenance, focal):
    model = folder / 'model'
    model.mkdir()
    rec.write(model)
    rec.write_text(model)
    points, metrics = checked_points(rec)
    cameras = []
    for iid in rec.reg_image_ids():
        im = rec.images[iid]
        pose = im.cam_from_world()
        cameras.append({'image': im.name, 'image_id': int(iid), 'camera_id': int(im.camera_id),
                        'R': pose.rotation.matrix().tolist(), 't': pose.translation.tolist(),
                        'center': im.projection_center().tolist(), 'K': rec.cameras[im.camera_id].calibration_matrix().tolist(),
                        'sourcealiases': provenance[im.name]['aliases'], 'aliases': provenance[im.name]['aliases']})
    for p in points:
        p['sourceVideos'] = sorted({a['videoId'] for o in p['observations'] for a in provenance[o['image']]['aliases']})
    metrics.update(cameras=len(cameras), videos=sorted({a['videoId'] for c in cameras for a in c['aliases']}),
                   common_focal_px=focal, cross_video_tracks=sum(len(p['sourceVideos']) > 1 for p in points),
                   filters={'max_each_observation_reprojection_native_px': 3., 'min_max_track_parallax_deg': 1.,
                            'all_depths_positive': True, 'unique_image_per_track': True},
                   robust_loss='one SOFT_L1 scale1 joint pixel BA, all camera/point variables, fixed shared lens')
    dump(folder / 'points.json', points)
    dump(folder / 'cameras.json', {'convention': 'X_camera = R @ X_world + t; +z forward, +y down',
                                  'scale': 'arbitrary global merged gauge', 'cameras': cameras})
    dump(folder / 'metrics.json', metrics)
    return metrics


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--source', type=Path, default=SOURCE)
    args = parser.parse_args()
    source = args.source.resolve()
    original = json.loads((source / 'report.json').read_text())
    rows = sorted(original['components'], key=lambda c: c['accepted_points'], reverse=True)
    focal = original['settings']['common_focal_px']
    out = DATA / ('selected-sfm-merge-' + time.strftime('%Y%m%dT%H%M%SZ', time.gmtime()) + '-' + uuid.uuid4().hex[:8])
    out.mkdir(mode=0o700)
    source_hashes = {str(p): sha256(p) for p in source.rglob('*') if p.is_file()}
    dump(out / 'source-artifact-sha256.json', source_hashes)
    for name in ('source-snapshot.json', 'union.json', 'native-feature-graph.json'):
        shutil.copy2(source / name, out / name)
    shutil.copytree(source / 'images', out / 'images')
    # Byte copies only for downstream audits; the merger never opens any database.
    for suffix in ('', '-wal', '-shm'):
        src = source / ('database.db' + suffix)
        if src.exists():
            shutil.copy2(src, out / src.name)
    snapshot = json.loads((out / 'source-snapshot.json').read_text())
    report = {'schemaVersion': 1, 'status': 'aligning-exact-landmarks', 'source': str(source), 'output': str(out),
              'selectedVideos': SELECTED, 'components': [], 'scopeFingerprint': snapshot['scopeFingerprint'],
              'settings': {'cpu_threads': 2, 'common_focal_px': focal, 'refine_focal': False,
                           'alignment': 'positive robust Sim3 only exact shared(image_id,keypoint_id), >=30 unambiguous pairs, >=60percent 2percent-spread inliers; noncollinear support',
                           'camera_guards': 'common rotation median<=2deg/max<=5deg; center median<=3percent/max<=10percent matched-landmark spread',
                           'pixel_guards': 'common reprojection median<=1.5px and >=80percent<=3px; inserted union tracks each<=3px and positive; >=15point support for new camera',
                           'ba': 'one fixed-lens joint SOFT_L1 scale1 Ceres BA, explicit TWO_CAMS_FROM_WORLD gauge, CPU2 max80sec'},
              'limitations': 'Conditional fixed lens is not identifiable in previous profile. Exact feature sharing and training residuals do not establish ground-truth shape. Rejected roots remain independent; no fake placement.'}
    dump(out / 'report.json', report)
    print('OUTPUT', out, flush=True)
    start = time.monotonic()
    images, points = read_root(source, rows[0])
    before = {'cameras': len(images), 'points': len(points), 'videos': rows[0]['videos']}
    merged_roots, unjoined, alignments = [rows[0]['id']], [], []
    for row in rows[1:]:
        other_images, other_points = read_root(source, row)
        fit, evidence = assess_alignment(images, points, other_images, other_points, focal)
        evidence['root'] = row['id']
        if fit is None:
            unjoined.append(row)
        else:
            evidence['incorporation'] = incorporate(images, points, other_images, other_points, fit, focal)
            merged_roots.append(row['id'])
        alignments.append(evidence)
    report.update(alignments=alignments, merged_roots=merged_roots, unjoined_roots=[r['id'] for r in unjoined], before=before)
    dump(out / 'alignment.json', alignments)
    dump(out / 'landmark-lineage.json', {str(pid): {'origins': p['origins'], 'observations': [[iid, k] for iid, k in sorted(p['obs'].items())]}
                                        for pid, p in points.items()})
    folder = out / 'component-000'
    folder.mkdir()
    rec = write_classic(folder / 'classic-input', images, points, focal)
    raw = folder / 'raw-mapper-model'
    raw.mkdir()
    rec.write(raw)
    _, report['before_joint_ba'] = checked_points(rec)
    report['status'] = 'joint-pixel-bundle-adjustment'
    dump(out / 'report.json', report)
    config = pycolmap.BundleAdjustmentConfig()
    for iid in rec.reg_image_ids():
        config.add_image(iid)
    config.set_constant_cam_intrinsics(1)
    config.fix_gauge(pycolmap.BundleAdjustmentGauge.TWO_CAMS_FROM_WORLD)
    adjuster = pycolmap.create_default_bundle_adjuster(ba_options(80.), config, rec)
    summary = adjuster.solve()
    report['bundle_adjustment_summary'] = str(summary)
    report['after_joint_ba'] = export_merged(rec, folder, {r['file']: r for r in snapshot['uniqueImages']}, focal)
    for row in unjoined:
        shutil.copytree(source / row['path'], out / row['id'])
    report['elapsed_seconds'] = time.monotonic() - start
    report['source_artifact_unchanged'] = all(sha256(Path(p)) == h for p, h in source_hashes.items())
    assert report['source_artifact_unchanged']
    finalize(out, snapshot, report)
    summary = json.loads((out / 'summary.json').read_text())
    summary.update(merged_roots=merged_roots, unjoined_roots=report['unjoined_roots'],
                   before=before, warning=report['limitations'])
    dump(out / 'summary.json', summary)
    print('COMPLETE', out, 'MERGED', merged_roots, 'UNJOINED', report['unjoined_roots'], flush=True)


if __name__ == '__main__':
    main()

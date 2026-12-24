#!/usr/bin/env python3
"""One fixed, data-inferred physical lens for selected34 native CPU SfM."""
import argparse
import itertools
import json
from pathlib import Path
import shutil
import threading
import time
import uuid

import cv2
import numpy as np
import pycolmap

from world_selected_sfm import DATA, SELECTED, finalize, graph_and_seed
from world_sparse import checked_points, dump, sha256, stats

FIRST = DATA / 'selected-sfm-20261025T111246Z-66c33eee'


def select_root(report):
    """Predeclared support/parallax/lens-range gate, no chosen focal target."""
    eligible = [r for r in report['components'] if r['accepted_points'] >= 300
                and r['cameras'] >= 5 and r['max_track_parallax_deg']['median'] >= 5
                and np.isfinite(r['common_focal_px']) and 64 <= r['common_focal_px'] <= 640]
    return max(eligible, key=lambda r: (r['accepted_points'], r['max_track_parallax_deg']['median']), default=None)


def translation_pair(points, cameras):
    candidates = []
    for a, b in itertools.combinations(cameras, 2):
        shared = [p for p in points if {a['image'], b['image']} <= {o['image'] for o in p['observations']}]
        if len(shared) < 50:
            continue
        ca, cb = np.array(a['center']), np.array(b['center'])
        rays_a = np.array([p['xyz'] for p in shared]) - ca
        rays_b = np.array([p['xyz'] for p in shared]) - cb
        rays_a /= np.linalg.norm(rays_a, axis=1)[:, None]
        rays_b /= np.linalg.norm(rays_b, axis=1)[:, None]
        angles = np.degrees(np.arccos(np.clip(np.sum(rays_a * rays_b, axis=1), -1, 1)))
        if np.median(angles) >= 5:
            candidates.append({'images': [a['image'], b['image']],
                               'image_ids': [a['image_id'], b['image_id']],
                               'shared_filtered_points': len(shared), 'parallax_deg': stats(angles),
                               'baseline': float(np.linalg.norm(cb - ca))})
    return max(candidates, key=lambda r: (r['baseline'], r['shared_filtered_points']), default=None)


def ba_options(seconds=5.):
    ba = pycolmap.BundleAdjustmentOptions()
    ba.refine_focal_length = False
    ba.refine_principal_point = False
    ba.refine_extra_params = False
    ba.ceres.loss_function_type = pycolmap.LossFunctionType.SOFT_L1
    ba.ceres.loss_function_scale = 1.
    ba.ceres.use_gpu = False
    ba.ceres.solver_options.num_threads = 2
    ba.ceres.solver_options.max_num_iterations = 60
    ba.ceres.solver_options.max_solver_time_in_seconds = seconds
    return ba


def root_model(folder, points, focal):
    rec = pycolmap.Reconstruction(folder / 'model')
    keep = {p['id'] for p in points}
    for pid in list(rec.points3D):
        if pid not in keep:
            rec.delete_point3D(pid)
    for camera in rec.cameras.values():
        camera.params = np.array([focal, 160., 120.])
    return rec


def profile_root(folder, points, focal, token, out):
    """Three-point nuisance-reoptimized profile, never a lens-selection sweep."""
    rows = []
    for ratio in (.9, 1., 1.1):
        f = focal * ratio
        rec = root_model(folder, points, f)
        pycolmap.bundle_adjustment(rec, ba_options(4.), cancellation_token=token)
        residuals, positive = [], 0
        observations = []
        for p in points:
            X = rec.points3D[p['id']].xyz
            for ob in p['observations']:
                im = rec.find_image_with_name(ob['image'])
                q = im.cam_from_world() * X
                pred = rec.cameras[im.camera_id].calibration_matrix() @ q
                err = float(np.linalg.norm(pred[:2] / pred[2] - ob['xy']))
                positive += q[2] > 0
                residuals.append(err)
                observations.append({'point_id': p['id'], 'image': ob['image'], 'xy': ob['xy'],
                                     'xyz': X.tolist(), 'error_px': err})
        robust_cost = float(np.sum(2 * (np.sqrt(1 + np.square(residuals)) - 1)))
        rows.append({'ratio': ratio, 'focal_px': f, 'robust_cost': robust_cost,
                     'reprojection_px': stats(residuals), 'positive_depth_observations': int(positive)})
        dest = out / f'calibration-profile-{ratio:.1f}'
        dest.mkdir()
        rec.write(dest)
        dump(dest / 'observations.json', observations)
    base = rows[1]['robust_cost']
    identifiable = all(r['robust_cost'] > 1.05 * base for r in (rows[0], rows[2]))
    return {'method': 'Predeclared f*0.9,f,f*1.1 profile only. All poses/points reoptimized at each fixed lens, identical filtered native observations, SOFT_L1 scale1. Not used to select mapping focal.',
            'focal_px': focal, 'profile': rows, 'locally_identifiable_at_10percent': identifiable,
            'identifiability_rule': 'Both +/-10percent nuisance-reoptimized robust costs >1.05 times center cost',
            'uncertainty': 'Fit-only conditional local diagnostic, not independent ground truth or confidence interval; root selection uses previous fit data. Wider calibration ambiguity remains possible.'}


def export_fixed(rec, folder, provenance, focal, token):
    folder.mkdir()
    raw = folder / 'raw-mapper-model'
    raw.mkdir()
    rec.write(raw)
    pycolmap.bundle_adjustment(rec, ba_options(5.), cancellation_token=token)
    model = folder / 'model'
    model.mkdir()
    rec.write(model)
    rec.write_text(model)
    points, metrics = checked_points(rec)
    cameras = []
    for image_id in rec.reg_image_ids():
        im = rec.images[image_id]
        pose = im.cam_from_world()
        K = rec.cameras[im.camera_id].calibration_matrix()
        assert K[0, 0] == focal and K[1, 1] == focal
        cameras.append({'image': im.name, 'image_id': int(image_id), 'camera_id': int(im.camera_id),
                        'K': K.tolist(), 'R': pose.rotation.matrix().tolist(), 't': pose.translation.tolist(),
                        'center': im.projection_center().tolist(), 'sourcealiases': provenance[im.name]['aliases'],
                        'aliases': provenance[im.name]['aliases']})
    for p in points:
        p['sourceVideos'] = sorted({a['videoId'] for o in p['observations'] for a in provenance[o['image']]['aliases']})
    metrics.update(cameras=len(cameras), videos=sorted({a['videoId'] for c in cameras for a in c['aliases']}),
                   common_focal_px=focal, cross_video_tracks=sum(len(p['sourceVideos']) > 1 for p in points),
                   filters={'max_each_observation_reprojection_native_px': 3., 'min_max_track_parallax_deg': 1.,
                            'all_depths_positive': True, 'unique_image_per_track': True},
                   robust_loss='SOFT_L1 scale1 native pixel; focal fixed globally, poses/points jointly refined')
    dump(folder / 'points.json', points)
    dump(folder / 'cameras.json', {'convention': 'X_camera = R @ X_world + t; +z forward, +y down',
                                 'scale': 'arbitrary independent component gauge', 'cameras': cameras})
    dump(folder / 'metrics.json', metrics)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--source', type=Path, default=FIRST)
    args = parser.parse_args()
    cv2.setNumThreads(2)
    cv2.setRNGSeed(42)
    source = args.source.resolve()
    source_report = json.loads((source / 'report.json').read_text())
    chosen = select_root(source_report)
    if chosen is None:
        raise RuntimeError('No root passes predeclared calibration support/parallax/focal gate; no focal guessed')
    root = source / chosen['path']
    points = json.loads((root / 'points.json').read_text())
    cameras = json.loads((root / 'cameras.json').read_text())['cameras']
    pair = translation_pair(points, cameras)
    if pair is None:
        raise RuntimeError('No >=50shared-point >=5deg actual translation pair; no seed guessed')
    out = DATA / ('selected-sfm-calibrated-' + time.strftime('%Y%m%dT%H%M%SZ', time.gmtime()) + '-' + uuid.uuid4().hex[:8])
    out.mkdir(mode=0o700)
    expected = {str(p): sha256(p) for p in source.rglob('*') if p.is_file()}
    dump(out / 'first-output-sha256.json', expected)
    snapshot = json.loads((source / 'source-snapshot.json').read_text())
    assert snapshot['selectedVideos'] == SELECTED
    assert all(sha256(Path(p)) == h for p, h in snapshot['inputSHA256'].items())
    for name in ('source-snapshot.json', 'union.json'):
        shutil.copy2(source / name, out / name)
    shutil.copytree(source / 'images', out / 'images')
    # Copy main DB AND outstanding WAL state before pycolmap touches anything.
    for suffix in ('', '-wal', '-shm'):
        src = source / ('database.db' + suffix)
        if src.exists():
            shutil.copy2(src, out / src.name)
    focal = chosen['common_focal_px']
    report = {'schemaVersion': 1, 'status': 'calibration-profile', 'output': str(out),
              'source': str(source), 'selectedVideos': SELECTED, 'components': [],
              'source_observations': len(snapshot['observations']), 'unique_images': len(snapshot['uniqueImages']),
              'scopeFingerprint': snapshot['scopeFingerprint'], 'calibration_root': chosen['id'],
              'calibration_selection': {'min_filtered_points': 300, 'min_cameras': 5, 'min_median_parallax_deg': 5,
                                        'focal_px_bounds': [64, 640], 'rank': 'most filtered points then parallax'},
              'translation_seed': pair,
              'settings': {'cpu_threads': 2, 'camera': 'one globally fixed SIMPLE_PINHOLE lens, cx160cy120, no distortion',
                           'common_focal_px': focal, 'refine_focal': False, 'max_total_seconds': 225,
                           'feature_extraction': 'reused native source DB, no extraction',
                           'verification': 'all copied raw matches reverified AFTER camera update and old geometry deletion'},
              'limitations': 'Lens inferred from one actual translating root, not known renderer FOV. Calibration uncertainty conditional on selected source support. Independent unresolved gauges are never fake-merged.'}
    dump(out / 'report.json', report)
    print('OUTPUT', out, 'ROOT', chosen['id'], 'FOCAL', focal, flush=True)
    start = time.monotonic()
    token = pycolmap.CancellationToken()
    timer = threading.Timer(225., token.cancel)
    timer.daemon = True
    timer.start()
    calibration = profile_root(root, points, focal, token, out)
    calibration['root'] = chosen['id']
    dump(out / 'calibration.json', calibration)
    report['calibration'] = calibration
    dbpath = out / 'database.db'
    with pycolmap.Database.open(dbpath) as db:
        image_ids = {im.name: im.image_id for im in db.read_all_images()}
        for c in cameras:
            assert image_ids[c['image']] == c['image_id']
        for camera in db.read_all_cameras():
            camera.params = np.array([focal, 160., 120.])
            camera.has_prior_focal_length = True
            db.update_camera(camera)
        db.clear_two_view_geometries()
    report['status'] = 'reverifying-fixed-calibration'
    dump(out / 'report.json', report)
    matching = pycolmap.FeatureMatchingOptions(num_threads=2, use_gpu=False)
    matching.sift.max_ratio = .75
    verification = pycolmap.TwoViewGeometryOptions(compute_relative_pose=True)
    verification.ransac.random_seed = 42
    verification.ransac.num_threads = 1
    pycolmap.match_exhaustive(dbpath, matching_options=matching, verification_options=verification,
                             device=pycolmap.Device.cpu, cancellation_token=token)
    provenance = {r['file']: r for r in snapshot['uniqueImages']}
    graph_and_seed(dbpath, provenance, out)
    initial = out / 'initial-model'
    initial.mkdir()
    rec = root_model(root, points, focal)
    rec.write(initial)
    opts = pycolmap.IncrementalPipelineOptions()
    opts.num_threads = 2
    opts.random_seed = 42
    opts.multiple_models = True
    opts.max_num_models = 50
    opts.max_model_overlap = 3
    opts.min_model_size = 3
    opts.load_all_images = True
    opts.ba_refine_focal_length = False
    opts.ba_refine_principal_point = False
    opts.ba_refine_extra_params = False
    opts.ba_use_gpu = False
    opts.ba_global_max_num_iterations = 50
    opts.ba_local_max_num_iterations = 25
    opts.mapper.abs_pose_refine_focal_length = False
    opts.mapper.abs_pose_refine_extra_params = False
    opts.mapper.init_min_num_inliers = 40
    opts.mapper.init_min_tri_angle = 2.
    opts.mapper.filter_max_reproj_error = 3.
    opts.mapper.filter_min_tri_angle = 1.
    opts.mapper.abs_pose_max_error = 3.
    opts.triangulation.min_angle = 1.
    opts.max_runtime_seconds = max(1, min(180, int(205 - (time.monotonic() - start))))
    report['status'] = 'mapping-fixed-calibration'
    report['initialization'] = 'Entire filtered calibration root with measured largest-baseline support pair; all272 DB images loaded and eligible, fixed lens throughout'
    dump(out / 'report.json', report)
    models = out / 'mapper-models'
    models.mkdir()
    results = pycolmap.incremental_mapping(dbpath, out / 'images', models, input_path=initial,
                                          options=opts, cancellation_token=token)
    for rid, result in sorted(results.items()):
        export_fixed(result, out / f'component-{rid:03d}', provenance, focal, token)
    report['elapsed_seconds'] = time.monotonic() - start
    report['cancelled'] = token.is_cancelled
    report['first_output_unchanged'] = all(sha256(Path(p)) == h for p, h in expected.items())
    assert report['first_output_unchanged']
    finalize(out, snapshot, report)
    summary = json.loads((out / 'summary.json').read_text())
    summary['warning'] = report['limitations']
    summary['globally_fixed_focal_px'] = focal
    dump(out / 'summary.json', summary)
    timer.cancel()
    print('COMPLETE', out, 'SECONDS', report['elapsed_seconds'], flush=True)


if __name__ == '__main__':
    main()

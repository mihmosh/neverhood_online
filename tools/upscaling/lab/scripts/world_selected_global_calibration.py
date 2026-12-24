#!/usr/bin/env python3
"""One bounded training-only shared-lens BA on the connected selected34 model."""
import argparse
import json
import os
from pathlib import Path
import shutil
import signal
import subprocess
import sys
import time
import uuid

import numpy as np
import pycolmap

from world_selected_sfm import DATA, SELECTED
from world_selected_sfm_merge import export_merged
from world_sparse import checked_points, dump, sha256, stats

SOURCE = DATA / 'selected-sfm-global-20261025T121003Z-a20cf1f9'
FOCAL_GATE = (64., 640.)


def options():
    opt = pycolmap.BundleAdjustmentOptions()
    opt.refine_focal_length = True
    opt.refine_principal_point = False
    opt.refine_extra_params = False
    opt.refine_sensor_from_rig = False
    opt.refine_rig_from_world = True
    opt.refine_points3D = True
    opt.ceres.use_gpu = False
    opt.ceres.loss_function_type = pycolmap.LossFunctionType.SOFT_L1
    opt.ceres.loss_function_scale = 1.
    opt.ceres.solver_options.num_threads = 2
    opt.ceres.solver_options.max_num_iterations = 300
    # Leave two seconds for worker setup/serialization under the hard 60s guard.
    opt.ceres.solver_options.max_solver_time_in_seconds = 58.
    opt.ceres.solver_options.function_tolerance = 1e-8
    opt.ceres.solver_options.parameter_tolerance = 1e-8
    return opt


def configuration(rec):
    assert set(rec.cameras) == {1}
    assert rec.cameras[1].model_name == 'SIMPLE_PINHOLE'
    np.testing.assert_array_equal(rec.cameras[1].params[1:], [160., 120.])
    cfg = pycolmap.BundleAdjustmentConfig()
    for iid in rec.reg_image_ids():
        assert rec.images[iid].camera_id == 1
        cfg.add_image(iid)
    cfg.fix_gauge(pycolmap.BundleAdjustmentGauge.TWO_CAMS_FROM_WORLD)
    return cfg


def training_objective(rec):
    """Evaluate exactly Ceres' 1/2 rho(||native pixel residual||^2), no filtering."""
    by_image = {}
    for point in rec.points3D.values():
        for el in point.track.elements:
            by_image.setdefault(el.image_id, []).append((point.xyz, el.point2D_idx))
    squared, depths = [], []
    for iid, rows in by_image.items():
        image = rec.images[iid]
        pose = image.cam_from_world()
        xyz = np.asarray([r[0] for r in rows]) @ pose.rotation.matrix().T + pose.translation
        uvw = xyz @ rec.cameras[image.camera_id].calibration_matrix().T
        observed = np.asarray([image.points2D[r[1]].xy for r in rows])
        squared.extend(np.sum((uvw[:, :2] / uvw[:, 2:] - observed) ** 2, axis=1))
        depths.extend(xyz[:, 2])
    s = np.asarray(squared)
    return {'observations': len(s), 'soft_l1_scale1_ceres_cost': float(np.sum(np.sqrt(1. + s) - 1.)),
            'sum_squared_pixel_error': float(s.sum()), 'reprojection_px': stats(np.sqrt(s)),
            'positive_depth_fraction': float(np.mean(np.asarray(depths) > 0))}


def projection_failures(before, after):
    rows = []
    for pid, point in after.points3D.items():
        for el in point.track.elements:
            image = after.images[el.image_id]
            q = image.cam_from_world() * point.xyz
            K = after.cameras[image.camera_id].calibration_matrix()
            uvw = K @ q
            error = float(np.linalg.norm(uvw[:2] / uvw[2] - image.points2D[el.point2D_idx].xy))
            if error <= 3. and q[2] > 0:
                continue
            old_image = before.images[el.image_id]
            old_q = old_image.cam_from_world() * before.points3D[pid].xyz
            old_uvw = before.cameras[old_image.camera_id].calibration_matrix() @ old_q
            camera_projection = after.cameras[image.camera_id].img_from_cam(q)
            rows.append({'point_id': int(pid), 'image_id': int(el.image_id), 'image': image.name,
                         'keypoint': int(el.point2D_idx), 'error_px': error, 'depth': float(q[2]),
                         'old_error_px': float(np.linalg.norm(old_uvw[:2] / old_uvw[2] - old_image.points2D[el.point2D_idx].xy)),
                         'old_depth': float(old_q[2]), 'track_length': len(point.track.elements),
                         'camera_xyz': q.tolist(), 'camera_img_from_cam_returns_none': camera_projection is None})
    return {'method': 'Independent direct pinhole projection on every unchanged training track, before any output filtering',
            'observations_failing_export_gate': len(rows), 'observations': sorted(rows, key=lambda r: -r['error_px'])}


def track_connectivity(rec):
    neighbors = {int(iid): set() for iid in rec.reg_image_ids()}
    for point in rec.points3D.values():
        ids = {int(el.image_id) for el in point.track.elements}
        for iid in ids:
            neighbors[iid].update(ids - {iid})
    unseen, components = set(neighbors), []
    while unseen:
        pending, visited = [min(unseen)], set()
        while pending:
            iid = pending.pop()
            if iid not in visited:
                visited.add(iid)
                pending.extend(neighbors[iid] - visited)
        unseen.difference_update(visited)
        components.append(sorted(visited))
    components.sort(key=lambda c: (-len(c), c))
    return {'component_camera_counts': [len(c) for c in components], 'component_image_ids': components,
            'one_connected_component': len(components) == 1,
            'unsupported_images': [{'image_id': iid, 'image': rec.images[iid].name}
                                   for iid, adjacent in neighbors.items() if not adjacent]}


def audit_existing(out):
    """Read-only geometric investigation; no optimizer call or export recovery."""
    report = json.loads((out / 'report.json').read_text())
    before = pycolmap.Reconstruction(out / 'training-input-model')
    after = pycolmap.Reconstruction(out / 'unfiltered-refined-model')
    evidence = projection_failures(before, after)
    report['training_input']['track_connectivity'] = track_connectivity(before)
    report['after_track_connectivity'] = track_connectivity(after)
    dump(out / 'projection-failure-audit.json', evidence)
    report['projection_failure_audit'] = {'path': 'projection-failure-audit.json',
                                         'observations_failing_export_gate': evidence['observations_failing_export_gate'],
                                         'worst_observation': evidence['observations'][0] if evidence['observations'] else None,
                                         'note': 'Ceres reported cost is not a substitute for direct pinhole objective/positive-depth checks. Invalid Camera.img_from_cam projections return None.'}
    dump(out / 'report.json', report)
    print(json.dumps(report['projection_failure_audit'], indent=2))


def worker(out):
    rec = pycolmap.Reconstruction(out / 'training-input-model')
    opt, cfg = options(), configuration(rec)
    dump(out / 'solver-configuration.json', {'options': str(opt), 'configuration': str(cfg),
                                           'gauge': str(cfg.fixed_gauge)})
    summary = pycolmap.create_default_bundle_adjuster(opt, cfg, rec).solve()
    ceres = summary.ceres_summary
    evidence = {name: getattr(ceres, name) for name in (
        'initial_cost', 'final_cost', 'num_successful_steps', 'num_unsuccessful_steps',
        'num_residuals', 'num_residual_blocks', 'num_parameters', 'num_effective_parameters',
        'num_threads_given', 'num_threads_used', 'total_time_in_seconds', 'message')}
    evidence.update(termination_type=str(ceres.termination_type),
                    is_solution_usable=summary.is_solution_usable(),
                    brief_report=summary.brief_report(), full_report=ceres.FullReport())
    dump(out / 'ceres-summary.json', evidence)
    folder = out / 'unfiltered-refined-model'
    folder.mkdir()
    rec.write(folder)


def execute():
    out = DATA / ('selected-sfm-global-calibrated-' + time.strftime('%Y%m%dT%H%M%SZ', time.gmtime())
                  + '-' + uuid.uuid4().hex[:8])
    out.mkdir(mode=0o700)
    start = time.monotonic()
    expected = {str(p): sha256(p) for p in SOURCE.rglob('*') if p.is_file()}
    dump(out / 'source-artifact-sha256.json', expected)
    for name in ('source-snapshot.json', 'union.json'):
        shutil.copy2(SOURCE / name, out / name)
    # Never open an archived database through pycolmap (even read opens can write).
    shutil.copytree(SOURCE / 'component-000' / 'model', out / 'source-model-copy')
    snapshot = json.loads((out / 'source-snapshot.json').read_text())
    assert all(sha256(Path(p)) == h for p, h in snapshot['inputSHA256'].items())
    rec = pycolmap.Reconstruction(out / 'source-model-copy')
    published = json.loads((SOURCE / 'component-000' / 'points.json').read_text())
    accepted = {p['id'] for p in published}
    for pid in list(rec.points3D):
        if pid not in accepted:
            rec.delete_point3D(pid)
    assert len(rec.reg_image_ids()) == 217 and len(rec.points3D) == 11343
    configuration(rec)
    initial_focal = float(rec.cameras[1].params[0])
    inp = out / 'training-input-model'
    inp.mkdir()
    rec.write(inp)
    report = {'schemaVersion': 1, 'status': 'training_shared_focal_ba', 'output': str(out),
              'source': str(SOURCE), 'source_component': 'component-000', 'selectedVideos': SELECTED,
              'scopeFingerprint': snapshot['scopeFingerprint'], 'components': [],
              'settings': {'camera': 'ONE shared camera_id1 SIMPLE_PINHOLE', 'initial_focal_px': initial_focal,
                           'refine_focal': True, 'principal_point_fixed': [160, 120], 'extra_params_fixed': True,
                           'physical_focal_gate_px': list(FOCAL_GATE), 'gate_predeclared_before_solve': True,
                           'gauge': 'TWO_CAMS_FROM_WORLD', 'loss': 'SOFT_L1 scale1', 'cpu_threads': 2,
                           'gpu': False, 'solver_budget_seconds': 58, 'hard_worker_budget_seconds': 60,
                           'max_iterations': 300, 'number_actual_calibration_solves': 1},
              'training_input': {'cameras': 217, 'points': 11343, 'selection': 'Exact published source component-000 point IDs; no rejected raw tracks'},
              'before': training_objective(rec),
              'uncertainty': {'focal_standard_error_px': None, 'reason': 'Joint nuisance-marginalized covariance not computed; no focal sweep or known-lens recovery claim.'},
              'heldout_used': False, 'limitations': 'Training-only self-calibration, not independent lens or shape validation. Scale arbitrary. No held-out pixels/results read. No per-frame lens, depth warp, image generation, features, network, or neural model.'}
    report['training_input']['track_connectivity'] = track_connectivity(rec)
    dump(out / 'report.json', report)
    print('OUTPUT', out, flush=True)
    log = out / 'calibration-worker.log'
    env = {**os.environ, 'OMP_NUM_THREADS': '2', 'OPENBLAS_NUM_THREADS': '2', 'MKL_NUM_THREADS': '2'}
    interrupted = None
    def interrupt(signum, _frame):
        raise KeyboardInterrupt(f'signal {signum}')
    previous = signal.signal(signal.SIGTERM, interrupt)
    with log.open('w') as stream:
        proc = subprocess.Popen([sys.executable, str(Path(__file__).resolve()), '--worker', str(out)],
                                stdout=stream, stderr=subprocess.STDOUT, env=env)
        worker_start = time.monotonic()
        try:
            code = proc.wait(timeout=60.)
            report['worker_status'] = 'completed' if code == 0 else f'failed_exit_{code}'
        except (subprocess.TimeoutExpired, KeyboardInterrupt) as exc:
            interrupted = type(exc).__name__
            proc.kill()
            proc.wait()
            report['worker_status'] = interrupted
        finally:
            report['worker_elapsed_seconds'] = time.monotonic() - worker_start
            signal.signal(signal.SIGTERM, previous)
    report['cancelled'] = interrupted is not None
    if (out / 'ceres-summary.json').exists() and (out / 'unfiltered-refined-model').exists():
        report['ceres'] = json.loads((out / 'ceres-summary.json').read_text())
        refined = pycolmap.Reconstruction(out / 'unfiltered-refined-model')
        configuration(refined)
        focal = float(refined.cameras[1].params[0])
        report['estimated_focal_px'] = focal if np.isfinite(focal) else None
        report['after_unfiltered_same_training_tracks'] = training_objective(refined)
        physical = bool(np.isfinite(focal) and FOCAL_GATE[0] <= focal <= FOCAL_GATE[1])
        before_cost = report['before']['soft_l1_scale1_ceres_cost']
        after_cost = report['after_unfiltered_same_training_tracks']['soft_l1_scale1_ceres_cost']
        improved = np.isfinite(after_cost) and after_cost <= before_cost + 1e-8
        report['acceptance'] = {'physical_focal': physical, 'same_training_objective_nonworsening': bool(improved),
                                'ceres_solution_usable': report['ceres']['is_solution_usable'],
                                'all_cameras_track_connected': track_connectivity(refined)['one_connected_component']}
        if all(report['acceptance'].values()) and not report['cancelled']:
            folder = out / 'component-000'
            folder.mkdir()
            shutil.copytree(inp, folder / 'raw-mapper-model')
            points, filter_metrics = checked_points(refined)
            valid_ids = {p['id'] for p in points if len({o['image'] for o in p['observations']}) == len(p['observations'])}
            report['post_refinement_filter'] = {**filter_metrics, 'accepted_unique_points': len(valid_ids)}
            # Numeric export and JSON contain the SAME filtered geometry for honest downstream assessment.
            for pid in list(refined.points3D):
                if pid not in valid_ids:
                    refined.delete_point3D(pid)
            assert track_connectivity(refined)['one_connected_component'], 'Point filtering disconnected physical camera graph'
            provenance = {r['file']: r for r in snapshot['uniqueImages']}
            metrics = export_merged(refined, folder, provenance, focal)
            metrics['robust_loss'] = 'one SOFT_L1 scale1 joint native training BA; shared focal refined'
            dump(folder / 'metrics.json', metrics)
            assert metrics['cameras'] == 217 and set(metrics['videos']) == set(SELECTED)
            assert metrics['accepted_points'] == len(refined.points3D) > 0
            report['components'] = [{'id': folder.name, 'path': folder.name, **metrics}]
            report['settings']['common_focal_px'] = focal
            report['status'] = 'completed_training_calibration_candidate'
            cameras = json.loads((folder / 'cameras.json').read_text())['cameras']
            report['coverage'] = [{'videoId': v, 'status': 'registered',
                                   'registered_cameras': [{'component': folder.name, 'image': c['image'], 'frame': a['frame']}
                                                          for c in cameras for a in c['aliases'] if a['videoId'] == v]}
                                  for v in SELECTED]
            dump(out / 'coverage.json', report['coverage'])
        else:
            report['status'] = 'rejected_calibration_no_forced_model'
    else:
        report['status'] = 'incomplete_calibration_no_model'
    report['source_artifact_unchanged'] = all(sha256(Path(p)) == h for p, h in expected.items())
    report['source_inputs_unchanged'] = all(sha256(Path(p)) == h for p, h in snapshot['inputSHA256'].items())
    report['elapsed_seconds'] = time.monotonic() - start
    dump(out / 'report.json', report)
    dump(out / 'summary.json', {k: report[k] for k in ('status', 'output', 'components', 'settings', 'elapsed_seconds', 'limitations')})
    dump(out / 'model-ready.json', {'event': 'TRAINING_GLOBAL_CALIBRATION_COMPLETE', 'status': report['status'], 'components': report['components']})
    assert report['source_artifact_unchanged'] and report['source_inputs_unchanged']
    print('READY', out, report['status'], flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--worker', type=Path)
    parser.add_argument('--audit-only', type=Path, help='Investigate saved numeric result without another solve')
    args = parser.parse_args()
    if args.worker:
        worker(args.worker)
    elif args.audit_only:
        audit_existing(args.audit_only)
    else:
        execute()


if __name__ == '__main__':
    main()

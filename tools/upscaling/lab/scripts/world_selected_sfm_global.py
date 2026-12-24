#!/usr/bin/env python3
"""One bounded global fixed-lens selected272 native SfM solve, no neural inputs."""
import argparse
from collections import defaultdict
import json
from pathlib import Path
import shutil
import subprocess
import sys
import time
import uuid

import numpy as np
import pycolmap

from world_selected_sfm import DATA, SELECTED, finalize, graph_and_seed
from world_selected_sfm_calibrated import ba_options
from world_selected_sfm_merge import export_merged, rotation_error
from world_sparse import checked_points, dump, sha256, stats

SOURCE = DATA / 'selected-sfm-calibrated-20261025T112341Z-8728de83'


def rotation_cycles(edges):
    neighbors = defaultdict(set)
    for a, b in edges:
        neighbors[a].add(b)
        neighbors[b].add(a)
    triangles, support = [], defaultdict(list)
    for a in sorted(neighbors):
        for b in sorted(v for v in neighbors[a] if v > a):
            for c in sorted(v for v in neighbors[a] & neighbors[b] if v > b):
                error = rotation_error(edges[(b, c)] @ edges[(a, b)], edges[(a, c)])
                triangles.append({'images': [a, b, c], 'error_deg': error})
                for pair in ((a, b), (a, c), (b, c)):
                    support[pair].append(error)
    decisions = {}
    for pair in edges:
        values = support[pair]
        remove = len(values) >= 3 and np.median(values) > 5. and np.mean(np.array(values) > 5.) >= .6
        decisions[pair] = {'triangles': len(values), 'cycle_error_deg': stats(values),
                           'removed': bool(remove), 'reason': 'inconsistent_native_rotation_cycles' if remove else
                           'insufficient_cycle_support' if len(values) < 3 else 'cycle_consistent_support'}
    return triangles, decisions


def prepare_graph(out, focal):
    edges, rows = {}, []
    with pycolmap.Database.open(out / 'database.db') as db:
        cameras = db.read_all_cameras()
        assert len(cameras) == 1 and np.array_equal(cameras[0].params, [focal, 160, 120])
        images = {int(im.image_id): im.name for im in db.read_all_images()}
        assert len(images) == 272
        pairids, geometries = db.read_two_view_geometries()
        for pid, geom in zip(pairids, geometries):
            a, b = pycolmap.pair_id_to_image_pair(pid)
            row = {'image_ids': [a, b], 'verified_matches': len(geom.inlier_matches), 'config': int(geom.config)}
            pose = geom.cam2_from_cam1
            usable = pose is not None and len(geom.inlier_matches) >= 15
            if usable:
                R = pose.rotation.matrix()
                usable = bool(np.isfinite(R).all() and abs(np.linalg.det(R) - 1) < 1e-6)
            if not usable:
                row.update(removed=True, reason='missing_valid_fixed_calibration_relative_pose_or_insufficient_matches')
                db.delete_two_view_geometry(a, b)
            else:
                edges[(a, b)] = R
                row.update(R=R.tolist(), t=pose.translation.tolist(), tri_angle_deg=float(np.degrees(geom.tri_angle)))
            rows.append(row)
        triangles, decisions = rotation_cycles(edges)
        for row in rows:
            pair = tuple(row['image_ids'])
            if pair in decisions:
                row.update(decisions[pair])
                if row['removed']:
                    db.delete_two_view_geometry(*pair)
    kept = {p: R for p, R in edges.items() if not decisions[p]['removed']}
    post_triangles, _ = rotation_cycles(kept)
    report = {'method': 'Independent measured relative-rotation triangle closure, not tautological global-pose products. Single simultaneous rejection pass, no threshold sweep.',
              'relative_pose_provenance': 'Copied calibrated fixed190.286 DB; all source two-view poses previously reverified after K update with compute_relative_pose=True; copied K asserted byte-numerically equal. No old200px geometry used.',
              'thresholds': {'min_triangle_support': 3, 'median_cycle_error_deg': 5., 'min_fraction_over5deg': .6},
              'images': images, 'edges': rows, 'triangles': triangles,
              'before_edges_with_pose': len(edges), 'after_edges': len(kept),
              'before_cycle_error_deg': stats([r['error_deg'] for r in triangles]),
              'after_cycle_error_deg': stats([r['error_deg'] for r in post_triangles])}
    dump(out / 'rotation-graph.json', report)
    return report


def global_options(out):
    opts = pycolmap.GlobalPipelineOptions()
    opts.num_threads = 2
    opts.random_seed = 42
    opts.image_path = out / 'images'
    opts.image_names = [r['file'] for r in json.loads((out / 'union.json').read_text())]
    opts.multiple_models = True
    opts.min_model_size = 3
    opts.decompose_relative_pose = False  # Keep the fixed-K relative poses whose measured cycles were audited.
    m = opts.mapper
    m.num_threads = 2
    m.random_seed = 42
    m.image_path = out / 'images'
    m.refine_sensor_from_rig = False
    m.rotation_averaging.random_seed = 42
    m.rotation_averaging.refine_sensor_from_rig = False
    m.rotation_averaging.max_rotation_error_deg = 5.
    m.global_positioning.use_gpu = False
    m.global_positioning.random_seed = 42
    m.global_positioning.refine_sensor_from_rig = False
    m.bundle_adjustment.refine_focal_length = False
    m.bundle_adjustment.refine_principal_point = False
    m.bundle_adjustment.refine_extra_params = False
    m.bundle_adjustment.refine_sensor_from_rig = False
    m.bundle_adjustment.ceres.use_gpu = False
    m.bundle_adjustment.ceres.solver_options.num_threads = 2
    m.bundle_adjustment.ceres.solver_options.max_solver_time_in_seconds = 25.
    m.bundle_adjustment.ceres.solver_options.max_num_iterations = 80
    m.bundle_adjustment.ceres.loss_function_type = pycolmap.LossFunctionType.SOFT_L1
    m.bundle_adjustment.ceres.loss_function_scale = 1.
    m.ba_num_iterations = 3
    m.track_min_num_views_per_track = 3
    m.global_positioning.min_num_view_per_track = 3
    m.track_intra_image_consistency_threshold = 0.
    m.min_tri_angle_deg = 1.
    m.max_normalized_reproj_error = 3. / 190.2863914736595
    m.retriangulation.min_angle = 1.
    m.retriangulation.merge_max_reproj_error = 3.
    m.retriangulation.complete_max_reproj_error = 3.
    return opts


def global_worker(out):
    manager = pycolmap.ReconstructionManager()
    opts = global_options(out)
    (out / 'global-options.txt').write_text(str(opts) + '\n')
    updates = []
    def checkpoint():
        entries = []
        for i in range(manager.size()):
            rec = manager.get(i)
            if len(rec.reg_image_ids()) < 3:
                continue
            folder = out / 'global-checkpoints' / f'update-{len(updates):03d}' / str(i)
            folder.mkdir(parents=True)
            rec.write(folder)
            entries.append({'path': str(folder.relative_to(out)), 'cameras': len(rec.reg_image_ids()), 'raw_points': len(rec.points3D)})
        updates.append(entries)
        dump(out / 'model-ready.json', {'event': 'MODEL_UPDATE', 'updates': len(updates), 'models': entries})
        print('MODEL_READY', json.dumps(entries), flush=True)
    with pycolmap.Database.open(out / 'database.db') as db:
        pipeline = pycolmap.GlobalPipeline(opts, db, manager)
        pipeline.add_callback(int(pycolmap.GlobalPipelineCallback.MODEL_UPDATE_CALLBACK), checkpoint)
        pipeline.run()
    models = out / 'global-models'
    models.mkdir()
    entries = []
    for i in range(manager.size()):
        rec = manager.get(i)
        folder = models / str(i)
        folder.mkdir()
        rec.write(folder)
        entries.append({'path': str(folder.relative_to(out)), 'cameras': len(rec.reg_image_ids()), 'raw_points': len(rec.points3D)})
    dump(out / 'model-ready.json', {'event': 'GLOBAL_SOLVE_COMPLETE', 'models': entries})
    print('GLOBAL_MODELS_READY', json.dumps(entries), flush=True)


def measured_pose_agreement(rec, graph):
    rows = []
    registered = set(rec.reg_image_ids())
    for e in graph['edges']:
        a, b = e['image_ids']
        if e['removed'] or a not in registered or b not in registered:
            continue
        Ra = rec.images[a].cam_from_world().rotation.matrix()
        Rb = rec.images[b].cam_from_world().rotation.matrix()
        rows.append({'images': [a, b], 'error_deg': rotation_error(Rb @ Ra.T, np.array(e['R']))})
    return {'method': 'Global BA relative camera rotations vs independently measured fixed-K native two-view rotations, not composed global cycle identity',
            'rotation_disagreement_deg': stats([r['error_deg'] for r in rows]), 'edges': rows}


def execute(out):
    start = time.monotonic()
    snapshot = json.loads((out / 'source-snapshot.json').read_text())
    report = json.loads((out / 'report.json').read_text())
    graph = prepare_graph(out, report['settings']['common_focal_px'])
    provenance = {r['file']: r for r in snapshot['uniqueImages']}
    graph_and_seed(out / 'database.db', provenance, out)
    report['status'] = 'global-rotation-position-triangulation-bundle'
    report['rotation_cycle_filter'] = {k: v for k, v in graph.items() if k not in ('images', 'edges', 'triangles')}
    dump(out / 'report.json', report)
    try:
        subprocess.run([sys.executable, str(Path(__file__).resolve()), '--worker', str(out)], check=True, timeout=300.)
        report['global_process_status'] = 'completed'
    except subprocess.TimeoutExpired:
        report['global_process_status'] = 'timeout300sec'
    except subprocess.CalledProcessError as exc:
        report['global_process_status'] = f'failed_exit_{exc.returncode}'
    ready = json.loads((out / 'model-ready.json').read_text()) if (out / 'model-ready.json').exists() else {'models': []}
    report['global_ready_event'] = ready
    final_start = time.monotonic()
    for rid, entry in enumerate(ready['models']):
        rec = pycolmap.Reconstruction(out / entry['path'])
        folder = out / f'component-{rid:03d}'
        folder.mkdir()
        raw = folder / 'raw-mapper-model'
        raw.mkdir()
        rec.write(raw)
        remaining = 58. - (time.monotonic() - final_start)
        if remaining > 1 and len(rec.points3D) > 0:
            ba = ba_options(min(remaining, 45.))
            ba.refine_sensor_from_rig = False
            pycolmap.bundle_adjustment(rec, ba)
        for camera in rec.cameras.values():
            assert np.array_equal(camera.params, [report['settings']['common_focal_px'], 160, 120]), 'Global solver changed fixed physical lens'
        export_merged(rec, folder, provenance, report['settings']['common_focal_px'])
        dump(folder / 'global-native-rotation-agreement.json', measured_pose_agreement(rec, graph))
        report['components'].append({'id': folder.name, 'path': folder.name})
        dump(out / 'report.json', report)
    source_hashes = json.loads((out / 'source-artifact-sha256.json').read_text())
    report['source_artifact_unchanged'] = all(sha256(Path(p)) == h for p, h in source_hashes.items())
    assert report['source_artifact_unchanged']
    report['elapsed_seconds'] = time.monotonic() - start
    report['final_ba_and_export_seconds'] = time.monotonic() - final_start
    finalize(out, snapshot, report)
    if not report['components']:
        report['status'] = 'global_failed_no_supported_model'
        dump(out / 'report.json', report)
    summary = json.loads((out / 'summary.json').read_text())
    summary.update(global_process_status=report['global_process_status'], warning=report['limitations'])
    dump(out / 'summary.json', summary)
    dump(out / 'model-ready.json', {'event': 'FILTERED_GLOBAL_EXPORT_COMPLETE', 'status': report['status'],
                                   'components': report['components']})
    print('FILTERED_GLOBAL_MODEL_READY', out, report['status'], flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--worker', type=Path)
    parser.add_argument('--output', type=Path)
    parser.add_argument('--prepare-only', action='store_true')
    args = parser.parse_args()
    if args.worker:
        global_worker(args.worker)
        return
    out = args.output or DATA / ('selected-sfm-global-' + time.strftime('%Y%m%dT%H%M%SZ', time.gmtime()) + '-' + uuid.uuid4().hex[:8])
    if not out.exists():
        out.mkdir(mode=0o700)
        source_report = json.loads((SOURCE / 'report.json').read_text())
        expected = {str(p): sha256(p) for p in SOURCE.rglob('*') if p.is_file()}
        dump(out / 'source-artifact-sha256.json', expected)
        for name in ('source-snapshot.json', 'union.json'):
            shutil.copy2(SOURCE / name, out / name)
        shutil.copytree(SOURCE / 'images', out / 'images')
        for suffix in ('', '-wal', '-shm'):
            src = SOURCE / ('database.db' + suffix)
            if src.exists():
                shutil.copy2(src, out / src.name)
        report = {'schemaVersion': 1, 'status': 'prepared', 'output': str(out), 'source': str(SOURCE),
                  'selectedVideos': SELECTED, 'source_observations': 272, 'unique_images': 272, 'components': [],
                  'settings': {'camera': 'single shared fixed SIMPLE_PINHOLE f/cx/cy; no distortion',
                               'common_focal_px': source_report['settings']['common_focal_px'], 'refine_focal': False,
                               'cpu_threads': 2, 'gpu': False, 'global_timeout_seconds': 300, 'final_ba_budget_seconds': 60},
                  'limitations': 'One global rotation/position/pixel solve of selected native correspondences. Fixed lens remains conditional because prior focal profile was flat. Global optimization does not establish ground-truth shape; raw failed/ambiguous output is retained. No unresolved component is fake-placed.'}
        dump(out / 'report.json', report)
    else:
        assert not (out / 'rotation-graph.json').exists(), 'Never rerun global solve in existing output'
    print('OUTPUT', out, flush=True)
    if not args.prepare_only:
        execute(out)


if __name__ == '__main__':
    main()

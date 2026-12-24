#!/usr/bin/env python3
"""Bounded native-pixel selected34 CPU SfM. No neural geometry is read."""
import argparse
from collections import Counter
import hashlib
import json
from pathlib import Path
import shutil
import threading
import time
import uuid

import cv2
import numpy as np
import pycolmap

from world_sparse import checked_points, dump, sha256, stats
from world_neighborhood_sfm import cycle_counts

ROOT = Path(__file__).resolve().parents[1]
DATA = ROOT / 'data/world-reconstruction'
SOURCE = DATA / 'selected-stitch-20261025T082225Z'
PROJECT = DATA / 'zone-map/project.json'
GRAPH = DATA / 'opening-routes-20261025T011637Z-42d2ec0f/graph.json'
FINGERPRINT = 'abba9614448d8854c1cc423a8818b43b93eca1a60fc2f75df08bf7a2a70f31e5'
SELECTED = ('020820c0 80080001 0008a0c3 820820c1 80080061 14084141 00084242 '
            '000c4145 04084240 01094000 000860c0 04084440 0008484d 10090445 '
            '00090455 006a6200 0c084049 00094245 040840c0 00080044 000a4145 '
            '000d0451 040900c5 50090051 000a0145 10390043 0008c145 040840c3 '
            '1181c800 080ea263 08288049 08088243 000a8249 018008c3').split()


def rgb_digest(path):
    bgr = cv2.imread(str(path), cv2.IMREAD_COLOR)
    if bgr is None or bgr.shape != (240, 320, 3):
        raise ValueError(f'Not native RGB320x240: {path}')
    rgb = cv2.cvtColor(bgr, cv2.COLOR_BGR2RGB)
    return hashlib.sha256(rgb.tobytes()).hexdigest(), list(rgb.shape)


def prepare(out):
    project = json.loads(PROJECT.read_text())
    assert project['revision'] == 1 and project['anchors'] == []
    assert project['scopeFingerprint'] == FINGERPRINT
    assert project['selectedVideos'] == SELECTED and len(set(SELECTED)) == 34
    expected = {str(PROJECT): sha256(PROJECT), str(GRAPH): sha256(GRAPH)}
    source_manifest = SOURCE / 'manifest.json'
    assert json.loads(source_manifest.read_text())['selectedVideos'] == SELECTED
    expected[str(source_manifest)] = sha256(source_manifest)
    grouped, observations = {}, []
    (out / 'images').mkdir()
    for video in SELECTED:
        path = SOURCE / 'clips' / video / 'manifest.json'
        m = json.loads(path.read_text())
        expected[str(path)] = sha256(path)
        assert m['selectedVideos'] == [video]
        assert m['scopeFingerprint'] == FINGERPRINT
        assert m['projectSHA256'] == expected[str(PROJECT)]
        assert len(m['inputs']) >= 8
        for s in m['inputs']:
            assert s['native_wh'] == [320, 240]
            src = path.parent / s['file']
            png_hash = sha256(src)
            rgb_hash, shape = rgb_digest(src)
            aliases = s['aliases']
            assert aliases and all(a['videoId'] == video for a in aliases)
            for a in aliases:
                assert a['pngSHA256'] == png_hash and a['rgbSHA256'] == rgb_hash
                assert a['frame'] == s['sourceVideoFrame']
            expected[str(src)] = png_hash
            row = {'videoId': video, 'clip': video, 'frame': s['sourceVideoFrame'],
                   'path': str(src), 'pngSHA256': png_hash, 'rgbSHA256': rgb_hash,
                   'shape': shape, 'sourceSHA256': aliases[0]['sourceSHA256']}
            key = (rgb_hash, tuple(shape))
            if key not in grouped:
                name = f'{video}-{row["frame"]:05d}.png'
                shutil.copy2(src, out / 'images' / name)
                assert sha256(out / 'images' / name) == png_hash
                grouped[key] = {'file': name, 'rgbSHA256': rgb_hash, 'shape': shape,
                                'aliases': []}
            grouped[key]['aliases'].append(row)
            observations.append(row)
    union = list(grouped.values())
    snapshot = {'schemaVersion': 1, 'selectedVideos': SELECTED, 'revision': 1,
                'scopeFingerprint': FINGERPRINT, 'project': project,
                'projectSHA256': expected[str(PROJECT)], 'inputSHA256': expected,
                'observations': observations, 'uniqueImages': union,
                'deduplication': 'Exact native RGB SHA256 AND shape only; all aliases retained'}
    dump(out / 'source-snapshot.json', snapshot)
    dump(out / 'union.json', union)
    return snapshot


def graph_and_seed(dbpath, provenance, out):
    graph = json.loads(GRAPH.read_text())
    walking = {e['videoId'] for e in graph['edges']
               if e.get('videoId') in SELECTED and e.get('kind') in ('forward', 'walk', 'middle')}
    edges, rows, candidates = {}, [], []
    with pycolmap.Database.open(dbpath) as db:
        images = {im.image_id: im.name for im in db.read_all_images()}
        pairids, geometries = db.read_two_view_geometries()
        for pairid, geom in zip(pairids, geometries):
            a, b = pycolmap.pair_id_to_image_pair(pairid)
            matches = np.asarray(geom.inlier_matches)
            if len(matches) < 15:
                continue
            aa, bb = provenance[images[a]]['aliases'], provenance[images[b]]['aliases']
            temporal = [(x, y) for x in aa for y in bb if x['videoId'] == y['videoId']]
            walk = any(x['videoId'] in walking for x, y in temporal)
            span = max((abs(x['frame'] - y['frame']) for x, y in temporal), default=0)
            angle = float(geom.tri_angle)
            row = {'image_ids': [a, b], 'images': [images[a], images[b]],
                   'verified_matches': len(matches), 'config': int(geom.config),
                   'tri_angle_deg': float(np.degrees(angle)) if angle >= 0 else None,
                   'walking_metadata': walk, 'temporal_span': span,
                   'matches': matches.tolist()}
            rows.append(row)
            edges[(a, b)] = matches.tolist()
            if angle >= np.radians(1) and int(geom.config) == int(pycolmap.TwoViewGeometryConfiguration.CALIBRATED):
                candidates.append(((walk, bool(temporal), min(span, 30), len(matches)), a, b, row))
    cycles = cycle_counts(edges)
    dump(out / 'native-feature-graph.json', {'images': images, 'edges': rows,
          'feature_cycles': cycles, 'cycle_sampling': 'up to200 graph triangles seed42',
          'closed_feature_cycles': sum(r['closed_feature_cycles'] for r in cycles),
          'candidate_paths': sum(r['candidate_paths'] for r in cycles),
          'walkingVideos': sorted(walking)})
    seed = max(candidates, default=None, key=lambda x: x[0])
    return seed


def export_component(rec, folder, provenance, out, token):
    folder.mkdir(exist_ok=True)
    before = folder / 'raw-mapper-model'
    before.mkdir()
    rec.write(before)
    ba = pycolmap.BundleAdjustmentOptions()
    ba.refine_focal_length = True
    ba.refine_principal_point = False
    ba.refine_extra_params = False
    ba.ceres.loss_function_type = pycolmap.LossFunctionType.SOFT_L1
    ba.ceres.loss_function_scale = 1.
    ba.ceres.use_gpu = False
    ba.ceres.solver_options.num_threads = 2
    ba.ceres.solver_options.max_num_iterations = 60
    ba.ceres.solver_options.max_solver_time_in_seconds = 25.
    pycolmap.bundle_adjustment(rec, ba, cancellation_token=token)
    model = folder / 'model'
    model.mkdir()
    rec.write(model)
    rec.write_text(model)
    points, metrics = checked_points(rec)
    cameras = []
    for image_id in rec.reg_image_ids():
        im = rec.images[image_id]
        pose = im.cam_from_world()
        cam = rec.cameras[im.camera_id]
        cameras.append({'image': im.name, 'image_id': int(image_id),
                        'camera_id': int(im.camera_id), 'K': cam.calibration_matrix().tolist(),
                        'R': pose.rotation.matrix().tolist(), 't': pose.translation.tolist(),
                        'center': im.projection_center().tolist(),
                        'sourcealiases': provenance[im.name]['aliases'],
                        'aliases': provenance[im.name]['aliases']})
    cross = 0
    for p in points:
        videos = sorted({a['videoId'] for ob in p['observations']
                         for a in provenance[ob['image']]['aliases']})
        p['sourceVideos'] = videos
        cross += len(videos) > 1
    videos = sorted({a['videoId'] for c in cameras for a in c['sourcealiases']})
    metrics.update(cameras=len(cameras), videos=videos, cross_video_tracks=cross,
                   common_focal_px=float(cameras[0]['K'][0][0]) if cameras else None,
                   camera_ids=sorted({c['camera_id'] for c in cameras}),
                   filters={'max_each_observation_reprojection_native_px': 3.,
                            'min_max_track_parallax_deg': 1., 'all_depths_positive': True},
                   robust_loss='SOFT_L1 scale1 native pixel, final joint shared-focal BA')
    dump(folder / 'points.json', points)
    dump(folder / 'cameras.json', {'convention': 'X_camera = R @ X_world + t; +z forward, +y down',
                                  'scale': 'independent arbitrary gauge; NOT metric', 'cameras': cameras})
    dump(folder / 'metrics.json', metrics)
    return {'id': folder.name, 'path': str(folder.relative_to(out)), **metrics}, cameras


def solve(out, snapshot):
    start = time.monotonic()
    token = pycolmap.CancellationToken()
    timer = threading.Timer(405., token.cancel)
    timer.daemon = True
    timer.start()
    report = {'schemaVersion': 1, 'status': 'extracting', 'output': str(out),
              'selectedVideos': SELECTED, 'scopeFingerprint': FINGERPRINT,
              'source_observations': len(snapshot['observations']),
              'unique_images': len(snapshot['uniqueImages']), 'components': [],
              'settings': {'cpu_threads': 2, 'camera': 'shared SIMPLE_PINHOLE; fixed cx160 cy120; no distortion',
                           'initial_focal_px': 200., 'refine_focal': True, 'sift_max_features': 1500,
                           'matching': 'exhaustive all selected unique image pairs',
                           'mapper_max_seconds': 240, 'total_cancel_seconds': 405,
                           'neural_geometry_used': False},
              'limitations': 'Sparse observed geometry only; arbitrary independent component scales. Unknown focal learned from correspondences, not known FOV. No fake component placement, surfaces, or independent ground-truth accuracy claims.'}
    dump(out / 'report.json', report)
    dbpath = out / 'database.db'
    provenance = {r['file']: r for r in snapshot['uniqueImages']}
    reader = pycolmap.ImageReaderOptions(camera_model='SIMPLE_PINHOLE', camera_params='200,160,120')
    feature = pycolmap.FeatureExtractionOptions(num_threads=2, use_gpu=False)
    feature.sift.max_num_features = 1500
    pycolmap.extract_features(dbpath, out / 'images', list(provenance),
        camera_mode=pycolmap.CameraMode.SINGLE, reader_options=reader,
        extraction_options=feature, device=pycolmap.Device.cpu, cancellation_token=token)
    report['status'] = 'matching'
    dump(out / 'report.json', report)
    matching = pycolmap.FeatureMatchingOptions(num_threads=2, use_gpu=False)
    matching.sift.max_ratio = .75
    pycolmap.match_exhaustive(dbpath, matching_options=matching,
                             device=pycolmap.Device.cpu, cancellation_token=token)
    seed = graph_and_seed(dbpath, provenance, out)
    opts = pycolmap.IncrementalPipelineOptions()
    opts.num_threads = 2
    opts.random_seed = 42
    opts.multiple_models = True
    opts.max_num_models = 50
    opts.min_model_size = 3
    opts.max_model_overlap = 3
    opts.max_runtime_seconds = min(240, max(1, int(350 - (time.monotonic() - start))))
    opts.ba_refine_focal_length = True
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
    if seed:
        opts.init_image_id1, opts.init_image_id2 = seed[1:3]
        report['initial_pair'] = seed[3]
    else:
        report['initial_pair'] = {'method': 'automatic translation/parallax verified; no supported metadata endpoint seed'}
    report['status'] = 'mapping'
    dump(out / 'report.json', report)
    models = out / 'mapper-models'
    models.mkdir()
    reconstructions = pycolmap.incremental_mapping(dbpath, out / 'images', models,
                                                  options=opts, cancellation_token=token)
    for rid, rec in sorted(reconstructions.items()):
        metrics, cameras = export_component(rec, out / f'component-{rid:03d}', provenance, out, token)
        report['components'].append(metrics)
        dump(out / 'report.json', report)
    report['elapsed_seconds'] = time.monotonic() - start
    report['cancelled'] = token.is_cancelled
    finalize(out, snapshot, report)
    timer.cancel()
    print(json.dumps({'output': str(out), 'elapsed': report['elapsed_seconds'],
                      'components': report['components']}, indent=2), flush=True)


def finalize(out, snapshot, report):
    """Audit/export bookkeeping only; safe recovery without another geometric solve."""
    registered = {v: [] for v in SELECTED}
    accepted, rejected = [], []
    for folder in sorted(out.glob('component-*')):
        metrics = json.loads((folder / 'metrics.json').read_text())
        points = json.loads((folder / 'points.json').read_text())
        unique_tracks = [p for p in points if len({o['image'] for o in p['observations']}) == len(p['observations'])]
        if len(unique_tracks) != len(points):
            # COLMAP may retain conflicting track elements; never publish two rays from one image as independent support.
            metrics['rejected']['duplicate_image_track'] = metrics['rejected'].get('duplicate_image_track', 0) + len(points) - len(unique_tracks)
            metrics['accepted_points'] = len(unique_tracks)
            metrics['reprojection_px'] = stats([o['error_px'] for p in unique_tracks for o in p['observations']])
            metrics['max_track_parallax_deg'] = stats([p['max_parallax_deg'] for p in unique_tracks])
            metrics['cross_video_tracks'] = sum(len(p['sourceVideos']) > 1 for p in unique_tracks)
            metrics['accepted_positive_depth_fraction'] = 1. if unique_tracks else None
            metrics['filters']['unique_image_per_track'] = True
            dump(folder / 'points.json', unique_tracks)
            dump(folder / 'metrics.json', metrics)
        row = {'id': folder.name, 'path': folder.name, **metrics}
        focal = metrics['common_focal_px']
        valid = focal is not None and np.isfinite(focal) and focal > 0 and metrics['accepted_points'] > 0
        row['status'] = 'sparse_component' if valid else 'unresolved_nonphysical_or_no_filtered_points'
        row['calibration_warning'] = ('Extreme self-calibration; geometrically degenerate or weakly constrained focal'
                                      if focal is None or focal < 32 or focal > 3200 else
                                      'Unknown focal is fit-only, not independently calibrated')
        (accepted if valid else rejected).append(row)
        if valid:
            cameras = json.loads((folder / 'cameras.json').read_text())['cameras']
            for c in cameras:
                for a in c['sourcealiases']:
                    registered[a['videoId']].append({'component': folder.name, 'image': c['image'], 'frame': a['frame']})
    report['components'] = accepted
    report['rejected_components'] = rejected
    report['all_raw_component_count'] = len(accepted) + len(rejected)
    report['component_acceptance'] = 'Positive finite physical focal AND at least one point passing predeclared reprojection<=3px/parallax>=1deg/positive-depth filters. All rejected roots and unconstrained BA outputs retained, not fake-placed.'
    counts = Counter(a['videoId'] for a in snapshot['observations'])
    report['coverage'] = [{'videoId': v, 'native_observations': counts[v],
                           'status': 'registered' if registered[v] else 'unregistered',
                           'registered_cameras': registered[v],
                           'reason': None if registered[v] else 'No accepted translation-supported incremental component within bounded solve'}
                          for v in SELECTED]
    report['source_inputs_unchanged'] = all(sha256(Path(p)) == h for p, h in snapshot['inputSHA256'].items())
    assert report['source_inputs_unchanged']
    report['status'] = 'completed' if accepted else 'no_translation_supported_model'
    dump(out / 'coverage.json', report['coverage'])
    dump(out / 'report.json', report)
    graph = json.loads((out / 'native-feature-graph.json').read_text())
    summary = {'status': report['status'], 'source_observations': len(snapshot['observations']),
               'unique_images': len(snapshot['uniqueImages']),
               'registered_videos': sum(bool(registered[v]) for v in SELECTED),
               'unique_registered_images': len({c['image'] for rows in registered.values() for c in rows}),
               'unregistered_videos': [v for v in SELECTED if not registered[v]],
               'independent_sparse_roots': len(accepted), 'rejected_roots': len(rejected),
               'filtered_points_across_roots': sum(c['accepted_points'] for c in accepted),
               'cross_video_tracks_across_roots': sum(c['cross_video_tracks'] for c in accepted),
               'elapsed_seconds': report.get('elapsed_seconds'),
               'elapsed_seconds_upper_bound': report.get('elapsed_seconds_upper_bound'),
               'verified_edges': len(graph['edges']), 'feature_cycle_candidate_paths': graph['candidate_paths'],
               'closed_feature_cycles': graph['closed_feature_cycles'],
               'components': [{'id': c['id'], 'cameras': c['cameras'], 'videos': len(c['videos']),
                               'points': c['accepted_points'], 'focal_px': c['common_focal_px'],
                               'cross_video_tracks': c['cross_video_tracks'],
                               'reprojection_px': c['reprojection_px'], 'parallax_deg': c['max_track_parallax_deg']}
                              for c in accepted],
               'warning': 'Independent overlapping roots, NOT one jointly calibrated34video world; cross-root point counts are not unique physical landmarks. Extreme focals indicate calibration ambiguity. Rejected roots remain archived.'}
    dump(out / 'summary.json', summary)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--prepare-only', action='store_true')
    parser.add_argument('--output', type=Path)
    parser.add_argument('--finalize-only', action='store_true', help='Recover saved numeric exports; never repeat mapping/BA')
    args = parser.parse_args()
    cv2.setNumThreads(2)
    cv2.setRNGSeed(42)
    out = args.output or DATA / ('selected-sfm-' + time.strftime('%Y%m%dT%H%M%SZ', time.gmtime()) + '-' + uuid.uuid4().hex[:8])
    if args.finalize_only:
        snapshot = json.loads((out / 'source-snapshot.json').read_text())
        report = json.loads((out / 'report.json').read_text())
        last_export = max(p.stat().st_mtime for p in out.glob('component-*/metrics.json'))
        report.setdefault('elapsed_seconds_upper_bound', last_export - (out / 'source-snapshot.json').stat().st_mtime)
        report['finalization_recovery'] = 'Completed geometric solve; recovered bookkeeping after bool-property API mismatch. No second mapping or BA.'
        report['cancelled'] = False
        finalize(out, snapshot, report)
        print('FINALIZED', out, 'COMPONENTS', len(report['components']), 'REJECTED', len(report['rejected_components']), flush=True)
        return
    if out.exists():
        assert not (out / 'database.db').exists(), 'Never rerun or overwrite an existing solve'
        snapshot = json.loads((out / 'source-snapshot.json').read_text())
        assert all(sha256(Path(p)) == h for p, h in snapshot['inputSHA256'].items())
    else:
        out.mkdir(mode=0o700)
        snapshot = prepare(out)
    print('OUTPUT', out, flush=True)
    if not args.prepare_only:
        solve(out, snapshot)


if __name__ == '__main__':
    main()

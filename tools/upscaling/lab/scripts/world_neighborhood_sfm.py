#!/usr/bin/env python3
"""Joint CPU feature SfM, independent of neural geometry; observed points only."""
import argparse
from collections import Counter
import hashlib
import itertools
import json
from pathlib import Path
import shutil
import time
import uuid

import cv2
import numpy as np
import pycolmap

from world_sparse import (checked_points, database_features, dump, export, extract,
                          localize, sha256, split_samples, stats, verify)
from world_hybrid_prior import resize_matrix

ROOT = Path(__file__).resolve().parents[1]
DATA = ROOT/'data/world-reconstruction'
BATCHES = ['joint-pilot-stage2-20261024T092536Z-strong-00-311abb6f',
           'joint-pilot-stage2-20261024T092536Z-strong-01-be506c99',
           'joint-pilot-stage2-20261024T092536Z-provisional-02-2085061f']


def native_intrinsics(K, native_wh, processed_wh):
    return np.linalg.solve(resize_matrix(native_wh, processed_wh), K)


def neural_calibration(directory):
    directory = directory.resolve()
    metadata = json.loads((directory/'run.json').read_text())
    paths = [directory/'run.json', directory/'predictions.npz']
    hashes = {str(p): sha256(p) for p in paths}
    if metadata['status'] != 'completed' or len(metadata['samples']) != 20:
        raise ValueError('Expected original completed20view neural calibration prior')
    if hashes[str(paths[1])] != metadata['artifacts']['predictions.npz']['sha256']:
        raise ValueError('Calibration source prediction hash mismatch')
    with np.load(paths[1], allow_pickle=False) as archive:
        Ks = archive['intrinsics'].astype(float)
        rgb = archive['rgb']
        rgb_hashes = [hashlib.sha256(im.tobytes()).hexdigest() for im in rgb]
    Kprocessed = np.median(Ks, axis=0)
    resolution = metadata['resolution']
    K = native_intrinsics(Kprocessed, resolution['native_wh'], resolution['processed_wh'])
    if not np.isfinite(K).all() or min(K[0, 0], K[1, 1]) <= 0 or not np.allclose(K[2], [0, 0, 1]):
        raise ValueError('Invalid inferred calibration')
    provenance = {'kind': 'NEURAL-INFERRED intrinsics prior, NOT known FOV or ground truth',
                  'source': str(directory), 'source_sha256': hashes,
                  'median_processed_K': Kprocessed.tolist(), 'native_K': K.tolist(),
                  'native_wh': resolution['native_wh'], 'processed_wh': resolution['processed_wh'],
                  'native_to_processed_halfpixel_matrix': resize_matrix(resolution['native_wh'], resolution['processed_wh']).tolist(),
                  'conversion': 'K_native = inverse(halfpixel_resize_matrix) @ median(predicted_processed_K)',
                  'source_samples': metadata['samples'], 'source_processed_RGB_sha256': rgb_hashes,
                  'processed_fx_fy_range': [[float(Ks[:, j, j].min()), float(Ks[:, j, j].max())] for j in (0, 1)]}
    return K, provenance, hashes


def deduplicate(records, held_hashes):
    grouped = {}
    for r in records:
        if r['sha256'] in held_hashes or (r['clip'] == '020c1001' and 11 <= r['frame'] <= 15):
            continue
        grouped.setdefault(r['sha256'], []).append(r)
    return [{'sha256': h, 'aliases': rows, 'file': f"{rows[0]['clip']}-frame-{rows[0]['frame']:03}.png"}
            for h, rows in grouped.items()]


def prepare(out):
    pilot = ROOT/'data/locations/mushroom-approach/020c1001/manifest.json'
    m, verified = verify(pilot)
    train, held = split_samples(m['samples'])
    records = [{'path': str(pilot.parent/'images'/s['file']), 'clip': '020c1001',
                'frame': s['sourceFrame'], 'sha256': s['sha256'], 'grade': 'primary'} for s in train]
    manifests = [pilot]
    expected = {v['path']: v['sha256'] for v in verified}
    for folder in [DATA/b for b in BATCHES]:
        manifest = folder/'manifest.json'
        manifests.append(manifest)
        batch = json.loads(manifest.read_text())
        for original in batch['originals']:
            if original['path'] in expected and expected[original['path']] != original['sha256']:
                raise ValueError('Conflicting original hash')
            expected[original['path']] = original['sha256']
        for s in batch['samples']:
            path = folder/'images'/s['file']
            expected[str(path)] = s['sha256']
            records.append({'path': str(path), 'clip': s['sourceClipHash'],
                            'frame': s['sourceVideoFrame'], 'sha256': s['sha256'],
                            'grade': s.get('selectionGrade', 'primary'), 'batch': folder.name})
    for path in manifests:
        expected[str(path)] = sha256(path)
    for path, h in expected.items():
        if sha256(Path(path)) != h:
            raise ValueError(f'Input hash mismatch: {path}')
    union = deduplicate(records, {s['sha256'] for s in held})
    images = out/'images'
    images.mkdir()
    for r in union:
        src = Path(r['aliases'][0]['path'])
        im = cv2.imread(str(src))
        if im is None or im.shape != (240, 320, 3):
            raise ValueError(f'Not native 320x240: {src}')
        shutil.copy2(src, images/r['file'])
        if sha256(images/r['file']) != r['sha256']:
            raise ValueError('Copy hash mismatch')
    dump(out/'union.json', union)
    return union, held, pilot.parent/'images', expected


def rotation_angle(R):
    return float(np.degrees(np.arccos(np.clip((np.trace(R)-1)/2, -1, 1))))


def cycle_counts(edges, limit=200):
    """Feature-index cycles from independently verified edges, not pose identities."""
    neighbors = {}
    for a, b in edges:
        neighbors.setdefault(a, set()).add(b)
        neighbors.setdefault(b, set()).add(a)
    triangles = []
    for a in sorted(neighbors):
        for b, c in itertools.combinations(sorted(x for x in neighbors[a] if x > a), 2):
            if (b, c) not in edges:
                continue
            triangles.append((a, b, c))
    if len(triangles) > limit:
        pick = np.random.default_rng(42).choice(len(triangles), limit, replace=False)
        triangles = [triangles[i] for i in sorted(pick)]
    rows = []
    for a, b, c in triangles:
        ab, ac, bc = dict(edges[(a, b)]), dict(edges[(a, c)]), dict(edges[(b, c)])
        candidates = [(i, j, bc[j]) for i, j in ab.items() if j in bc]
        closed = sum(ac.get(i) == k for i, j, k in candidates)
        rows.append({'images': [a, b, c], 'candidate_paths': len(candidates),
                     'closed_feature_cycles': closed})
    return rows


def closure(dbpath, cameras, provenance):
    byname = {c['image']: c for c in cameras}
    rows, edges, residuals, cross_residuals = [], {}, [], []
    with pycolmap.Database.open(dbpath) as db:
        images = {im.image_id: im.name for im in db.read_all_images()}
        keypoints = {i: db.read_keypoints(i)[:, :2] for i, n in images.items() if n in byname}
        pairids, geoms = db.read_two_view_geometries()
        for pairid, geom in zip(pairids, geoms):
            a, b = pycolmap.pair_id_to_image_pair(pairid)
            na, nb = images[a], images[b]
            if na not in byname or nb not in byname or len(geom.inlier_matches) < 8:
                continue
            ca, cb = byname[na], byname[nb]
            matches = np.asarray(geom.inlier_matches)
            p, q = keypoints[a][matches[:, 0]], keypoints[b][matches[:, 1]]
            Ra, Rb = np.array(ca['R']), np.array(cb['R'])
            relative_R = Rb @ Ra.T
            t = np.array(cb['t'])-relative_R @ np.array(ca['t'])
            tx = np.array([[0, -t[2], t[1]], [t[2], 0, -t[0]], [-t[1], t[0], 0]])
            F = np.linalg.inv(cb['K']).T @ tx @ relative_R @ np.linalg.inv(ca['K'])
            ph, qh = np.c_[p, np.ones(len(p))], np.c_[q, np.ones(len(q))]
            lq, lp = ph @ F.T, qh @ F
            denom = np.sum(lq[:, :2]**2+lp[:, :2]**2, axis=1)
            err = np.abs(np.sum(qh*lq, axis=1))/np.sqrt(np.maximum(denom, 1e-30))
            residuals.extend(err.tolist())
            row = {'images': [na, nb], 'verified_matches': len(matches),
                   'cross_clip': provenance[na]['aliases'][0]['clip'] != provenance[nb]['aliases'][0]['clip'],
                   'pose_sampson_px': stats(err), 'camera_baseline': float(np.linalg.norm(t))}
            if geom.cam2_from_cam1 is not None:
                row['two_view_vs_global_rotation_deg'] = rotation_angle(
                    geom.cam2_from_cam1.rotation.matrix() @ relative_R.T)
            if row['cross_clip']:
                cross_residuals.extend(err.tolist())
            rows.append(row)
            edges[(a, b)] = [(int(i), int(j)) for i, j in matches]
    cycles = cycle_counts(edges)
    candidates = sum(r['candidate_paths'] for r in cycles)
    rotations = [r['two_view_vs_global_rotation_deg'] for r in rows if 'two_view_vs_global_rotation_deg' in r]
    return {'method': 'Training-data consistency only. Independent two-view matching feature cycles and two-view-vs-BA pose residuals; not independent ground truth. No tautological composed-pose cycle claim.',
            'verified_registered_edges': len(rows), 'cross_clip_edges': sum(r['cross_clip'] for r in rows),
            'rotation_disagreement_deg': stats(rotations), 'feature_cycle_triangle_limit': 200,
            'verified_pair_pose_sampson_px': stats(residuals),
            'cross_clip_verified_pair_pose_sampson_px': stats(cross_residuals),
            'feature_cycle_sampling': 'seed42 uniform sample without replacement over graph triangles',
            'feature_cycle_candidate_paths': candidates,
            'feature_cycle_closed_fraction': sum(r['closed_feature_cycles'] for r in cycles)/candidates if candidates else None,
            'edges': rows, 'feature_cycles': cycles}


def options(learn):
    opts = pycolmap.IncrementalPipelineOptions()
    opts.num_threads = 2
    opts.random_seed = 42
    opts.multiple_models = True
    opts.max_num_models = 10
    opts.max_model_overlap = 3
    opts.min_model_size = 3
    opts.max_runtime_seconds = 120
    opts.ba_refine_focal_length = learn
    opts.ba_refine_principal_point = False
    opts.ba_refine_extra_params = False
    opts.ba_use_gpu = False
    opts.ba_global_max_num_iterations = 80
    opts.mapper.abs_pose_refine_focal_length = False
    opts.mapper.abs_pose_refine_extra_params = False
    opts.mapper.init_min_num_inliers = 40
    opts.mapper.init_min_tri_angle = 2.
    opts.mapper.filter_max_reproj_error = 3.
    opts.mapper.filter_min_tri_angle = 1.
    opts.mapper.abs_pose_max_error = 3.
    opts.triangulation.min_angle = 1.
    return opts


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--calibration-prior', type=Path, help='Run only one fixed shared PINHOLE calibration inferred from this neural run')
    args = parser.parse_args()
    cv2.setNumThreads(2)
    cv2.setRNGSeed(42)
    start = time.monotonic()
    out = DATA/('neighborhood-sfm-'+time.strftime('%Y%m%dT%H%M%SZ', time.gmtime())+'-'+uuid.uuid4().hex[:8])
    out.mkdir(mode=0o700)
    union, held, pilot_images, expected = prepare(out)
    calibration = None
    Kprior = None
    configurations = [('fixed-200', False), ('learned-200', True)]
    if args.calibration_prior:
        Kprior, calibration, prior_hashes = neural_calibration(args.calibration_prior)
        expected.update(prior_hashes)
        configurations = [('neural-prior', False)]
    provenance = {r['file']: r for r in union}
    report = {'private': True, 'script_sha256': sha256(Path(__file__)), 'pycolmap': pycolmap.__version__,
              'input_sha256': expected, 'training_unique_images': len(union),
              'training_clips': sorted({a['clip'] for r in union for a in r['aliases']}),
              'heldout_source_frames': [s['sourceFrame'] for s in held],
              'settings': {'threads': 2, 'seed': 42, 'device': 'CPU', 'camera': 'single fixed PINHOLE fx/fy/cx/cy, no distortion' if calibration else 'single SIMPLE_PINHOLE, cx160 cy120 fixed, no distortion',
                           'calibration_prior': calibration,
                           'configurations_preselected': [{'name': n, 'initial_K': Kprior.tolist() if calibration else [[200., 0, 160.], [0, 200., 120.], [0, 0, 1.]], 'refine_common_focal': learn} for n, learn in configurations],
                           'matching': 'Independent exhaustive matching and two-view verification in each configuration after initial camera calibration',
                           'initial_pair': 'Automatic for fixed calibration; learned200 primary source0/26 endpoints. No forced component merging.',
                           'holdout': 'Source11..15 excluded by SHA and source identity before all geometry; fit-only PnP with disjoint untouched test correspondences',
                           'limits': 'Arbitrary scale and uncertain calibration. Sparse observed feature geometry only, not dense scene/backside/metric reconstruction. Holdouts are conditional localization, not independent view synthesis.'},
              'configurations': []}
    dump(out/'report.json', report)
    print('OUTPUT', out, 'UNIQUE', len(union), 'CLIPS', len(report['training_clips']), flush=True)
    if calibration:
        print('NEURAL_PRIOR_NATIVE_K', Kprior.tolist(), flush=True)
    template = out/'unmatched-features.db'
    extract(template, out/'images', list(provenance))
    tf = database_features(template)
    held_db = out/'heldout-features.db'
    extract(held_db, pilot_images, [s['file'] for s in held])
    hf = database_features(held_db)
    for name, learn in configurations:
        folder = out/name
        folder.mkdir()
        dbpath = folder/'database.db'
        shutil.copy2(template, dbpath)
        with pycolmap.Database.open(dbpath) as db:
            for cam in db.read_all_cameras():
                if calibration:
                    cam.model = pycolmap.CameraModelId.PINHOLE
                    cam.params = np.array([Kprior[0, 0], Kprior[1, 1], Kprior[0, 2], Kprior[1, 2]])
                else:
                    cam.params = np.array([200., 160., 120.])
                db.update_camera(cam)
        matching = pycolmap.FeatureMatchingOptions(num_threads=2, use_gpu=False)
        matching.sift.max_ratio = .75
        verification = pycolmap.TwoViewGeometryOptions(compute_relative_pose=True)
        verification.ransac.random_seed = 42
        pycolmap.match_exhaustive(dbpath, matching_options=matching,
                                 verification_options=verification, device=pycolmap.Device.cpu)
        opts = options(learn)
        if learn:
            with pycolmap.Database.open(dbpath) as db:
                names = {im.name: im.image_id for im in db.read_all_images()}
            opts.init_image_id1 = names['020c1001-frame-000.png']
            opts.init_image_id2 = names['020c1001-frame-026.png']
        cr = {'name': name, 'options': str(opts), 'components': []}
        report['configurations'].append(cr)
        models = pycolmap.incremental_mapping(dbpath, out/'images', folder/'models', options=opts)
        for mid, rec in sorted(models.items(), key=lambda item: -item[1].num_reg_images()):
            dest = folder/f'component-{mid}'
            dest.mkdir()
            points, metrics = checked_points(rec)
            cameras = []
            for im in rec.images.values():
                if not im.has_pose:
                    continue
                pose = im.cam_from_world()
                cameras.append({'image': im.name, 'role': 'train',
                                'K': rec.cameras[im.camera_id].calibration_matrix().tolist(),
                                'R': pose.rotation.matrix().tolist(), 't': pose.translation.tolist(),
                                'center': im.projection_center().tolist(),
                                'provenance': provenance[im.name]})
            K = np.array(cameras[0]['K'])
            holdout, hc = localize(points, tf, hf, K, held)
            export(dest, points, cameras+hc)
            dump(dest/'heldout.json', holdout)
            consistency = closure(dbpath, cameras, provenance)
            dump(dest/'closure.json', consistency)
            support = Counter(a['clip'] for c in cameras for a in { (a['clip'], a['frame']): a for a in c['provenance']['aliases'] }.values())
            cross_points = sum(len({provenance[o['image']]['aliases'][0]['clip'] for o in p['observations']}) > 1 for p in points)
            row = {'id': mid, 'path': str(dest), 'registered_cameras': len(cameras),
                   'common_focal_px': float(K[0, 0]), 'common_K_native': K.tolist(), 'per_clip_support': dict(support),
                   'metrics': metrics, 'cross_clip_points': cross_points,
                   'closure_summary': {k: v for k, v in consistency.items() if k not in ('edges', 'feature_cycles')},
                   'heldout_summary': [{k: v for k, v in h.items() if k != 'correspondences'} for h in holdout]}
            cr['components'].append(row)
            dump(out/'report.json', report)
            print('COMPONENT', name, mid, len(cameras), 'focal', K[0, 0], 'points', len(points), 'clips', dict(support), flush=True)
        registered = {c['image'] for row in cr['components'] for c in json.loads((Path(row['path'])/'cameras.json').read_text())['cameras'] if c['role'] == 'train'}
        cr['unregistered_images'] = sorted(set(provenance)-registered)
        cr['status'] = 'completed' if models else 'failed_no_model'
        dump(out/'report.json', report)
    report['inputs_unchanged'] = all(sha256(Path(p)) == h for p, h in expected.items())
    report['elapsed_seconds'] = time.monotonic()-start
    report['process_memory'] = [s.strip() for s in Path('/proc/self/status').read_text().splitlines() if s.startswith(('VmHWM:', 'VmRSS:'))]
    dump(out/'report.json', report)
    print('COMPLETE', out, 'seconds', report['elapsed_seconds'], report['process_memory'], flush=True)


if __name__ == '__main__':
    main()

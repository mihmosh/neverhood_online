#!/usr/bin/env python3
"""Register another shot to immutable sparse training geometry, CPU only."""
import argparse
import hashlib
import itertools
import json
from pathlib import Path
import subprocess
import shutil
import time
import uuid

import cv2
import numpy as np
import pycolmap
from scipy.optimize import least_squares

from world_sparse import database_features, dump, export, extract, localize, sha256, stats

from world_neighborhood import original_source

ROOT = Path(__file__).resolve().parents[1]


def decode(path):
    return subprocess.check_output(['ffmpeg', '-v', 'error', '-threads', '1', '-i', str(path),
                                    '-map', '0:v:0', '-an', '-f', 'rawvideo',
                                    '-pix_fmt', 'rgb24', '-threads', '1', '-'])


def verified_clip(folder):
    manifest = folder/'manifest.json'
    m = json.loads(manifest.read_text())
    ffv1 = next(o for o in m['outputs'] if o['path'] == 'original.ffv1.mkv')
    targets = [(manifest, sha256(manifest)),
               (original_source(folder, m['source']['originalPath']), m['source']['sha256']),
               (folder/m['original']['path'], m['original']['sha256']),
               (folder/ffv1['path'], ffv1['sha256'])]
    records = []
    for path, expected in targets:
        actual = sha256(path)
        if actual != expected:
            raise ValueError(f'Hash mismatch: {path}')
        records.append({'path': str(path), 'sha256': actual, 'bytes': path.stat().st_size})
    raw = decode(folder/ffv1['path'])
    raw_hash = hashlib.sha256(raw).hexdigest()
    if raw_hash != m['validation']['losslessRGBSHA256']:
        raise ValueError('Decoded RGB stream differs from export manifest')
    frames = np.frombuffer(raw, np.uint8).reshape(-1, 240, 320, 3)
    if len(frames) != m['source']['frameCount']:
        raise ValueError('Decoded frame count mismatch')
    return frames, records, raw_hash


def diameter(centers):
    return max((float(np.linalg.norm(a-b)) for a, b in itertools.combinations(np.asarray(centers), 2)), default=0.)


def accepted(row):
    return (row['status'] == 'localized' and row['fit_inliers'] >= 12 and
            row['test_count'] >= 12 and row['test_positive_depth_fraction'] >= .95 and
            row['test_under_3px']/row['test_count'] >= .5 and
            row['test_reprojection_px']['median'] <= 3)


def motion_metrics(base, cameras):
    bc = np.array([c['center'] for c in base])
    baseline = diameter(bc)
    if baseline <= 1e-12:
        raise ValueError('Base training trajectory has no measurable baseline')
    rows = []
    for c in cameras:
        d = np.linalg.norm(bc-c['center'], axis=1)
        k = int(np.argmin(d))
        relative = np.array(c['R']) @ np.array(base[k]['R']).T
        rotation = float(np.degrees(np.arccos(np.clip((np.trace(relative)-1)/2, -1, 1))))
        rows.append({'image': c['image'], 'nearest_base_image': base[k]['image'],
                     'distance_arbitrary': float(d[k]), 'distance_over_base_diameter': float(d[k]/baseline),
                     'rotation_from_nearest_base_deg': rotation})
    return {'normalizer': 'maximum pairwise distance of training camera centers only',
            'base_diameter_arbitrary': baseline,
            'registered_diameter_arbitrary': diameter([c['center'] for c in cameras]),
            'registered_diameter_over_base': diameter([c['center'] for c in cameras])/baseline,
            'camera_offsets': rows}


def rotation_control(points, rows, cameras):
    """Fit rotation to fit observations with a shared center; never fit test pixels."""
    byid = {p['id']: p['xyz'] for p in points}
    byname = {c['image']: c for c in cameras}
    good = [r for r in rows if r['status'] == 'localized' and r['fit_inliers'] >= 12
            and r['fit_inliers']/r['fit_count'] >= .5]
    if not good:
        return {'status': 'no_accepted_poses'}
    center = np.median([byname[r['file']]['center'] for r in good], axis=0)
    results = []
    for row in good:
        cam = byname[row['file']]
        obs = row['correspondences']
        X = np.array([byid[o['point_id']] for o in obs])-center
        uv = np.array([o['xy'] for o in obs])
        fit = np.array([o['split'] == 'fit' for o in obs])
        K = np.array(cam['K'])
        def project(rv, xyz):
            q = xyz @ cv2.Rodrigues(rv)[0].T @ K.T
            z = np.where(np.abs(q[:, 2:]) < 1e-9, 1e-9, q[:, 2:])
            return q[:, :2]/z
        rv = cv2.Rodrigues(np.array(cam['R']))[0].ravel()
        opt = least_squares(lambda r: (project(r, X[fit])-uv[fit]).ravel(), rv,
                            loss='soft_l1', f_scale=2., max_nfev=100)
        err = np.linalg.norm(project(opt.x, X)-uv, axis=1)
        depth = (X @ cv2.Rodrigues(opt.x)[0].T)[:, 2]
        results.append({'image': row['file'], 'fit_optimization_success': bool(opt.success),
                        'test_reprojection_px': stats(err[~fit]),
                        'test_under_3px': int(np.sum((err[~fit] < 3) & (depth[~fit] > 0))),
                        'free_pose_test_reprojection_px': row['test_reprojection_px'],
                        'free_pose_test_under_3px': row['test_under_3px'],
                        'test_errors_px': err[~fit].tolist()})
    return {'status': 'completed', 'shared_center': center.tolist(),
            'method': 'Shared coordinate-median center from PnP with >=12 fit inliers and >=50% fit inlier ratio; no test-based selection. Optimize each rotation on fit pixels only, soft_l1 2px; evaluate identical untouched test pixels',
            'frames': results}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--base', type=Path, required=True)
    args = parser.parse_args()
    cv2.setNumThreads(2)
    cv2.setRNGSeed(42)
    start = time.monotonic()
    basefiles = [p for p in args.base.rglob('*') if p.is_file()]
    base_hashes = {str(p): sha256(p) for p in basefiles}
    base_report = json.loads((args.base/'report.json').read_text())
    out = ROOT/'data/world-reconstruction'/('register-80005041-'+time.strftime('%Y%m%dT%H%M%SZ', time.gmtime())+'-'+uuid.uuid4().hex[:8])
    out.mkdir(mode=0o700)
    report = {'private': True, 'base': str(args.base.resolve()), 'base_files_sha256': base_hashes,
              'script_sha256': sha256(Path(__file__)),
              'versions': {'pycolmap': pycolmap.__version__, 'opencv': cv2.__version__, 'numpy': np.__version__},
              'settings': {'cpu_threads': 2, 'seed': 42, 'new_points': 0, 'geometry_updates': False,
                           'base_descriptors': 'train.db only; accepted training point observations',
                           'fit_test': 'deterministic disjoint halves per frame; all test errors retained',
                           'acceptance': 'fit_inliers>=12; test_count>=12; test positive>=.95; test median<=3px; test under3px>=.5',
                           'sampling': 'All40 frames of both shots; alternative attempted because coarse80005041 sweep accepted only1frame at focal400',
                            'base_matching': base_report['settings'].get('matching', 'Not recorded; inspect base matching calibration before comparing focal runs'),
                           'limitations': 'Unknown common fixed focal, arbitrary scale; no mesh or independent synthesis; registration can fail under large appearance changes'}, 'clips': []}
    # pycolmap opens SQLite read-write even for reads; isolate its housekeeping writes.
    snapshot = out/'base-train-snapshot.db'
    shutil.copy2(args.base/'train.db', snapshot)
    tf = database_features(snapshot)
    print('OUTPUT', out, flush=True)
    for clip in ['80005041', '00140061']:
        frames, hashes, raw_hash = verified_clip(ROOT/'data/locations/navigation'/clip)
        folder = out/clip
        images = folder/'images'
        images.mkdir(parents=True)
        ids = list(range(len(frames)))
        samples = []
        for i in ids:
            path = images/f'{clip}-{i:03}.png'
            if not cv2.imwrite(str(path), cv2.cvtColor(frames[i], cv2.COLOR_RGB2BGR)):
                raise RuntimeError('PNG write failed')
            samples.append({'file': path.name, 'sourceFrame': i, 'sha256': sha256(path)})
        dbpath = folder/'features.db'
        extract(dbpath, images, [s['file'] for s in samples])
        features = database_features(dbpath)
        cr = {'clip': clip, 'verified_inputs': hashes, 'decoded_RGB_sha256': raw_hash,
              'sampled_frames': samples, 'runs': []}
        report['clips'].append(cr)
        for focal in [200, 280, 400]:
            dest = folder/f'focal-{focal}'
            dest.mkdir()
            bf = args.base/f'focal-{focal}'
            points = json.loads((bf/'points.json').read_text())
            basecams = [c for c in json.loads((bf/'cameras.json').read_text())['cameras'] if c['role'] == 'train']
            K = np.array(basecams[0]['K'])
            rows, cameras = localize(points, tf, features, K, samples)
            for c in cameras:
                c['role'] = 'second_shot_localization_only'
            oknames = {r['file'] for r in rows if accepted(r)}
            okcams = [c for c in cameras if c['image'] in oknames]
            motion = motion_metrics(basecams, okcams)
            control = rotation_control(points, rows, cameras)
            dump(dest/'registration.json', rows)
            dump(dest/'motion.json', motion)
            dump(dest/'rotation_control.json', control)
            export(dest, points, basecams+okcams)
            dump(dest/'all_candidate_cameras.json', cameras)
            rr = {'focal_px': focal, 'pnp_localized_frames': len(cameras), 'accepted_frames': len(okcams),
                  'frames': [{k: v for k, v in r.items() if k != 'correspondences'} | {'accepted': accepted(r)} for r in rows],
                  'motion': motion, 'rotation_control': {k: v for k, v in control.items() if k != 'frames'}}
            cr['runs'].append(rr)
            print(clip, focal, 'accepted', len(okcams), 'of', len(samples), 'diameter/base', motion['registered_diameter_over_base'], flush=True)
        for h in hashes:
            if sha256(Path(h['path'])) != h['sha256']:
                raise ValueError('Input changed during registration')
        dump(out/'report.json', report)
    report['base_files_unchanged'] = all(sha256(Path(p)) == h for p, h in base_hashes.items())
    report['clip_inputs_unchanged'] = True
    report['elapsed_seconds'] = time.monotonic()-start
    dump(out/'report.json', report)
    print('COMPLETE', out, flush=True)


if __name__ == '__main__':
    main()

#!/usr/bin/env python3
"""Private, CPU-only sparse SfM pilot. No surface or metric-scale inference."""
import argparse
import hashlib
import itertools
import json
from pathlib import Path
import shutil
import sys
import time
import uuid

import cv2
import numpy as np
import pycolmap


def sha256(path):
    h = hashlib.sha256()
    with open(path, 'rb') as f:
        for chunk in iter(lambda: f.read(1048576), b''):
            h.update(chunk)
    return h.hexdigest()


def dump(path, value):
    path.write_text(json.dumps(value, indent=2, allow_nan=False) + '\n')


def stats(values):
    v = np.asarray(values, dtype=float)
    return {'count': len(v), 'median': float(np.median(v)) if len(v) else None,
            'p90': float(np.percentile(v, 90)) if len(v) else None,
            'max': float(v.max()) if len(v) else None,
            'rmse': float(np.sqrt(np.mean(v*v))) if len(v) else None}


def split_samples(samples):
    held = [s for s in samples if 11 <= s['sourceFrame'] <= 15]
    if [s['sourceFrame'] for s in held] != list(range(11, 16)):
        raise ValueError('Expected contiguous source frames 11..15 for holdout')
    return [s for s in samples if s not in held], held


def verify(manifest_path):
    m = json.loads(manifest_path.read_text())
    records = []
    targets = [(Path(m['sourcePath']), m['source']['sourceSHA256'], 'source')]
    targets += [(manifest_path.parent / 'images' / s['file'], s['sha256'], 'selected_png')
                for s in m['samples']]
    targets += [(manifest_path.parent / 'original.smk', m['source']['sourceSHA256'], 'original_smk')]
    targets += [(manifest_path.parent / s['file'], s['sha256'], 'original')
                for s in m['outputs'] if s['file'].startswith('original.')]
    for path, expected, kind in targets:
        actual = sha256(path)
        if actual != expected:
            raise ValueError(f'Hash mismatch: {path}')
        records.append({'path': str(path), 'kind': kind, 'sha256': actual,
                        'bytes': path.stat().st_size, 'verified': True})
    return m, records


def extract(db, image_path, names):
    reader = pycolmap.ImageReaderOptions(camera_model='SIMPLE_PINHOLE',
                                         camera_params='280,160,120')
    opts = pycolmap.FeatureExtractionOptions(num_threads=2, use_gpu=False)
    opts.sift.max_num_features = 2500
    pycolmap.extract_features(db, image_path, names,
                             camera_mode=pycolmap.CameraMode.SINGLE,
                             reader_options=reader, extraction_options=opts,
                             device=pycolmap.Device.cpu)


def database_features(path):
    with pycolmap.Database.open(path) as db:
        return {im.name: (db.read_keypoints(im.image_id)[:, :2].astype(float),
                          db.read_descriptors(im.image_id).data.astype(np.float32))
                for im in db.read_all_images()}


def checked_points(rec):
    points, errors, angles, rejected = [], [], [], {'cheirality': 0, 'error': 0, 'parallax': 0}
    for pid, point in rec.points3D.items():
        obs, centers, es, depths = [], [], [], []
        for el in point.track.elements:
            im = rec.images[el.image_id]
            pose = im.cam_from_world()
            xyz = pose * point.xyz
            K = rec.cameras[im.camera_id].calibration_matrix()
            q = K @ xyz
            xy = im.points2D[el.point2D_idx].xy
            e = float(np.linalg.norm(q[:2] / q[2] - xy))
            centers.append(im.projection_center())
            es.append(e)
            depths.append(float(xyz[2]))
            obs.append({'image': im.name, 'keypoint': int(el.point2D_idx),
                        'xy': xy.tolist(), 'error_px': e, 'depth': float(xyz[2])})
        rays = np.asarray([point.xyz-c for c in centers])
        rays /= np.linalg.norm(rays, axis=1)[:, None]
        angle = max((float(np.degrees(np.arccos(np.clip(a @ b, -1, 1))))
                     for a, b in itertools.combinations(rays, 2)), default=0.)
        reason = ('cheirality' if min(depths, default=-1) <= 0 else
                  'error' if max(es, default=1e9) > 3 else 'parallax' if angle < 1 else None)
        if reason:
            rejected[reason] += 1
            continue
        points.append({'id': int(pid), 'xyz': point.xyz.tolist(),
                       'rgb': point.color.tolist(), 'observations': obs,
                       'max_parallax_deg': angle})
        errors.extend(es)
        angles.append(angle)
    return points, {'raw_points': len(rec.points3D), 'accepted_points': len(points),
                    'rejected': rejected, 'reprojection_px': stats(errors),
                    'max_track_parallax_deg': stats(angles),
                    'accepted_positive_depth_fraction': 1.0 if points else None}


def localize(points, train_features, held_features, K, held):
    bf = cv2.BFMatcher(cv2.NORM_L2)
    reports, cameras = [], []
    # Only observations of accepted training geometry enter the descriptor map.
    lookup = {}
    for p in points:
        for o in p['observations']:
            lookup.setdefault(o['image'], {})[o['keypoint']] = p['id']
    byid = {p['id']: p for p in points}
    for s in held:
        xy, desc = held_features[s['file']]
        candidates = []
        for name, index in lookup.items():
            _, td = train_features[name]
            keys = sorted(index)
            mapped = td[keys]
            if len(mapped) < 2 or len(desc) < 2:
                continue
            reverse = {m.queryIdx: m.trainIdx for m in bf.match(mapped, desc)}
            for pair in bf.knnMatch(desc, mapped, k=2):
                a, b = pair
                if a.distance < .75*b.distance and reverse[a.trainIdx] == a.queryIdx:
                    candidates.append((a.distance, a.queryIdx, index[keys[a.trainIdx]]))
        used_k, used_p, corr = set(), set(), []
        for distance, k, pid in sorted(candidates):
            if k not in used_k and pid not in used_p:
                corr.append((k, pid))
                used_k.add(k)
                used_p.add(pid)
        corr.sort()
        row = {'file': s['file'], 'sourceFrame': s['sourceFrame'], 'matches': len(corr)}
        reports.append(row)
        if len(corr) < 16:
            row['status'] = 'failed_insufficient_correspondences'
            continue
        X = np.array([byid[p]['xyz'] for k, p in corr], dtype=float)
        uv = np.array([xy[k] for k, p in corr], dtype=float)
        perm = np.random.default_rng(42+s['sourceFrame']).permutation(len(corr))
        fit, test = perm[:len(corr)//2], perm[len(corr)//2:]
        ok, rv, tv, inliers = cv2.solvePnPRansac(
            X[fit], uv[fit], K, None, iterationsCount=2000,
            reprojectionError=3., confidence=.999, flags=cv2.SOLVEPNP_EPNP)
        row.update(fit_count=len(fit), test_count=len(test))
        if not ok or inliers is None or len(inliers) < 6:
            row['status'] = 'failed_pnp'
            continue
        fi = fit[inliers.ravel()]
        rv, tv = cv2.solvePnPRefineLM(X[fi], uv[fi], K, None, rv, tv)
        R = cv2.Rodrigues(rv)[0]
        pred = cv2.projectPoints(X, rv, tv, K, None)[0].reshape(-1, 2)
        errors = np.linalg.norm(pred-uv, axis=1)
        positive = (X @ R.T + tv.ravel())[:, 2] > 0
        row.update(status='localized', fit_inliers=len(fi),
                   fit_reprojection_px=stats(errors[fit]), test_reprojection_px=stats(errors[test]),
                   test_under_2px=int(np.sum((errors[test] < 2) & positive[test])),
                   test_under_3px=int(np.sum((errors[test] < 3) & positive[test])),
                   test_positive_depth_fraction=float(positive[test].mean()))
        test_set = set(test.tolist())
        row['correspondences'] = [{'keypoint': k, 'point_id': p, 'xy': uv[i].tolist(),
                                  'split': 'test' if i in test_set else 'fit',
                                  'error_px': float(errors[i]), 'positive_depth': bool(positive[i])}
                                 for i, (k, p) in enumerate(corr)]
        cameras.append({'image': s['file'], 'role': 'heldout_localization_only',
                        'R': R.tolist(), 't': tv.ravel().tolist(), 'K': K.tolist(),
                        'center': (-R.T @ tv.ravel()).tolist()})
    return reports, cameras


def export(folder, points, cameras):
    with (folder/'points.ply').open('x') as f:
        f.write('ply\nformat ascii 1.0\nelement vertex %d\n' % len(points))
        f.write('property float x\nproperty float y\nproperty float z\n'
                'property uchar red\nproperty uchar green\nproperty uchar blue\nend_header\n')
        for p in points:
            f.write(' '.join(map(str, p['xyz']+p['rgb']))+'\n')
    dump(folder/'points.json', points)
    dump(folder/'cameras.json', {'convention': 'X_camera = R @ X_world + t; +z forward, +y down',
                                'scale': 'arbitrary, not metric', 'cameras': cameras})
    payload = json.dumps({'points': [p['xyz']+p['rgb'] for p in points],
                          'cameras': [c['center'] for c in cameras]})
    html = '''<!doctype html><meta charset="utf-8"><title>Private sparse SfM</title>
<style>body{margin:0;background:#151719;color:#eee;font:15px monospace}header{padding:12px}canvas{width:100vw;height:85vh;touch-action:none}</style>
<header>Sparse points only. Arbitrary scale, unknown focal, no surface. Drag to orbit; wheel to zoom. Cyan: camera centers.</header><canvas></canvas>
<script>const data=PAYLOAD,c=document.querySelector('canvas'),g=c.getContext('2d');
let yaw=0,pitch=0,zoom=1,drag=false,last;const ps=data.points;
const center=[0,1,2].map(k=>{let a=ps.map(p=>p[k]).sort((a,b)=>a-b);return a[Math.floor(a.length/2)]||0});
let ds=ps.map(p=>Math.hypot(...p.slice(0,3).map((v,k)=>v-center[k]))).sort((a,b)=>a-b),scale=ds[Math.floor(ds.length*.9)]||1;
function draw(){c.width=c.clientWidth*devicePixelRatio;c.height=c.clientHeight*devicePixelRatio;g.clearRect(0,0,c.width,c.height);
const items=ps.map(p=>[p,false]).concat(data.cameras.map(p=>[p,true])).map(([p,cam])=>{let [x,y,z]=p.slice(0,3).map((v,k)=>(v-center[k])/scale),a=x*Math.cos(yaw)+z*Math.sin(yaw),b=-x*Math.sin(yaw)+z*Math.cos(yaw),v=y*Math.cos(pitch)-b*Math.sin(pitch),d=y*Math.sin(pitch)+b*Math.cos(pitch);return {x:a,y:v,z:d,p,cam}}).sort((a,b)=>b.z-a.z);
for(const q of items){g.fillStyle=q.cam?'#00eeff':`rgb(${q.p.slice(3).join(',')})`;let r=q.cam?4:2;g.fillRect(c.width/2+q.x*c.height*.4*zoom,c.height/2+q.y*c.height*.4*zoom,r*devicePixelRatio,r*devicePixelRatio)}}
c.onpointerdown=e=>{drag=true;last=[e.clientX,e.clientY];c.setPointerCapture(e.pointerId)};c.onpointerup=()=>drag=false;c.onpointermove=e=>{if(drag){yaw+=(e.clientX-last[0])*.01;pitch+=(e.clientY-last[1])*.01;last=[e.clientX,e.clientY];draw()}};c.onwheel=e=>{e.preventDefault();zoom=Math.max(.05,Math.min(50,zoom*Math.exp(-e.deltaY*.001)));draw()};onresize=draw;draw();</script>'''
    (folder/'viewer.html').write_text(html.replace('PAYLOAD', payload))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--manifest', type=Path, default=Path(__file__).resolve().parents[1]/'data/locations/mushroom-approach/020c1001/manifest.json')
    args = parser.parse_args()
    cv2.setNumThreads(2)
    cv2.setRNGSeed(42)
    start = time.monotonic()
    m, hashes = verify(args.manifest)
    train, held = split_samples(m['samples'])
    root = Path(__file__).resolve().parents[1]/'data/world-reconstruction'
    root.mkdir(exist_ok=True)
    out = root/('020c1001-cpu-'+time.strftime('%Y%m%dT%H%M%SZ', time.gmtime())+'-'+uuid.uuid4().hex[:8])
    out.mkdir(mode=0o700)
    image_path = args.manifest.resolve().parent/'images'
    # Some pilot manifests keep samples in an images subdirectory.
    if not (image_path/train[0]['file']).exists():
        image_path = args.manifest.resolve().parent
    report = {'private': True, 'manifest': str(args.manifest.resolve()),
              'manifest_sha256': sha256(args.manifest), 'script_sha256': sha256(Path(__file__)),
              'verified_inputs': hashes, 'train_source_frames': [s['sourceFrame'] for s in train],
              'heldout_source_frames': [s['sourceFrame'] for s in held],
              'versions': {'pycolmap': pycolmap.__version__, 'opencv': cv2.__version__, 'numpy': np.__version__, 'python': sys.version},
              'settings': {'cpu_only': True, 'threads': 2, 'seed': 42, 'focal_sweep_px': [200, 280, 400],
                           'camera': 'fixed SIMPLE_PINHOLE, cx=160 cy=120; no distortion',
                            'accepted_max_reprojection_px': 3, 'accepted_min_parallax_deg': 1,
                            'matching': 'Independent matching and geometric verification after setting each fixed focal',
                           'holdout': 'No heldout features/matches in mapping or BA; deterministic half PnP fit, half test; all test errors retained',
                           'limitations': 'Unknown focal; arbitrary scale; sparse geometry, not mesh/surface; heldout localization is not independent view synthesis'}, 'runs': []}
    dump(out/'report.json', report)
    print('OUTPUT', out, flush=True)
    train_db = out/'train.db'
    extract(train_db, image_path, [s['file'] for s in train])
    matching = pycolmap.FeatureMatchingOptions(num_threads=2, use_gpu=False)
    matching.sift.max_ratio = .75
    held_db = out/'heldout.db'
    extract(held_db, image_path, [s['file'] for s in held])
    tf, hf = database_features(train_db), database_features(held_db)
    for focal in [200, 280, 400]:
        folder = out/f'focal-{focal}'
        folder.mkdir()
        dbpath = folder/'database.db'
        shutil.copy2(train_db, dbpath)
        with pycolmap.Database.open(dbpath) as db:
            for cam in db.read_all_cameras():
                cam.params = np.array([float(focal), 160., 120.])
                db.update_camera(cam)
        pycolmap.match_exhaustive(dbpath, matching_options=matching, device=pycolmap.Device.cpu)
        opts = pycolmap.IncrementalPipelineOptions()
        opts.num_threads = 2
        opts.random_seed = 42
        opts.multiple_models = False
        opts.min_model_size = 3
        opts.ba_refine_focal_length = False
        opts.ba_refine_extra_params = False
        opts.ba_use_gpu = False
        opts.mapper.abs_pose_refine_focal_length = False
        opts.mapper.abs_pose_refine_extra_params = False
        opts.mapper.init_min_num_inliers = 40
        opts.mapper.init_min_tri_angle = 2.
        opts.mapper.filter_max_reproj_error = 3.
        opts.mapper.filter_min_tri_angle = 1.
        opts.mapper.abs_pose_max_error = 3.
        opts.triangulation.min_angle = 1.
        row = {'focal_px': focal, 'options': str(opts)}
        report['runs'].append(row)
        try:
            models = pycolmap.incremental_mapping(dbpath, image_path, folder/'models', options=opts)
            if not models:
                row['status'] = 'failed_no_model'
            else:
                rec = max(models.values(), key=lambda r: r.num_reg_images())
                points, metrics = checked_points(rec)
                cameras = []
                for im in rec.images.values():
                    if not im.has_pose:
                        continue
                    pose = im.cam_from_world()
                    cameras.append({'image': im.name, 'role': 'train',
                                    'K': rec.cameras[im.camera_id].calibration_matrix().tolist(),
                                    'R': pose.rotation.matrix().tolist(), 't': pose.translation.tolist(),
                                    'center': im.projection_center().tolist()})
                K = np.array([[float(focal), 0, 160.], [0, float(focal), 120.], [0, 0, 1.]])
                holdout, hc = localize(points, tf, hf, K, held)
                export(folder, points, cameras+hc)
                dump(folder/'heldout.json', holdout)
                row.update(status='completed', registered_train_cameras=len(cameras),
                           unregistered_train_images=sorted(set(s['file'] for s in train)-set(c['image'] for c in cameras)),
                           metrics=metrics, heldout_summary=[{k: v for k, v in h.items() if k != 'correspondences'} for h in holdout])
        except Exception as exc:
            row.update(status='failed_exception', error=f'{type(exc).__name__}: {exc}')
        report['elapsed_seconds'] = time.monotonic()-start
        dump(out/'report.json', report)
        print(json.dumps({k: v for k, v in row.items() if k != 'options'}), flush=True)
    # Rehash after reconstruction to demonstrate that originals were not modified.
    _, final_hashes = verify(args.manifest)
    report['post_run_inputs_unchanged'] = hashes == final_hashes
    dump(out/'report.json', report)
    print('COMPLETE', out, flush=True)


if __name__ == '__main__':
    main()

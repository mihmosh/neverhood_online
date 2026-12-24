#!/usr/bin/env python3
"""Local-only native clip inspection and disjoint-feature dense-map localization."""
import argparse
import hashlib
import json
from pathlib import Path
import shutil
import subprocess
import time
import uuid

import cv2
import numpy as np
from scipy.optimize import least_squares

from world_neighborhood import original_source

ROOT = Path(__file__).resolve().parents[1]
BASE = ROOT / 'data/world-reconstruction/mapanything-train-20261024T084509Z-1525151'
CLIPS = ['04291000', '008c0451', '80005041', '00140061']


def sha(path):
    h = hashlib.sha256()
    with open(path, 'rb') as f:
        for block in iter(lambda: f.read(8 * 1024 * 1024), b''):
            h.update(block)
    return h.hexdigest()


def dump(path, data):
    path.write_text(json.dumps(data, indent=2, allow_nan=False))


def sheet(path, items, columns=5):
    canvas = np.full((((len(items)+columns-1)//columns)*266, columns*320, 3), 32, np.uint8)
    for i, (im, label) in enumerate(items):
        x, y = i % columns * 320, i // columns * 266
        canvas[y:y+240, x:x+320] = im
        cv2.putText(canvas, label, (x+5, y+257), cv2.FONT_HERSHEY_SIMPLEX, .45, (240, 240, 240), 1)
    assert cv2.imwrite(str(path), canvas)


def extract(out):
    report = {'clips': [], 'script_sha256': sha(__file__), 'base': str(BASE)}
    overview = []
    for clip in CLIPS:
        folder = ROOT / 'data/locations/navigation' / clip
        m = json.loads((folder/'manifest.json').read_text())
        ff = next(o for o in m['outputs'] if o['path'] == 'original.ffv1.mkv')
        checks = [(folder/'manifest.json', None), (folder/ff['path'], ff['sha256']),
                  (folder/m['original']['path'], m['original']['sha256']),
                  (original_source(folder, m['source']['originalPath']), m['source']['sha256'])]
        hashes = []
        for p, expected in checks:
            actual = sha(p)
            assert expected is None or actual == expected, str(p)
            hashes.append({'path': str(p.resolve()), 'sha256': actual})
        raw = subprocess.check_output(['ffmpeg', '-v', 'error', '-threads', '1', '-i', str(folder/ff['path']),
                                       '-an', '-f', 'rawvideo', '-pix_fmt', 'rgb24', '-threads', '1', '-'])
        rh = hashlib.sha256(raw).hexdigest()
        assert rh == m['validation']['losslessRGBSHA256']
        frames = np.frombuffer(raw, np.uint8).reshape(-1, 240, 320, 3)
        assert len(frames) == m['source']['frameCount']
        dest = out/clip
        dest.mkdir()
        records, items = [], []
        for i, rgb in enumerate(frames):
            p = dest/f'frame-{i:03}.png'
            bgr = cv2.cvtColor(rgb, cv2.COLOR_RGB2BGR)
            assert cv2.imwrite(str(p), bgr)
            records.append({'frame': i, 'path': str(p), 'sha256': sha(p),
                            'decoded_frame_rgb_sha256': hashlib.sha256(rgb.tobytes()).hexdigest()})
            items.append((bgr, f'{clip} frame {i}'))
        sheet(dest/'contact-all.jpg', items)
        overview.extend(items[i] for i in [0, len(frames)//2, len(frames)-1])
        report['clips'].append({'clip': clip, 'verified_inputs': hashes, 'decoded_rgb_sha256': rh,
                                'source_smk_sha256': m['source']['sha256'], 'frames': records})
        print('EXTRACTED', clip, len(frames), flush=True)
    sheet(out/'contact-overview.jpg', overview, 3)
    dump(out/'extraction.json', report)


def stats(x):
    return {'count': len(x), 'median': float(np.median(x)), 'p90': float(np.percentile(x, 90)),
            'rmse': float(np.sqrt(np.mean(np.square(x))))} if len(x) else {'count': 0}


def analyze(out):
    extraction = json.loads((out/'extraction.json').read_text())
    run = json.loads((BASE/'run.json').read_text())
    npz = BASE/'predictions.npz'
    assert sha(npz) == run['artifacts']['predictions.npz']['sha256']
    base_hashes = {str(p): sha(p) for p in BASE.iterdir() if p.is_file()}
    a = np.load(npz, allow_pickle=False)
    poses, Ks, depth = a['camera_poses'], a['intrinsics'], a['depth_z'][..., 0]
    masks = a['non_ambiguous_mask']
    centers = poses[:, :3, 3].astype(float)
    diameter = float(np.max(np.linalg.norm(centers[:, None]-centers[None, :], axis=2)))
    scale = np.diag([320/336, 240/252, 1.])
    K = scale @ np.median(Ks, axis=0)
    sift = cv2.SIFT_create(nfeatures=2500, contrastThreshold=.02)
    bf = cv2.BFMatcher()
    train = []
    for i, sample in enumerate(run['samples']):
        p = ROOT/'data/locations/mushroom-approach/020c1001/images'/sample['file']
        assert sha(p) == sample['sha256']
        im = cv2.imread(str(p))
        kp, des = sift.detectAndCompute(cv2.cvtColor(im, cv2.COLOR_BGR2GRAY), None)
        train.append((kp, des, im))
    sheet(out/'training-contact.jpg', [(train[i][2], f'train {i} source {int(a["source_frames"][i])}')
                                      for i in range(20)])
    result = {'base': str(BASE), 'base_sha256': base_hashes, 'script_sha256': sha(__file__),
              'K_native': K.tolist(), 'train_centers': centers.tolist(), 'train_diameter': diameter,
              'method': 'Native SIFT ratio .75 and mutual best per train; best descriptor per query across all20 train. Dense bilinear Z backprojection with per-view pinhole K and camera-to-world pose. Query location groups split hash modulo3 test, rest fit. PnP RANSAC/refinement fit only. All matched test residuals retained, no test RANSAC/filtering.',
              'limits': 'Conditional on predicted geometry and fixed median predicted focal; not independent ground-truth pose. Repetitive clay features and narrow overlap can cause false poses. Camera distance arbitrary scale normalized by20train diameter. Test feature IDs and rounded pixel-location groups disjoint; correlated surfaces remain.',
              'versions': {'opencv': cv2.__version__, 'numpy': np.__version__}, 'frames': []}
    for clip in extraction['clips']:
        if clip.get('reuse_registration'):
            rows = json.loads(Path(clip['reuse_registration']['path']).read_text())
            assert sha(clip['reuse_registration']['path']) == clip['reuse_registration']['sha256']
            result['frames'].extend(rows)
            dump(out/clip['clip']/'registration.json', rows)
            print('REUSED', clip['clip'], len(rows), flush=True)
            continue
        rows = []
        for frame in clip['frames']:
            im = cv2.imread(frame['path'])
            kp, des = sift.detectAndCompute(cv2.cvtColor(im, cv2.COLOR_BGR2GRAY), None)
            best = {}
            if des is not None:
                for i, (tk, td, _) in enumerate(train):
                    if td is None:
                        continue
                    reverse = {m.queryIdx: m.trainIdx for m in bf.match(td, des)}
                    for pair in bf.knnMatch(des, td, k=2):
                        if len(pair) != 2:
                            continue
                        m, n = pair
                        if m.distance >= .75*n.distance or reverse[m.trainIdx] != m.queryIdx:
                            continue
                        if m.queryIdx in best and best[m.queryIdx][0] <= m.distance:
                            continue
                        # Same source-to-processed no-crop coordinate transform as training runner.
                        uv = np.array(tk[m.trainIdx].pt)*[336/320, 252/240]
                        x, y = uv
                        z = float(cv2.getRectSubPix(depth[i], (1, 1), (float(x), float(y)))[0, 0])
                        mask = masks[i, min(251, round(y)), min(335, round(x))]
                        if not mask or z <= 0 or not np.isfinite(z):
                            continue
                        cam = np.linalg.solve(Ks[i], np.r_[uv, 1.])*z
                        world = poses[i, :3, :3] @ cam + poses[i, :3, 3]
                        best[m.queryIdx] = (m.distance, world, i, m.trainIdx, tk[m.trainIdx].pt)
            ids = np.array(sorted(best), dtype=int)
            X = np.array([best[j][1] for j in ids], float).reshape(-1, 3)
            uv = np.array([kp[j].pt for j in ids], float).reshape(-1, 2)
            groups = [f'{round(x)}:{round(y)}' for x, y in uv]
            test = np.array([int(hashlib.sha256(g.encode()).hexdigest()[:8], 16) % 3 == 0 for g in groups], bool)
            fit = ~test
            row = {'clip': clip['clip'], **frame, 'feature_ids': ids.tolist(), 'location_groups': groups,
                   'fit_ids': ids[fit].tolist(), 'test_ids': ids[test].tolist(), 'points_world': X.tolist(),
                   'pixels_native': uv.tolist(), 'train_views': [best[j][2] for j in ids],
                   'train_feature_ids': [best[j][3] for j in ids],
                   'train_pixels': [best[j][4] for j in ids], 'fit_count': int(fit.sum()),
                   'test_count': int(test.sum()), 'localized': False, 'quality_pass': False}
            if fit.sum() >= 8:
                cv2.setRNGSeed(20261024)
                ok, rv, tv, inliers = cv2.solvePnPRansac(X[fit], uv[fit], K, None, iterationsCount=3000,
                    reprojectionError=3., confidence=.999, flags=cv2.SOLVEPNP_EPNP)
                if ok and inliers is not None and len(inliers) >= 6:
                    ii = inliers.ravel()
                    rv, tv = cv2.solvePnPRefineLM(X[fit][ii], uv[fit][ii], K, None, rv, tv)
                    R = cv2.Rodrigues(rv)[0]
                    center = -R.T @ tv.ravel()
                    proj = cv2.projectPoints(X, rv, tv, K, None)[0].reshape(-1, 2)
                    err = np.linalg.norm(proj-uv, axis=1)
                    z = (X @ R.T + tv.ravel())[:, 2]
                    nearest = int(np.argmin(np.linalg.norm(centers-center, axis=1)))
                    rel = R @ poses[nearest, :3, :3]
                    angle = float(np.degrees(np.arccos(np.clip((np.trace(rel)-1)/2, -1, 1))))
                    good = test & (err < 3) & (z > 0)
                    hull = float(cv2.contourArea(cv2.convexHull(uv[good].astype('float32')))/(320*240)) if good.sum() >= 3 else 0.
                    row.update(localized=True, fit_inliers=len(ii), fit_inlier_feature_ids=ids[fit][ii].tolist(),
                               R=R.tolist(), t=tv.ravel().tolist(), center=center.tolist(),
                               errors_native=err.tolist(), test_errors_native=err[test].tolist(), test_depths=z[test].tolist(),
                               test_stats=stats(err[test]), test_under3_fraction=float(np.mean(err[test] < 3)) if test.any() else 0.,
                               test_positive_fraction=float(np.mean(z[test] > 0)) if test.any() else 0.,
                               test_good_hull_image_fraction=hull, nearest_train_index=nearest,
                               nearest_train_distance_over_diameter=float(np.linalg.norm(centers[nearest]-center)/diameter),
                               nearest_train_rotation_deg=angle)
                    # Fit rotation only at the nearest training center as a translation control.
                    shifted = X-centers[nearest]
                    def residual(r):
                        return (cv2.projectPoints(shifted[fit][ii], r, np.zeros(3), K, None)[0].reshape(-1, 2)-uv[fit][ii]).ravel()
                    opt = least_squares(residual, rv.ravel(), loss='soft_l1', f_scale=2., max_nfev=100)
                    cp = cv2.projectPoints(shifted, opt.x, np.zeros(3), K, None)[0].reshape(-1, 2)
                    ce = np.linalg.norm(cp-uv, axis=1)
                    row['fixed_nearest_train_center_control'] = {'center_index': nearest, 'test_errors_native': ce[test].tolist(), 'test_stats': stats(ce[test])}
                    row['quality_pass'] = bool(len(ii) >= 15 and len(ii)/fit.sum() >= .5 and test.sum() >= 12 and
                        np.median(err[test]) <= 3 and np.mean(err[test] < 3) >= .6 and np.mean(z[test] > 0) >= .95 and hull >= .04)
                    # Native match montage retains both good and bad test matches.
                    j = int(np.bincount([best[k][2] for k in ids]).argmax())
                    montage = np.hstack([train[j][2], im])
                    for k, feature in enumerate(ids):
                        if best[feature][2] != j:
                            continue
                        p1 = tuple(round(v) for v in best[feature][4])
                        p2 = tuple(round(v) for v in uv[k]+[320, 0])
                        color = (0, 230, 0) if test[k] and err[k] < 3 else ((0, 0, 255) if test[k] else (255, 170, 0))
                        cv2.line(montage, p1, p2, color, 1)
                    cv2.imwrite(str(out/clip['clip']/f'matches-{frame["frame"]:03}.jpg'), montage)
            rows.append(row)
        dump(out/clip['clip']/'registration.json', rows)
        result['frames'].extend(rows)
        print('REGISTERED', clip['clip'], 'localized', sum(r['localized'] for r in rows), 'quality', sum(r['quality_pass'] for r in rows), flush=True)
    result['base_unchanged'] = all(sha(p) == h for p, h in base_hashes.items())
    result['clip_inputs_unchanged'] = all(sha(h['path']) == h['sha256'] for c in extraction['clips'] for h in c['verified_inputs'])
    dump(out/'registration.json', result)
    summary = [{k: r[k] for k in ['clip', 'frame', 'path', 'fit_count', 'test_count', 'localized', 'quality_pass',
               'fit_inliers', 'test_stats', 'test_under3_fraction', 'test_good_hull_image_fraction',
               'nearest_train_distance_over_diameter', 'nearest_train_rotation_deg'] if k in r} for r in result['frames']]
    dump(out/'summary.json', summary)
    print(json.dumps([r for r in summary if r['quality_pass']], indent=2), flush=True)


def extract_neighborhood(inventory_path):
    inventory = json.loads(inventory_path.read_text())
    resources = [dict(v, kind='movement') for v in inventory['videos'] if v['nearby']]
    resources += [dict(v, kind='held') for v in inventory['heldNavigationVideos'] if v['nearby']]
    assert len(resources) == 57 and len({v['resourceHash'] for v in resources}) == 57
    ordinals = {h: i for i, h in enumerate(sorted(v['resourceHash'] for v in resources))}
    priority = ['10184105', '80020061', '00800861', '02080181', '84182101', '020020c1']
    resources.sort(key=lambda v: (priority.index(v['resourceHash']) if v['resourceHash'] in priority else 100, v['resourceHash']))
    out = ROOT/'data/world-reconstruction'/('extra-views-neighborhood-'+time.strftime('%Y%m%dT%H%M%SZ', time.gmtime())+'-'+uuid.uuid4().hex[:8])
    out.mkdir(mode=0o700)
    print('NEIGHBORHOOD_OUTPUT', out, flush=True)
    previous = ROOT/'data/world-reconstruction/extra-views-20261024T090209Z-e2d11c0b'
    old = json.loads((previous/'extraction.json').read_text())
    clips, overview = [], []
    for video in resources:
        clip = video['resourceHash']
        folder = out/clip
        folder.mkdir()
        verified = video.get('verifiedMedia') or [{'path': video['sourcePath'], 'sha256': video['sourceSHA256']}]
        if video.get('manifestPath'):
            verified = verified + [{'path': video['manifestPath'], 'sha256': video['manifestSHA256']}]
        assert all(sha(h['path']) == h['sha256'] for h in verified)
        conditions = {r['condition'] for r in video['references']}
        mismatch = all(c == 'V_CREATURE_ANGRY != 0' for c in conditions)
        record = {'clip': clip, 'kind': video['kind'], 'inventory_ordinal': ordinals[clip],
                  'references': video['references'], 'state_mismatch': mismatch,
                  'visual_mushroom_overlap_inventory': video['visualMushroomOverlap'],
                  'verified_inputs': verified, 'source_smk_sha256': video['sourceSHA256']}
        if clip in CLIPS:
            original = next(c for c in old['clips'] if c['clip'] == clip)
            record.update(frames=original['frames'], decoded_rgb_sha256=original['decoded_rgb_sha256'],
                          decoded_frame_count=len(original['frames']),
                          reuse_registration={'path': str(previous/clip/'registration.json'),
                                              'sha256': sha(previous/clip/'registration.json')})
            for i in [0, len(original['frames'])//2, len(original['frames'])-1]:
                overview.append((cv2.imread(original['frames'][i]['path']), f'{clip}:{i} reused'))
            clips.append(record)
            print('EXTRACT_REUSE', clip, flush=True)
            continue
        source = video.get('ffv1Path') or video['sourcePath']
        raw = subprocess.check_output(['ffmpeg', '-v', 'error', '-threads', '1', '-i', source,
            '-an', '-f', 'rawvideo', '-pix_fmt', 'rgb24', '-threads', '1', '-'])
        frames = np.frombuffer(raw, np.uint8).reshape(-1, 240, 320, 3)
        assert len(frames) == video['frameCount']
        raw_hash = hashlib.sha256(raw).hexdigest()
        if video.get('manifestPath'):
            vm = json.loads(Path(video['manifestPath']).read_text())
            expected = vm.get('validation', {}).get('losslessRGBSHA256')
            assert expected is None or raw_hash == expected
        scenes = {r['scene'] for r in video['references']}
        sample_count = 17 if video['visualMushroomOverlap'] or 2 in scenes or 6 in scenes else 7
        indices = sorted(set([0, len(frames)//2, len(frames)-1] + np.linspace(0, len(frames)-1, min(sample_count, len(frames))).round().astype(int).tolist()))
        if clip == '020c1001':
            indices = [i for i in indices if not 11 <= i <= 15]
        records, items, seen = [], [], set()
        for i in indices:
            rgb = frames[i]
            rgb_hash = hashlib.sha256(rgb.tobytes()).hexdigest()
            if rgb_hash in seen:
                continue
            seen.add(rgb_hash)
            p = folder/f'frame-{i:03}.png'
            bgr = cv2.cvtColor(rgb, cv2.COLOR_RGB2BGR)
            assert cv2.imwrite(str(p), bgr)
            records.append({'frame': i, 'path': str(p), 'sha256': sha(p), 'decoded_frame_rgb_sha256': rgb_hash,
                            'sharpness_laplacian_variance': float(cv2.Laplacian(cv2.cvtColor(bgr, cv2.COLOR_BGR2GRAY), cv2.CV_64F).var())})
            items.append((bgr, f'{clip}:{i} '+('ANGRY' if mismatch else video['kind'])))
        sheet(folder/'contact-sampled.jpg', items)
        record.update(frames=records, decoded_rgb_sha256=raw_hash, decoded_frame_count=len(frames),
                      exact_rgb_duplicates_removed=len(indices)-len(records))
        clips.append(record)
        overview.extend(items[j] for j in sorted(set([0, len(items)//2, len(items)-1])))
        print('EXTRACTED_NEIGHBOR', clip, video['kind'], len(frames), 'sampled', len(records), 'state_mismatch', mismatch, flush=True)
    for start in range(0, len(overview), 30):
        sheet(out/f'contact-neighborhood-{start//30:02}.jpg', overview[start:start+30], 3)
    excluded = {'boundary': [v for v in inventory['videos']+inventory['heldNavigationVideos'] if not v['nearby']],
                'cutscene_state': inventory['cutscenes']}
    dump(out/'excluded-resources.json', excluded)
    report = {'inventory': {'path': str(inventory_path), 'sha256': sha(inventory_path)},
              'clips': clips, 'script_sha256': sha(__file__),
              'sampling': 'Full native decode; sampled first/mid/last plus evenly spaced17 for known mushroom/scene2/6,7 elsewhere; exact RGB duplicate frames removed. Previous4clips reuse full-frame immutable extraction and registration.',
              'all_source_inputs_unchanged': all(sha(h['path']) == h['sha256'] for c in clips for h in c['verified_inputs'])}
    assert report['all_source_inputs_unchanged']
    dump(out/'extraction.json', report)
    print('NEIGHBORHOOD_EXTRACT_COMPLETE', out, flush=True)
    return out


def finalize(out):
    result = json.loads((out/'registration.json').read_text())
    extraction = json.loads((out/'extraction.json').read_text())
    centers = np.array(result['train_centers'])
    diameter = result['train_diameter']
    axis = np.linalg.svd(centers-centers.mean(0), full_matrices=False)[2][0]
    K = np.array(result['K_native'])
    chosen = [('04291000', 29), ('04291000', 33), ('008c0451', 24), ('008c0451', 27)]
    destination = out/'selected'
    destination.mkdir(exist_ok=True)
    # Independent serialized-artifact reprojection audit, including failed test observations.
    audited = 0
    for r in result['frames']:
        assert not set(r['fit_ids']) & set(r['test_ids'])
        ids = np.array(r['feature_ids'])
        test = np.isin(ids, r['test_ids'])
        fit_groups = {g for g, t in zip(r['location_groups'], test) if not t}
        test_groups = {g for g, t in zip(r['location_groups'], test) if t}
        assert not fit_groups & test_groups
        if not r['localized']:
            continue
        X, uv = np.array(r['points_world']), np.array(r['pixels_native'])
        R, t = np.array(r['R']), np.array(r['t'])
        q = (X @ R.T + t) @ K.T
        errors = np.linalg.norm(q[:, :2]/q[:, 2:]-uv, axis=1)
        np.testing.assert_allclose(errors, r['errors_native'], atol=1e-8)
        np.testing.assert_allclose(errors[test], r['test_errors_native'], atol=1e-8)
        np.testing.assert_allclose(-R.T @ t, r['center'], atol=1e-8)
        audited += 1
    records, images, manifest_samples = [], [], []
    for order, (clip, frame) in enumerate(chosen):
        r = next(r for r in result['frames'] if r['clip'] == clip and r['frame'] == frame)
        assert r['quality_pass']
        original = Path(r['path'])
        filename = f'{clip}-frame-{frame:03}.png'
        target = destination/filename
        # Lossless native PNG re-encoding, then exact file and RGB verification.
        im = cv2.imread(str(original))
        assert cv2.imwrite(str(target), im)
        assert sha(target) == r['sha256']
        images.append((im, f'{clip} frame{frame} testmed {r["test_stats"]["median"]:.2f}px'))
        nearest = r['nearest_train_index']
        delta = np.array(r['center'])-centers[nearest]
        axial = float(delta @ axis)
        lateral = float(np.linalg.norm(delta-axial*axis))
        rec = {k: r[k] for k in ['clip', 'frame', 'sha256', 'decoded_frame_rgb_sha256', 'fit_count', 'test_count',
               'fit_inliers', 'test_stats', 'test_under3_fraction', 'test_positive_fraction',
               'test_good_hull_image_fraction', 'nearest_train_index', 'nearest_train_distance_over_diameter',
               'nearest_train_rotation_deg', 'center', 'R', 't', 'fixed_nearest_train_center_control']}
        rec.update(path=str(target), axial_offset_over_train_diameter=axial/diameter,
                   lateral_offset_over_train_diameter=lateral/diameter)
        # Fit-only bootstrap probes correspondence/pose stability, never selects a pose on test errors.
        X, uv = np.array(r['points_world']), np.array(r['pixels_native'])
        ids = np.array(r['feature_ids'])
        fit = ~np.isin(ids, r['test_ids'])
        test = ~fit
        rng = np.random.default_rng(20261024)
        boot = []
        for _ in range(24):
            indices = rng.choice(np.flatnonzero(fit), int(fit.sum()), replace=True)
            cv2.setRNGSeed(20261024)
            ok, rv, tv, ii = cv2.solvePnPRansac(X[indices], uv[indices], K, None,
                iterationsCount=1000, reprojectionError=3., confidence=.999, flags=cv2.SOLVEPNP_EPNP)
            if not ok or ii is None or len(ii) < 10:
                continue
            rv, tv = cv2.solvePnPRefineLM(X[indices][ii.ravel()], uv[indices][ii.ravel()], K, None, rv, tv)
            c = -cv2.Rodrigues(rv)[0].T @ tv.ravel()
            boot.append(c)
        distances = np.linalg.norm(np.array(boot)-r['center'], axis=1)/diameter
        rec['fit_bootstrap'] = {'attempts': 24, 'successes': len(boot),
                                'center_displacement_over_train_diameter': stats(distances)}
        rec['focal_sensitivity'] = []
        for factor in [.95, 1.05]:
            kk = K.copy()
            kk[0, 0] *= factor
            kk[1, 1] *= factor
            cv2.setRNGSeed(20261024)
            ok, rv, tv, ii = cv2.solvePnPRansac(X[fit], uv[fit], kk, None, iterationsCount=2000,
                reprojectionError=3., confidence=.999, flags=cv2.SOLVEPNP_EPNP)
            if not ok or ii is None:
                rec['focal_sensitivity'].append({'focal_factor': factor, 'localized': False})
                continue
            rv, tv = cv2.solvePnPRefineLM(X[fit][ii.ravel()], uv[fit][ii.ravel()], kk, None, rv, tv)
            c = -cv2.Rodrigues(rv)[0].T @ tv.ravel()
            projected = cv2.projectPoints(X[test], rv, tv, kk, None)[0].reshape(-1, 2)
            rec['focal_sensitivity'].append({'focal_factor': factor, 'localized': True,
                'center_displacement_over_train_diameter': float(np.linalg.norm(c-r['center'])/diameter),
                'test_stats': stats(np.linalg.norm(projected-uv[test], axis=1))})
        records.append(rec)
        manifest_samples.append({'file': filename, 'sourceFrame': 100000+order,
                                 'sourceClipHash': clip, 'sourceVideoFrame': frame, 'sha256': sha(target)})
    sheet(destination/'contact-selected.jpg', images, 2)
    clip_summary = []
    for c in extraction['clips']:
        rows = [r for r in result['frames'] if r['clip'] == c['clip']]
        localized = [r for r in rows if r['localized']]
        best = min(localized, key=lambda r: r['test_stats'].get('median', 1e9)) if localized else None
        clip_summary.append({'clip': c['clip'], 'source_smk_sha256': c['source_smk_sha256'],
            'ffv1_sha256': next(h['sha256'] for h in c['verified_inputs'] if h['path'].endswith('.ffv1.mkv')),
            'frames': len(rows), 'localized': len(localized), 'quality_pass': sum(r['quality_pass'] for r in rows),
            'lowest_median_frame': {k: best[k] for k in ['frame', 'fit_count', 'test_count', 'fit_inliers', 'test_stats', 'test_under3_fraction', 'quality_pass']} if best else None})
    report = {'selected': records, 'clips': clip_summary, 'script_sha256': sha(__file__),
        'independent_serialized_reprojection_audit_frames': audited,
        'base_unchanged': all(sha(p) == h for p, h in result['base_sha256'].items()),
        'all_source_inputs_unchanged': all(sha(h['path']) == h['sha256'] for c in extraction['clips'] for h in c['verified_inputs']),
        'train_diameter_arbitrary': diameter, 'training_trajectory_principal_axis': axis.tolist(),
        'selection': 'Manual visual verification plus provisional disjoint-test localization gate. Two distinct times per two better clips, NOT four demonstrated independent baselines. Test-based shortlist is exploratory, not a fresh final benchmark.',
        'visual_findings': {'04291000': 'Distant wider view; same mushroom, lobed wall, dark-green rock band, floor/shadow; more courtyard/ground and red building earlier. Main useful backward extension, not backside orbit.',
                            '008c0451': 'Red building and adjacent tan wall sweep into mushroom. Late frames strongly overlap training start; mostly orientation change, little additional position baseline.',
                            '80005041': 'Sweep past arch and boulder to close mushroom, with more wall at right before endpoint. No frame passed localization gate; do not insert poses as trusted.',
                            '00140061': 'Sweep through red building and left wall to close mushroom. No frame passed gate; close endpoint resembles training end.'},
        'conclusion': 'Real added observations extend observed courtyard/FOV and depth range, especially04291000. No demonstrated large sideways mushroom/background baseline or guarantee of filling15deg disocclusion. Common fixed candidate intrinsics are assumed; broad outlier tails retained. Joint inference should estimate poses anew, not treat these PnP poses as ground truth.'}
    dump(out/'selection.json', report)
    dump(destination/'extra-samples.json', {'samples': manifest_samples,
         'originals': [{'path': h['path'], 'sha256': h['sha256']} for c in extraction['clips']
                       if c['clip'] in {'04291000', '008c0451'} for h in c['verified_inputs'] if h['path'].endswith('.ffv1.mkv')]})
    print(json.dumps(report, indent=2))


def prepare_joint(extra):
    from world_mapanything import select_samples
    primary = ROOT/'data/locations/mushroom-approach/020c1001'
    primary_manifest = primary/'manifest.json'
    m = json.loads(primary_manifest.read_text())
    extras = json.loads((extra/'selected/extra-samples.json').read_text())
    assert len(m['samples']) == 25 and len(extras['samples']) == 4
    ffv1 = next(o for o in m['outputs'] if o['file'] == 'original.ffv1.mkv')
    originals = [
        {'path': str(Path(m['sourcePath']).resolve()), 'sha256': m['source']['sourceSHA256']},
        {'path': str(primary/'original.smk'), 'sha256': m['source']['sourceSHA256']},
        {'path': str(primary/ffv1['file']), 'sha256': ffv1['sha256']},
        *extras['originals']]
    assert all(sha(o['path']) == o['sha256'] for o in originals)
    out = ROOT/'data/world-reconstruction'/('joint-pilot-'+time.strftime('%Y%m%dT%H%M%SZ', time.gmtime())+'-'+uuid.uuid4().hex[:8])
    images = out/'images'
    images.mkdir(parents=True, mode=0o700)
    print('JOINT_PILOT', out, flush=True)
    samples, montage, source_images = [], [], []
    for sample in m['samples'] + extras['samples']:
        is_extra = sample['sourceFrame'] >= 100000
        source = (extra/'selected' if is_extra else primary/'images')/sample['file']
        assert sha(source) == sample['sha256'], str(source)
        target = images/sample['file']
        shutil.copy2(source, target)
        assert sha(target) == sample['sha256']
        im = cv2.imread(str(target))
        assert im is not None and im.shape == (240, 320, 3)
        s = dict(sample)
        if not is_extra:
            s.update(sourceClipHash='020c1001', sourceVideoFrame=sample['sourceFrame'])
        samples.append(s)
        source_images.append({'path': str(source), 'sha256': sample['sha256']})
        role = 'HELDOUT' if 11 <= s['sourceFrame'] <= 15 else 'train'
        montage.append((im, f'{s["sourceClipHash"]}:{s["sourceVideoFrame"]} {role}'))
    manifest = {'private': True, 'native_wh': [320, 240], 'samples': samples, 'originals': originals,
                'primary_manifest': {'path': str(primary_manifest), 'sha256': sha(primary_manifest)},
                'extra_selection': {'path': str(extra/'selection.json'), 'sha256': sha(extra/'selection.json')},
                'scope': 'Stage1 only: original25 primary samples plus4 visually verified overlapping native observations. Not all nearby videos; no inferred stitched scene or trusted extra poses.'}
    train, heldout = select_samples(manifest, 'train')
    assert len(samples) == 29 and len(train) == 24 and len(heldout) == 5
    assert sorted(s['sourceFrame'] for s in heldout) == [11, 12, 13, 14, 15]
    assert [s['sourceFrame'] for s in samples if s['sourceFrame'] >= 100000] == list(range(100000, 100004))
    dump(out/'manifest.json', manifest)
    sheet(out/'contact-montage.jpg', montage, 5)
    selection = json.loads((extra/'selection.json').read_text())
    dump(out/'coverage-registration.json', {
        'clips': selection['clips'], 'selected': selection['selected'],
        'conclusion': selection['conclusion'], 'visual_findings': selection['visual_findings'],
        'full_registration': {'path': str(extra/'registration.json'), 'sha256': sha(extra/'registration.json')},
        'limits': 'Existing disjoint-feature registration analysis only; no new joint reconstruction, no measured scene-area coverage, no complete nearby-clip inventory.'})
    unchanged = all(sha(o['path']) == o['sha256'] for o in originals + source_images)
    assert unchanged
    report = {'dataset': str(out), 'manifest_sha256': sha(out/'manifest.json'), 'samples': len(samples),
              'train': len(train), 'heldout': len(heldout), 'heldout_source_frames': [s['sourceFrame'] for s in heldout],
              'all_29_png_hashes_verified': all(sha(images/s['file']) == s['sha256'] for s in samples),
              'all_images_native_wh': [320, 240], 'originals_verified_before_after': unchanged,
              'source_images_unchanged': unchanged, 'script_sha256': sha(__file__),
              'contact_montage': str(out/'contact-montage.jpg'), 'inference_started': False}
    dump(out/'validation.json', report)
    print(json.dumps(report, indent=2), flush=True)


def prepare_batches(extra):
    from world_mapanything import select_samples
    extraction = json.loads((extra/'extraction.json').read_text())
    registration = json.loads((extra/'registration.json').read_text())
    primary = ROOT/'data/locations/mushroom-approach/020c1001'
    pm = json.loads((primary/'manifest.json').read_text())
    anchor_ids = [0, 3, 6, 9, 10, 16, 18, 21, 24, 26]
    anchors = [s for s in pm['samples'] if s['sourceFrame'] in anchor_ids or 11 <= s['sourceFrame'] <= 15]
    assert len(anchors) == 15
    clips = {c['clip']: c for c in extraction['clips']}
    rows = registration['frames']
    priorities = ['10184105', '02080181', '84182101', '10190501', '04080141', '010c0451',
                  '400c8051', '400e0051', '041c00c1', '04291000', '008c0451']
    selected, provisional = [], []
    for clip in sorted(clips, key=lambda c: priorities.index(c) if c in priorities else 100):
        c = clips[clip]
        if c['state_mismatch'] or clip == '020c1001':
            continue
        good = sorted([r for r in rows if r['clip'] == clip and r['quality_pass']], key=lambda r: r['frame'])
        count = 6 if clip == '10184105' else (1 if c['kind'] == 'held' else 2)
        if good:
            indices = sorted(set(np.linspace(0, len(good)-1, min(count, len(good))).round().astype(int).tolist()))
            selected.extend(dict(good[i], selection_grade='direct_disjoint_test_gate') for i in indices)
        elif c['visual_mushroom_overlap_inventory']:
            weak = sorted([r for r in rows if r['clip'] == clip and r['localized'] and r['fit_inliers'] >= 15
                           and r['test_count'] >= 12 and r['test_stats']['median'] <= 8
                           and r['test_under3_fraction'] >= .3], key=lambda r: r['frame'])
            n = 1 if c['kind'] == 'held' else 2
            indices = sorted(set(np.linspace(0, len(weak)-1, min(n, len(weak))).round().astype(int).tolist())) if weak else []
            provisional.extend(dict(weak[i], selection_grade='visually_same_static_scene_but_strict_pose_gate_failed') for i in indices)
    groups = [('strong', selected[i:i+16]) for i in range(0, len(selected), 16)]
    groups += [('provisional', provisional[i:i+16]) for i in range(0, len(provisional), 16)]
    primary_ff = next(s for s in pm['outputs'] if s['file'] == 'original.ffv1.mkv')
    primary_originals = [{'path': pm['sourcePath'], 'sha256': pm['source']['sourceSHA256']},
        {'path': str(primary/'original.smk'), 'sha256': pm['source']['sourceSHA256']},
        {'path': str(primary/'original.ffv1.mkv'), 'sha256': primary_ff['sha256']}]
    reports = []
    for batch_index, (grade, group) in enumerate(groups):
        out = ROOT/'data/world-reconstruction'/('joint-pilot-stage2-'+time.strftime('%Y%m%dT%H%M%SZ', time.gmtime())+f'-{grade}-{batch_index:02}-'+uuid.uuid4().hex[:8])
        images = out/'images'
        images.mkdir(parents=True, mode=0o700)
        originals = {o['path']: o for o in primary_originals}
        for r in group:
            for o in clips[r['clip']]['verified_inputs']:
                if not o['path'].endswith('.json'):
                    originals[o['path']] = o
        assert all(sha(o['path']) == o['sha256'] for o in originals.values())
        samples, items, source_images = [], [], []
        for sample in anchors:
            source = primary/'images'/sample['file']
            assert sha(source) == sample['sha256']
            shutil.copy2(source, images/sample['file'])
            s = dict(sample, sourceClipHash='020c1001', sourceVideoFrame=sample['sourceFrame'])
            samples.append(s)
            source_images.append({'path': str(source), 'sha256': sample['sha256']})
            role = 'HELDOUT' if 11 <= s['sourceFrame'] <= 15 else 'ANCHOR'
            items.append((cv2.imread(str(source)), f'020c1001:{s["sourceFrame"]} {role}'))
        for r in group:
            c = clips[r['clip']]
            filename = f'{r["clip"]}-frame-{r["frame"]:03}.png'
            source = Path(r['path'])
            assert sha(source) == r['sha256']
            shutil.copy2(source, images/filename)
            samples.append({'file': filename, 'sourceFrame': 100000+(c['inventory_ordinal']+1)*1000+r['frame'],
                'sourceClipHash': r['clip'], 'sourceVideoFrame': r['frame'], 'sha256': r['sha256'],
                'selectionGrade': r['selection_grade']})
            source_images.append({'path': str(source), 'sha256': r['sha256']})
            items.append((cv2.imread(str(source)), f'{r["clip"]}:{r["frame"]} {grade}'))
        manifest = {'private': True, 'native_wh': [320, 240], 'samples': samples,
            'originals': list(originals.values()), 'common_anchor_source_frames': anchor_ids,
            'inventory': extraction['inventory'], 'batch_grade': grade,
            'selection_report': str(extra/'batch-selection.json'),
            'scope': 'Stage2 static normal-world candidates. Provisional batch contains true visual overlap but unreliable baseline PnP; infer poses anew, never treat existing PnP as ground truth.'}
        train, held = select_samples(manifest, 'train')
        assert len(train) <= 26 and len(held) == 5 and any(s['sourceFrame'] == 16 for s in train)
        assert sorted(s['sourceFrame'] for s in held) == [11, 12, 13, 14, 15]
        dump(out/'manifest.json', manifest)
        sheet(out/'contact-montage.jpg', items)
        assert all(im.shape == (240, 320, 3) for im, _ in items)
        assert all(sha(images/s['file']) == s['sha256'] for s in samples)
        assert all(sha(o['path']) == o['sha256'] for o in list(originals.values())+source_images)
        report = {'dataset': str(out), 'grade': grade, 'train': len(train), 'heldout': len(held),
            'common_train_anchors': [{k: s[k] for k in ['file', 'sourceFrame', 'sha256']} for s in anchors if s['sourceFrame'] in anchor_ids],
            'extras': [{k: s[k] for k in ['file', 'sourceFrame', 'sourceClipHash', 'sourceVideoFrame', 'sha256']} for s in samples if s['sourceFrame'] >= 100000],
            'manifest_sha256': sha(out/'manifest.json'), 'native_wh': [320, 240],
            'all_image_hashes_verified': True, 'originals_verified_before_after': True, 'inference_started': False}
        dump(out/'validation.json', report)
        reports.append(report)
        print('BATCH_READY', json.dumps(report), flush=True)
    for report in reports[1:]:
        assert report['common_train_anchors'] == reports[0]['common_train_anchors']
    dump(extra/'batch-selection.json', {'batches': reports, 'selected': selected, 'provisional': provisional,
        'selection_limit': 'Maximum2samples perclip except10184105six, heldone. Strong gate conditional on baseline predicted geometry. Provisional samples require visually identified same normal-world scene +>=15fitinliers,>=12test,median<=8px,>=30%testunder3; not trusted poses.'})
    print('ALL_BATCHES_READY', len(reports), flush=True)


def report_neighborhood(extra):
    extraction = json.loads((extra/'extraction.json').read_text())
    registration = json.loads((extra/'registration.json').read_text())
    batches = json.loads((extra/'batch-selection.json').read_text())
    rows = registration['frames']
    selected = {(r['clip'], r['frame']): r['selection_grade'] for r in batches['selected']+batches['provisional']}
    clips = {c['clip']: c for c in extraction['clips']}
    K = np.array(registration['K_native'])
    audited = 0
    for r in rows:
        assert not set(r['fit_ids']) & set(r['test_ids'])
        if not r['localized']:
            continue
        X, uv = np.array(r['points_world']), np.array(r['pixels_native'])
        R, t = np.array(r['R']), np.array(r['t'])
        q = (X @ R.T+t) @ K.T
        e = np.linalg.norm(q[:, :2]/q[:, 2:]-uv, axis=1)
        np.testing.assert_allclose(e, r['errors_native'], atol=1e-8)
        test = np.isin(r['feature_ids'], r['test_ids'])
        np.testing.assert_allclose(e[test], r['test_errors_native'], atol=1e-8)
        fit_groups = {g for g, flag in zip(r['location_groups'], test) if not flag}
        test_groups = {g for g, flag in zip(r['location_groups'], test) if flag}
        assert not fit_groups & test_groups
        audited += 1
    sift = cv2.SIFT_create(nfeatures=700, contrastThreshold=.025)
    matcher = cv2.BFMatcher()
    representatives = {}
    for clip, c in clips.items():
        if c['state_mismatch']:
            continue
        frames = c['frames']
        indices = sorted(set([0, len(frames)//2, len(frames)-1]))
        direct = [r for r in rows if r['clip'] == clip and r['quality_pass']]
        if direct:
            best = min(direct, key=lambda r: r['test_stats']['median'])
            indices = sorted(set(indices+[next(i for i, f in enumerate(frames) if f['frame'] == best['frame'])]))
        reps = []
        for i in indices:
            f = frames[i]
            im = cv2.imread(f['path'])
            kp, des = sift.detectAndCompute(cv2.cvtColor(im, cv2.COLOR_BGR2GRAY), None)
            if des is not None:
                reps.append((f, np.array([k.pt for k in kp], float), des))
        representatives[clip] = reps
    edges, tested_pairs = [], 0
    names = sorted(representatives)
    for i, left in enumerate(names):
        for right in names[i+1:]:
            tested_pairs += 1
            best_edge = None
            for lf, lp, ld in representatives[left]:
                for rf, rp, rd in representatives[right]:
                    pairs = matcher.knnMatch(ld, rd, k=2)
                    matches = [p[0] for p in pairs if len(p) == 2 and p[0].distance < .72*p[1].distance]
                    # Unique target IDs avoid artificially multiplied feature support.
                    unique = {}
                    for m in sorted(matches, key=lambda m: m.distance):
                        unique.setdefault(m.trainIdx, m)
                    matches = list(unique.values())
                    if len(matches) < 30:
                        continue
                    p = np.array([lp[m.queryIdx] for m in matches])
                    q = np.array([rp[m.trainIdx] for m in matches])
                    test = np.array([int(hashlib.sha256(f'{left}:{lf["frame"]}:{round(x)}:{round(y)}'.encode()).hexdigest()[:8], 16) % 3 == 0 for x, y in p])
                    if test.sum() < 8 or (~test).sum() < 15:
                        continue
                    cv2.setRNGSeed(20261024)
                    H, mask = cv2.findHomography(p[~test], q[~test], cv2.RANSAC, 3., maxIters=1000, confidence=.995)
                    if H is None or mask is None or mask.sum() < 15:
                        continue
                    transformed = cv2.perspectiveTransform(p[None].astype('float32'), H)[0]
                    errors = np.linalg.norm(transformed-q, axis=1)
                    good = test & (errors < 3)
                    hulls = [float(cv2.contourArea(cv2.convexHull(points[good].astype('float32')))/(320*240)) if good.sum() >= 3 else 0. for points in [p, q]]
                    if np.median(errors[test]) > 3 or np.mean(errors[test] < 3) < .6 or min(hulls) < .025:
                        continue
                    edge = {'left': left, 'left_frame': lf['frame'], 'left_png_sha256': lf['sha256'],
                        'right': right, 'right_frame': rf['frame'], 'right_png_sha256': rf['sha256'],
                        'match_count': len(matches), 'fit_inliers': int(mask.sum()), 'test_count': int(test.sum()),
                        'test_stats': stats(errors[test]), 'test_under3_fraction': float(np.mean(errors[test] < 3)),
                        'test_good_hull_image_fraction': hulls, 'H': H.tolist(),
                        'left_feature_ids': [m.queryIdx for m in matches], 'right_feature_ids': [m.trainIdx for m in matches],
                        'test_left_feature_ids': [m.queryIdx for m, t in zip(matches, test) if t],
                        'pixels_left': p.tolist(), 'pixels_right': q.tolist(), 'errors_native': errors.tolist()}
                    if best_edge is None or good.sum() > best_edge['test_good_count']:
                        best_edge = dict(edge, test_good_count=int(good.sum()))
            if best_edge:
                edges.append(best_edge)
        if i % 10 == 0:
            print('GRAPH_PROGRESS', i, '/', len(names), 'verified_edges', len(edges), flush=True)
    # Connectivity here means measured shared image content through video nodes, NOT metric 3D stitching.
    neighbors = {clip: [] for clip in clips}
    for edge in edges:
        neighbors[edge['left']].append(edge['right'])
        neighbors[edge['right']].append(edge['left'])
    parent = {'020c1001': None}
    frontier = ['020c1001']
    while frontier:
        node = frontier.pop(0)
        for next_node in neighbors[node]:
            if next_node not in parent:
                parent[next_node] = node
                frontier.append(next_node)
    summary = []
    center_array = np.array(registration['train_centers'])
    diameter = registration['train_diameter']
    axis = np.linalg.svd(center_array-center_array.mean(0), full_matrices=False)[2][0]
    for clip, c in sorted(clips.items()):
        rr = [r for r in rows if r['clip'] == clip]
        localized = [r for r in rr if r['localized']]
        passes = [r for r in rr if r['quality_pass']]
        chosen = [r for r in rr if (clip, r['frame']) in selected]
        best = min(localized, key=lambda r: r['test_stats'].get('median', 1e9)) if localized else None
        path = []
        if clip in parent:
            node = clip
            while node is not None:
                path.append(node)
                node = parent[node]
            path.reverse()
        state = ('state_mismatch_excluded_static_batches' if c['state_mismatch'] else
                 'selected_strong_overlap' if passes and chosen else
                 'selected_provisional_overlap_pose_rejected' if chosen else
                 'baseline_anchor_source' if clip == '020c1001' else
                 'chain_2d_overlap_not_3d_registered' if path else
                 'weak_matches_pose_rejected' if localized else 'no_verified_overlap_in_sampled_frames')
        record = {'clip': clip, 'kind': c['kind'], 'status': state, 'decoded': True,
            'decoded_frame_count': c['decoded_frame_count'], 'sampled_registered_frame_count': len(rr),
            'decoded_rgb_sha256': c['decoded_rgb_sha256'], 'verified_inputs': c['verified_inputs'],
            'references': c['references'], 'state_mismatch': c['state_mismatch'],
            'visual_mushroom_overlap_inventory': c['visual_mushroom_overlap_inventory'],
            'sift_matched_frames_ge8': sum(r['fit_count']+r['test_count'] >= 8 for r in rr),
            'localized_frames': len(localized), 'strict_gate_pass_frames': len(passes),
            'selected_frames': [{'frame': r['frame'], 'grade': selected[(clip, r['frame'])], 'path': r['path'], 'sha256': r['sha256']} for r in chosen],
            'image_overlap_graph_neighbors': neighbors[clip], 'image_overlap_path_from_primary': path,
            'registration_report': str(extra/clip/'registration.json'),
            'best_localized': {k: best[k] for k in ['frame', 'fit_count', 'fit_inliers', 'test_count', 'test_stats', 'test_under3_fraction', 'quality_pass', 'nearest_train_distance_over_diameter', 'nearest_train_rotation_deg']} if best else None}
        if best:
            delta = np.array(best['center'])-center_array[best['nearest_train_index']]
            axial = float(delta @ axis)
            record['best_localized']['axial_offset_over_train_diameter'] = axial/diameter
            record['best_localized']['lateral_offset_over_train_diameter'] = float(np.linalg.norm(delta-axial*axis)/diameter)
        summary.append(record)
    graph = {'edges': edges, 'tested_video_pairs': tested_pairs, 'primary_image_connected_nodes': sorted(parent),
        'method': 'First/mid/last+best direct representative pernormalvideo, max700SIFT; ratio.72 unique target IDs. HomographyRANSAC onlyfit querylocationgroups, testhashmod3disjoint;>=15fitinliers,>=8test,median<=3px,>=60%testunder3,>=2.5%imagehullboth. Retain bestsupport pair pervideo pair.',
        'limits': '2D shared-content evidence, may be planar or pure rotation; not calibrated 3D edges, not proof of baseline, no force-PnP for disconnected nodes. Video-node chains use different sampled frames and are not a metric pose chain.'}
    dump(extra/'image-overlap-graph.json', graph)
    report = {'inventory': extraction['inventory'], 'clips': summary, 'batches': batches['batches'],
        'counts': {'nearby_videos': len(clips), 'movement': sum(c['kind'] == 'movement' for c in clips.values()),
                   'held': sum(c['kind'] == 'held' for c in clips.values()),
                   'decoded_native_frames': sum(c['decoded_frame_count'] for c in clips.values()),
                   'sampled_frames_registered': len(rows), 'localized_frames': audited,
                   'state_mismatch_videos': sum(c['state_mismatch'] for c in clips.values()),
                   'strict_gate_video_count': sum(c['strict_gate_pass_frames'] > 0 for c in summary),
                   'selected_video_count': sum(bool(c['selected_frames']) for c in summary),
                   'verified_2d_edges': len(edges), 'primary_2d_connected_videos': len(parent)},
        'audit': {'all_source_inputs_unchanged': all(sha(h['path']) == h['sha256'] for c in clips.values() for h in c['verified_inputs']),
                  'baseline_unchanged': all(sha(p) == h for p, h in registration['base_sha256'].items()),
                  'all_localized_reprojection_errors_independently_recomputed': True,
                  'fit_test_feature_and_location_groups_disjoint': True},
        'complete_scope_caveat': 'All57in-scope videos fullydecoded and sampledmatched, not everydecodedframe matched. Scene4boundary7 and state/cutscene9 excluded explicitly. Normalgeometry batches prepared, NOT already inferred or stitched. Noverifiedoverlap refers onlysampledframes, not absence in fullvideo.',
        'script_sha256': sha(__file__)}
    assert len(summary) == 57 and all(report['audit'].values())
    dump(extra/'per-video-report.json', report)
    print(json.dumps({'counts': report['counts'], 'audit': report['audit'],
                     'per_video_status': [{k: c[k] for k in ['clip', 'status', 'localized_frames', 'strict_gate_pass_frames']} for c in summary]}, indent=2), flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output', type=Path)
    parser.add_argument('--extract-only', action='store_true')
    parser.add_argument('--finalize', action='store_true')
    parser.add_argument('--prepare-joint', action='store_true')
    parser.add_argument('--neighborhood', type=Path)
    parser.add_argument('--prepare-batches', action='store_true')
    parser.add_argument('--report-neighborhood', action='store_true')
    args = parser.parse_args()
    cv2.setNumThreads(2)
    if args.neighborhood:
        out = extract_neighborhood(args.neighborhood.resolve())
        analyze(out)
        return
    out = args.output
    if out is None:
        out = ROOT/'data/world-reconstruction'/('extra-views-'+time.strftime('%Y%m%dT%H%M%SZ', time.gmtime())+'-'+uuid.uuid4().hex[:8])
        out.mkdir(mode=0o700)
        print('OUTPUT', out, flush=True)
        extract(out)
    out = out.resolve()
    assert out.parent == (ROOT/'data/world-reconstruction').resolve() and out.name.startswith('extra-views-')
    if args.report_neighborhood:
        report_neighborhood(out)
    elif args.prepare_batches:
        prepare_batches(out)
    elif args.prepare_joint:
        prepare_joint(out)
    elif args.finalize:
        finalize(out)
    elif not args.extract_only:
        analyze(out)


if __name__ == '__main__':
    main()

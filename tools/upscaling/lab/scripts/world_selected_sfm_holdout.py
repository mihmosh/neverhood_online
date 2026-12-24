#!/usr/bin/env python3
"""Frozen-geometry localization tests on native frames excluded from all training."""
import argparse
from collections import defaultdict
from contextlib import closing
import hashlib
import json
from pathlib import Path
import shutil
import sqlite3
import time
import uuid

import cv2
import numpy as np
import pycolmap

from world_selected_sfm import DATA, GRAPH, PROJECT, SELECTED, rgb_digest
from world_sparse import dump, sha256, stats
from world_zone_map_server import Workspace

TRAIN = DATA/'selected-sfm-calibrated-20261025T112341Z-8728de83'


def prepare(output, fractions=(1/3, 2/3), excluded_manifests=(), min_corners=0):
    snapshot = json.loads((TRAIN/'source-snapshot.json').read_text())
    training = {(a['videoId'], a['frame']) for a in snapshot['observations']}
    hashes = {r['rgbSHA256'] for r in snapshot['uniqueImages']}
    for path in excluded_manifests:
        for sample in json.loads(Path(path).read_text())['observations']:
            training.add((sample['videoId'], sample['frame']))
            hashes.add(sample['rgbSHA256'])
    before = sha256(PROJECT)
    workspace = Workspace(GRAPH, output=output/'source-cache')
    (output/'images').mkdir()
    observations, rejected = [], []
    for video in SELECTED:
        count = workspace.video(video)['frameCount']
        used = set()
        for target in (int((count-1)*f) for f in fractions):
            selected = None
            for frame in sorted(range(count), key=lambda f: (abs(f-target), f)):
                if (video, frame) in training or frame in used:
                    continue
                expected = workspace.video(video)['fullFrameIndex'][frame]
                if expected['rgbSHA256'] in hashes:
                    continue
                record = workspace.frame(video, frame)
                if record['rgbSHA256'] in hashes:
                    raise ValueError('Held-out RGB is present in training')
                path = workspace.local_url(record['imageUrl'])
                if min_corners:
                    gray = cv2.imread(str(path), cv2.IMREAD_GRAYSCALE)
                    corners = cv2.goodFeaturesToTrack(gray, maxCorners=400, qualityLevel=.01, minDistance=3)
                    corners = np.empty((0, 2)) if corners is None else corners.reshape(-1, 2)
                    cells = len(np.unique((corners//[80, 60]).astype(int), axis=0))
                    if len(corners) < min_corners or cells < 6:
                        rejected.append(dict(videoId=video, frame=frame, nativeCorners=len(corners),
                                             occupiedNativeCells=cells, reason='image_only_texture_gate_before_model_fit'))
                        continue
                name = f'{video}-{frame:05d}.png'
                shutil.copy2(path, output/'images'/name)
                selected = dict(record, file=name, nativePath=str(path), trainingIdentityAbsent=True,
                                trainingRGBAbsent=True)
                used.add(frame)
                break
            if selected is not None:
                observations.append(selected)
    if sha256(PROJECT) != before:
        raise ValueError('Source project changed during held-out frame preparation')
    dump(output/'manifest.json', dict(selectedVideos=SELECTED, observations=observations,
         sourceProjectSHA256=before, training=str(TRAIN), trainingSnapshotSHA256=sha256(TRAIN/'source-snapshot.json'),
         fractions=list(fractions), excludedManifests=[str(p) for p in excluded_manifests],
         imageOnlyMinCorners=min_corners, rejectedCandidates=rejected,
         policy='Native time-fraction targets chosen BEFORE candidate reconstruction. Exclude all training and extra-reserved video/frame identities AND exact RGB. Optional texture gate uses image-only corners, never geometry or test outcomes. No held-out geometry optimization.'))
    opts = pycolmap.FeatureExtractionOptions(num_threads=2, use_gpu=False)
    opts.sift.max_num_features = 1500
    pycolmap.extract_features(output/'heldout.db', output/'images', [o['file'] for o in observations],
        camera_mode=pycolmap.CameraMode.SINGLE,
        reader_options=pycolmap.ImageReaderOptions(camera_model='SIMPLE_PINHOLE', camera_params='190,160,120'),
        extraction_options=opts, device=pycolmap.Device.cpu)
    return observations


def feature_tables(path):
    result = {}
    with closing(sqlite3.connect(f'file:{path}?mode=ro', uri=True)) as db:
        for iid, name in db.execute('SELECT image_id,name FROM images'):
            nr, nc, data = db.execute('SELECT rows,cols,data FROM keypoints WHERE image_id=?', (iid,)).fetchone()
            xy = np.frombuffer(data or b'', np.float32).reshape(nr, nc)[:, :2].copy()
            nr, nc, data = db.execute('SELECT rows,cols,data FROM descriptors WHERE image_id=?', (iid,)).fetchone()
            descriptors = np.frombuffer(data or b'', np.uint8).reshape(nr, nc).astype(np.float32)
            result[name] = xy, descriptors
    return result


def spatial_split(xy):
    """Orientation aliases and every location in one native8px cell stay together."""
    return np.array([int(hashlib.sha256(f'{int(x//8)}:{int(y//8)}'.encode()).hexdigest()[:8], 16) % 2
                     for x, y in xy], dtype=bool)


def multiview_matches(candidates, xy):
    """A descriptor hit must name the same landmark in two native source images."""
    groups = {}
    for distance, keypoint, pid, image in candidates:
        identity = (tuple(np.round(xy[keypoint], 3)), pid)
        row = groups.setdefault(identity, dict(distance=distance, keypoint=keypoint, point=pid, images=set()))
        row['images'].add(image)
        if distance < row['distance']:
            row.update(distance=distance, keypoint=keypoint)
    used_xy, used_points, matches, evidence = set(), set(), [], []
    for row in sorted(groups.values(), key=lambda r: (-len(r['images']), r['distance'], r['keypoint'], r['point'])):
        native = tuple(np.round(xy[row['keypoint']], 3))
        if len(row['images']) < 2 or native in used_xy or row['point'] in used_points:
            continue
        used_xy.add(native)
        used_points.add(row['point'])
        matches.append((row['keypoint'], row['point']))
        evidence.append(sorted(row['images']))
    return matches, evidence


def locate(X, uv, K):
    fit = spatial_split(uv)
    test = ~fit
    result = dict(fitIndices=np.flatnonzero(fit).tolist(), testIndices=np.flatnonzero(test).tolist(),
                  status='insufficient_correspondences', accepted=False)
    if min(int(fit.sum()), int(test.sum())) < 12:
        return result
    ok, rv, tv, inside = cv2.solvePnPRansac(X[fit], uv[fit], K, None, iterationsCount=2000,
        reprojectionError=2., confidence=.999, flags=cv2.SOLVEPNP_EPNP)
    if not ok or inside is None or len(inside) < 12:
        result['status'] = 'pnp_fit_failed'
        return result
    fit_rows = np.flatnonzero(fit)[inside.ravel()]
    rv, tv = cv2.solvePnPRefineLM(X[fit_rows], uv[fit_rows], K, None, rv, tv)
    R = cv2.Rodrigues(rv)[0]
    projected = cv2.projectPoints(X, rv, tv, K, None)[0].reshape(-1, 2)
    if not all(np.isfinite(v).all() for v in (R, tv, projected)):
        result['status'] = 'nonfinite_pose_or_projection'
        return result
    errors = np.linalg.norm(projected-uv, axis=1)
    positive = (X@R.T+tv.ravel())[:, 2] > 0
    cells = len(np.unique((uv[test]//[80, 60]).astype(int), axis=0))
    area = float(np.prod(np.ptp(uv[test], axis=0))/320/240)
    test_errors = errors[test]
    passed = (np.median(test_errors) <= 2 and np.percentile(test_errors, 90) <= 4
              and np.mean(test_errors <= 3) >= .8 and positive[test].mean() >= .95
              and cells >= 4 and area >= .1)
    result.update(status='localized', accepted=bool(passed), R=R.tolist(), t=tv.ravel().tolist(),
                  K=K.tolist(), fitInlierIndices=fit_rows.tolist(), fitInliers=len(fit_rows),
                  testNativePx=stats(test_errors), fitNativePx=stats(errors[fit]),
                  testUnder3Fraction=float(np.mean(test_errors <= 3)),
                  testPositiveFraction=float(positive[test].mean()), testOccupiedCells=cells, testBBoxFraction=area,
                  projected=projected.tolist(), errors=errors.tolist(), positive=positive.tolist())
    return result


def evaluate(output, model):
    output, model = Path(output), Path(model).resolve()
    run = output/'evaluation-runs'/('check-'+time.strftime('%Y%m%dT%H%M%SZ', time.gmtime())+'-'+uuid.uuid4().hex[:8])
    run.mkdir(parents=True)
    manifest = json.loads((output/'manifest.json').read_text())
    snapshot = json.loads((model/'source-snapshot.json').read_text())
    training_identities = {(a['videoId'], a['frame']) for a in snapshot['observations']}
    training_rgb = {r['rgbSHA256'] for r in snapshot['uniqueImages']}
    for sample in manifest['observations']:
        if (sample['videoId'], sample['frame']) in training_identities or sample['rgbSHA256'] in training_rgb:
            raise ValueError('Test data leaked into the actual frozen reconstruction input')
    report = json.loads((model/'report.json').read_text())
    component = max(report['components'], key=lambda r: r['cameras'])
    folder = model/component['path']
    points = json.loads((folder/'points.json').read_text())
    cameras = json.loads((folder/'cameras.json').read_text())['cameras']
    K = np.array(cameras[0]['K'])
    for c in cameras:
        if not np.allclose(c['K'], K):
            raise ValueError('Independent test requires one frozen calibration')
    tracked = defaultdict(dict)
    byid = {p['id']: p for p in points}
    for p in points:
        for observation in p['observations']:
            tracked[observation['image']][observation['keypoint']] = p['id']
    images = {r['file']: r for r in snapshot['uniqueImages']}
    (run/'overlays').mkdir()
    # Database is copied before opening, including WAL state; no archived SQLite bookkeeping writes.
    dbcopy = run/'training-copy.db'
    if not dbcopy.exists():
        for suffix in ('', '-wal', '-shm'):
            src = model/('database.db'+suffix)
            if src.exists():
                shutil.copy2(src, Path(str(dbcopy)+suffix))
    train_features, held_features = feature_tables(dbcopy), feature_tables(output/'heldout.db')
    thumbs = {}
    for name in tracked:
        src = Path(images[name]['aliases'][0]['path'])
        thumbs[name] = cv2.resize(cv2.imread(str(src)), (40, 30)).astype(float).ravel()
    matcher = cv2.BFMatcher(cv2.NORM_L2)
    rows = []
    source_hashes = {str(folder/'points.json'): sha256(folder/'points.json'),
                     str(folder/'cameras.json'): sha256(folder/'cameras.json'), str(PROJECT): sha256(PROJECT)}
    for sample in manifest['observations']:
        bgr = cv2.imread(str(output/'images'/sample['file']))
        thumb = cv2.resize(bgr, (40, 30)).astype(float).ravel()
        nearest = sorted(tracked, key=lambda name: float(np.mean(np.abs(thumb-thumbs[name]))))[:6]
        temporal = sorted((name for name in tracked if any(a['videoId'] == sample['videoId'] for a in images[name]['aliases'])),
                          key=lambda name: min(abs(a['frame']-sample['frame']) for a in images[name]['aliases'] if a['videoId'] == sample['videoId']))[:4]
        neighbors = list(dict.fromkeys(temporal+nearest))
        xy, desc = held_features[sample['file']]
        candidates, verification = [], []
        for name in neighbors:
            train_xy, td = train_features[name]
            if len(td) < 2 or len(desc) < 2:
                continue
            reverse = {m.queryIdx: m.trainIdx for m in matcher.match(td, desc)}
            mutual = []
            for first, second in matcher.knnMatch(desc, td, k=2):
                if first.distance < .75*second.distance and reverse[first.trainIdx] == first.queryIdx:
                    mutual.append(first)
            if len(mutual) < 12:
                continue
            a = np.array([xy[m.queryIdx] for m in mutual])
            b = np.array([train_xy[m.trainIdx] for m in mutual])
            F, mask = cv2.findFundamentalMat(a, b, cv2.FM_RANSAC, 1.5, .999)
            if F is None or mask is None:
                _, mask = cv2.findHomography(a, b, cv2.RANSAC, 1.5)
            if mask is None or mask.sum() < 12:
                continue
            verification.append(dict(image=name, nativeMutual=len(mutual), native2DInliers=int(mask.sum())))
            for match, valid in zip(mutual, mask.ravel()):
                if valid and match.trainIdx in tracked[name]:
                    candidates.append((match.distance, match.queryIdx, tracked[name][match.trainIdx], name))
        matches, supporting_images = multiview_matches(candidates, xy)
        uv = np.array([xy[k] for k, _ in matches], dtype=float).reshape(-1, 2)
        X = np.array([byid[p]['xyz'] for _, p in matches], dtype=float).reshape(-1, 3)
        result = locate(X, uv, K)
        result.update(videoId=sample['videoId'], frame=sample['frame'], file=sample['file'], neighbors=neighbors,
                      nativePairVerification=verification,
                      correspondences=[dict(keypoint=int(k), pointId=int(pid), xyz=byid[pid]['xyz'], xy=xy[k].tolist(), supportingImages=support)
                                       for (k, pid), support in zip(matches, supporting_images)])
        if result['status'] == 'localized':
            overlay = bgr.copy()
            for j in result['testIndices']:
                a, b = uv[j], np.asarray(result['projected'][j])
                if np.isfinite(b).all() and np.max(np.abs(b)) < 1e6:
                    start, end = tuple(np.rint(a).astype(int)), tuple(np.rint(b).astype(int))
                    ok, start, end = cv2.clipLine((0, 0, 320, 240), start, end)
                    if ok:
                        cv2.line(overlay, start, end, (20, 140, 240), 1)
                    if 0 <= b[0] < 320 and 0 <= b[1] < 240:
                        cv2.circle(overlay, tuple(np.rint(b).astype(int)), 2, (100, 230, 150), 1)
            cv2.imwrite(str(run/'overlays'/sample['file']), overlay)
        rows.append(result)
        dump(run/'evaluation-progress.json', dict(completed=len(rows), total=len(manifest['observations'])))
    summary = dict(model=str(model), component=component['id'], testedFrames=len(rows),
                   localizedFrames=sum(r['status'] == 'localized' for r in rows), acceptedFrames=sum(r['accepted'] for r in rows),
                   perVideo=[dict(videoId=v, tested=sum(r['videoId'] == v for r in rows),
                                  passed=sum(r['videoId'] == v and r['accepted'] for r in rows)) for v in SELECTED],
                   frozenSourcesUnchanged=all(sha256(Path(p)) == h for p, h in source_hashes.items()),
                   policy='Geometry/K frozen. FULL native descriptor sets, native2D RANSAC1.5px, and the same landmark ID supported by>=2 source images BEFORE3Dfit. Fit uses only disjoint8px spatial cells. ALL resulting test observations retained without3D outlier filtering. Conditional native-matching/unseen-frame localization, NOT independent ground truth or dense-surface validation.',
                   output=str(run), matchingVersion='full-native-multiview-landmark-consensus-v3',
                   thresholds=dict(minFitInliers=12, minTest=12, testMedianNativePx=2, testP90NativePx=4,
                                   minTestUnder3=.8, minPositive=.95, minTestCells=4, minTestBBoxFraction=.1), rows=rows)
    if not summary['frozenSourcesUnchanged']:
        raise ValueError('Frozen model/source project changed during evaluation')
    dump(run/'evaluation.json', summary)
    compact = {k: v for k, v in summary.items() if k != 'rows'}
    compact['frames'] = [{k: r.get(k) for k in ('videoId', 'frame', 'status', 'accepted', 'fitInliers', 'testNativePx',
                                               'testOccupiedCells', 'testBBoxFraction', 'testUnder3Fraction')} for r in rows]
    dump(run/'summary.json', compact)
    dump(output/'latest-evaluation.json', dict(path=str((run/'evaluation.json').relative_to(output)), model=str(model)))
    print(json.dumps({k: v for k, v in summary.items() if k not in ('rows', 'perVideo')}, indent=2))
    return summary


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output', type=Path)
    parser.add_argument('--model', type=Path)
    parser.add_argument('--blind-quarter', action='store_true')
    parser.add_argument('--exclude-manifest', type=Path, action='append', default=[])
    args = parser.parse_args()
    cv2.setNumThreads(2)
    cv2.setRNGSeed(42)
    out = args.output
    if out is None:
        out = DATA/('selected-heldout-'+time.strftime('%Y%m%dT%H%M%SZ', time.gmtime())+'-'+uuid.uuid4().hex[:8])
        out.mkdir(mode=0o700)
        print('OUTPUT', out, flush=True)
        prepare(out, fractions=(.25,) if args.blind_quarter else (1/3, 2/3),
                excluded_manifests=args.exclude_manifest, min_corners=60 if args.blind_quarter else 0)
    if args.model:
        evaluate(out, args.model)
    print('OUTPUT', out)

#!/usr/bin/env python3
"""Use identical native-image measurements to compare reconstructed camera models."""
import argparse
from collections import defaultdict
import json
from pathlib import Path
import shutil
import time
import uuid

import cv2
import numpy as np

from world_selected_sfm_holdout import TRAIN, feature_tables, locate, multiview_matches
from world_selected_sfm import PROJECT
from world_sparse import dump, sha256


def make_bank(dataset):
    dataset = Path(dataset)
    manifest = json.loads((dataset/'manifest.json').read_text())
    for sample in manifest['observations']:
        if sha256(dataset/'images'/sample['file']) != sample['pngSHA256']:
            raise ValueError('Reserved native PNG changed after selection')
    path = dataset/'frozen-native-matches.json'
    if path.exists():
        doc = json.loads(path.read_text())
        if doc['testManifestSHA256'] != sha256(dataset/'manifest.json'):
            raise ValueError('Reserved native test frames changed after bank creation')
        if doc['trainingManifestSHA256'] != sha256(TRAIN/'source-snapshot.json'):
            raise ValueError('Frozen native training identity changed after bank creation')
        return doc
    source = json.loads((TRAIN/'source-snapshot.json').read_text())
    image_rows = {r['file']: r for r in source['uniqueImages']}
    original_db = dataset/'native-descriptor-source.db'
    for suffix in ('', '-wal', '-shm'):
        source_db = TRAIN/('database.db'+suffix)
        if source_db.exists():
            shutil.copy2(source_db, Path(str(original_db)+suffix))
    native, held = feature_tables(original_db), feature_tables(dataset/'heldout.db')
    thumbnails = {name: cv2.resize(cv2.imread(row['aliases'][0]['path']), (40, 30)).astype(float).ravel()
                  for name, row in image_rows.items()}
    matcher = cv2.BFMatcher(cv2.NORM_L2)
    frames = []
    for sample in manifest['observations']:
        thumb = cv2.resize(cv2.imread(str(dataset/'images'/sample['file'])), (40, 30)).astype(float).ravel()
        temporal = sorted((name for name, row in image_rows.items() if any(a['videoId'] == sample['videoId'] for a in row['aliases'])),
            key=lambda name: min(abs(a['frame']-sample['frame']) for a in image_rows[name]['aliases'] if a['videoId'] == sample['videoId']))[:4]
        appearance = sorted(native, key=lambda name: float(np.mean(np.abs(thumb-thumbnails[name]))))[:6]
        neighbors = list(dict.fromkeys(temporal+appearance))
        xy, desc = held[sample['file']]
        matches, evidence = [], []
        for name in neighbors:
            train_xy, td = native[name]
            if min(len(desc), len(td)) < 2:
                continue
            reverse = {m.queryIdx: m.trainIdx for m in matcher.match(td, desc)}
            pairs = [m for m, n in matcher.knnMatch(desc, td, k=2)
                     if m.distance < .75*n.distance and reverse[m.trainIdx] == m.queryIdx]
            if len(pairs) < 12:
                continue
            a, b = np.array([xy[m.queryIdx] for m in pairs]), np.array([train_xy[m.trainIdx] for m in pairs])
            F, mask = cv2.findFundamentalMat(a, b, cv2.FM_RANSAC, 1.5, .999)
            if F is None or mask is None:
                _, mask = cv2.findHomography(a, b, cv2.RANSAC, 1.5)
            if mask is None or int(mask.sum()) < 12:
                continue
            evidence.append(dict(image=name, matches=len(pairs), native2DInliers=int(mask.sum())))
            for m, valid in zip(pairs, mask.ravel()):
                if valid:
                    matches.append(dict(query=int(m.queryIdx), image=name, nativeXY=train_xy[m.trainIdx].tolist(),
                                        distance=float(m.distance)))
        frames.append(dict(videoId=sample['videoId'], frame=sample['frame'], file=sample['file'],
                           xy=xy.tolist(), neighbors=neighbors, nativeVerification=evidence, matches=matches))
    bank = dict(version=1, testManifestSHA256=sha256(dataset/'manifest.json'),
                trainingManifestSHA256=sha256(TRAIN/'source-snapshot.json'), frames=frames,
                policy='Fixed FULL native descriptors and image-only temporal/appearance retrieval from all272 inputs. Native F/H RANSAC before any candidate camera, landmark or intrinsic is read. Source native XY rather than descriptor IDs survives orientation canonicalization. No3D-dependent match selection.')
    dump(path, bank)
    return bank


def point_lookup(points):
    result, ambiguous = {}, set()
    for point in points:
        for observation in point['observations']:
            key = (observation['image'], tuple(np.round(observation['xy'], 3)))
            if key in result and result[key] != point['id']:
                ambiguous.add(key)
            result[key] = point['id']
    for key in ambiguous:
        result.pop(key, None)
    return result, ambiguous


def write_overlay(path, image, result, xy):
    if result['status'] != 'localized':
        return
    rendered = image.copy()
    for i in result['testIndices']:
        a, b = xy[i], np.asarray(result['projected'][i])
        if not np.isfinite(b).all() or np.max(np.abs(b)) > 1e6:
            continue
        start, end = tuple(np.rint(a).astype(int)), tuple(np.rint(b).astype(int))
        good, start, end = cv2.clipLine((0, 0, 320, 240), start, end)
        if good:
            cv2.line(rendered, start, end, (20, 140, 240), 1)
        if 0 <= b[0] < 320 and 0 <= b[1] < 240:
            cv2.circle(rendered, tuple(np.rint(b).astype(int)), 2, (100, 230, 150), 1)
    cv2.imwrite(str(path), rendered)


def evaluate(dataset, model):
    dataset, model = Path(dataset), Path(model).resolve()
    bank = make_bank(dataset)
    report = json.loads((model/'report.json').read_text())
    component = max(report['components'], key=lambda c: c['cameras'])
    folder = model/component['path']
    immutable = [model/'report.json', model/'source-snapshot.json', folder/'points.json', folder/'cameras.json', PROJECT]
    before = {str(path): sha256(path) for path in immutable}
    points = json.loads((folder/'points.json').read_text())
    cameras = json.loads((folder/'cameras.json').read_text())['cameras']
    K = np.asarray(cameras[0]['K'])
    if not all(np.array_equal(c['K'], K) for c in cameras):
        raise ValueError('Validation expects one shared calibration within the candidate')
    source = json.loads((model/'source-snapshot.json').read_text())
    reserved = json.loads((dataset/'manifest.json').read_text())
    identities = {(a['videoId'], a['frame']) for a in source['observations']}
    rgb = {s['rgbSHA256'] for s in source['uniqueImages']}
    if any((s['videoId'], s['frame']) in identities or s['rgbSHA256'] in rgb for s in reserved['observations']):
        raise ValueError('Candidate was trained on reserved test identities or RGB')
    lookup, ambiguous = point_lookup(points)
    byid = {p['id']: p for p in points}
    run = dataset/'evaluation-runs'/('frozen-'+time.strftime('%Y%m%dT%H%M%SZ', time.gmtime())+'-'+uuid.uuid4().hex[:8])
    (run/'overlays').mkdir(parents=True)
    rows = []
    for frame in bank['frames']:
        candidates = []
        for measurement in frame['matches']:
            key = (measurement['image'], tuple(np.round(measurement['nativeXY'], 3)))
            if key in lookup:
                candidates.append((measurement['distance'], measurement['query'], lookup[key], measurement['image']))
        native_xy = np.asarray(frame['xy'], dtype=float).reshape(-1, 2)
        matches, support = multiview_matches(candidates, native_xy)
        X = np.asarray([byid[pid]['xyz'] for _, pid in matches], dtype=float).reshape(-1, 3)
        xy = np.asarray([native_xy[key] for key, _ in matches], dtype=float).reshape(-1, 2)
        result = locate(X, xy, K)
        result.update(videoId=frame['videoId'], frame=frame['frame'], file=frame['file'],
            nativeBankMeasurements=len(frame['matches']), candidateMappedMeasurements=len(candidates),
            nativePairVerification=frame['nativeVerification'], neighbors=frame['neighbors'],
            correspondences=[dict(keypoint=int(key), pointId=int(pid), xy=native_xy[key].tolist(), xyz=byid[pid]['xyz'],
                                  supportingImages=images) for (key, pid), images in zip(matches, support)])
        write_overlay(run/'overlays'/frame['file'], cv2.imread(str(dataset/'images'/frame['file'])), result, xy)
        rows.append(result)
    accepted = sum(r['accepted'] for r in rows)
    localized = sum(r['status'] == 'localized' for r in rows)
    result = dict(model=str(model), component=component['id'], output=str(run), rows=rows,
        testedFrames=len(rows), localizedFrames=localized, acceptedFrames=accepted,
        matchingVersion='frozen-native-bank-v4', bankSHA256=sha256(dataset/'frozen-native-matches.json'),
        ambiguousNativeLandmarkKeys=len(ambiguous),
        frozenSourcesUnchanged=all(sha256(Path(path)) == digest for path, digest in before.items()),
        frozenInputSHA256=before,
        perVideo=[dict(videoId=v, tested=sum(r['videoId'] == v for r in rows),
                       passed=sum(r['videoId'] == v and r['accepted'] for r in rows)) for v in reserved['selectedVideos']],
        policy=bank['policy']+' Pose fitting uses disjoint8px native cells, all remaining3D test residuals retained. Fixed total reserved-frame denominator; unlocalized/unmapped frames do not become passes. This is not physical ground truth.')
    dump(run/'evaluation.json', result)
    if not result['frozenSourcesUnchanged']:
        raise ValueError('Frozen model/source changed during candidate evaluation')
    compact = {k: v for k, v in result.items() if k != 'rows'}
    compact['frames'] = [{k: r.get(k) for k in ('videoId', 'frame', 'status', 'accepted', 'fitInliers', 'testNativePx',
                                               'nativeBankMeasurements', 'candidateMappedMeasurements')} for r in rows]
    dump(run/'summary.json', compact)
    dump(dataset/'latest-evaluation.json', dict(path=str((run/'evaluation.json').relative_to(dataset)), model=str(model)))
    print(json.dumps({k: v for k, v in result.items() if k not in ('rows', 'perVideo')}, indent=2))
    return result


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('dataset', type=Path)
    parser.add_argument('--model', type=Path)
    args = parser.parse_args()
    cv2.setNumThreads(2)
    cv2.setRNGSeed(42)
    if args.model:
        evaluate(args.dataset, args.model)
    else:
        bank = make_bank(args.dataset)
        print(json.dumps(dict(frames=len(bank['frames']), bank=str(args.dataset/'frozen-native-matches.json'))))

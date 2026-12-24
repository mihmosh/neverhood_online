#!/usr/bin/env python3
"""Localize reserved photographs against literal vertices of the final fused cloud."""
import argparse
from collections import defaultdict
import json
from pathlib import Path
import time
import uuid

import cv2
import numpy as np
from scipy.spatial import cKDTree

from world_selected_frozen_check import make_bank, write_overlay
from world_selected_sfm import PROJECT
from world_selected_sfm_holdout import locate
from world_sparse import dump, sha256


def project(vertices, camera):
    q = np.asarray(vertices)@np.asarray(camera['R']).T+camera['t']
    pixels = q@np.asarray(camera['K']).T
    uv = np.full((len(q), 2), np.inf)
    valid = q[:, 2] > 1e-9
    uv[valid] = pixels[valid, :2]/pixels[valid, 2:]
    return uv, q[:, 2]


def visible_index(vertices, camera):
    uv, z = project(vertices, camera)
    inside = (z > 0)&np.isfinite(uv).all(1)&(uv[:, 0] >= 0)&(uv[:, 0] < 320)&(uv[:, 1] >= 0)&(uv[:, 1] < 240)
    ids = np.flatnonzero(inside)
    bins = np.clip(np.rint(uv[ids]).astype(int), [0, 0], [319, 239])
    buffer = np.full((240, 320), np.inf)
    np.minimum.at(buffer, (bins[:, 1], bins[:, 0]), z[ids])
    ids = ids[z[ids] == buffer[bins[:, 1], bins[:, 0]]]
    return dict(tree=cKDTree(uv[ids]), ids=ids, depth=buffer)


def source_consensus(vertices, measurements, cameras, indices, groups):
    candidates = set()
    for m in measurements:
        if m['image'] not in indices:
            continue
        index = indices[m['image']]
        distance, row = index['tree'].query(m['nativeXY'], k=1)
        if np.isfinite(distance) and distance <= 1.5 and row < len(index['ids']):
            candidates.add(int(index['ids'][row]))
    if not candidates:
        return None
    ids = sorted(candidates)
    X = vertices[ids]
    supports, errors = [set() for _ in ids], [[] for _ in ids]
    for m in measurements:
        name = m['image']
        if name not in indices:
            continue
        uv, z = project(X, cameras[name])
        error = np.linalg.norm(uv-np.asarray(m['nativeXY']), axis=1)
        for k in np.flatnonzero((z > 0)&(error <= 1.5)):
            x, y = np.clip(np.rint(uv[k]).astype(int), [0, 0], [319, 239])
            front = indices[name]['depth'][y, x]
            if not np.isfinite(front) or abs(z[k]-front)/front > .03:
                continue
            supports[k].add(groups.get(name, name))
            errors[k].append(float(error[k]))
    order = sorted(range(len(ids)), key=lambda k: (-len(supports[k]), np.mean(errors[k]) if errors[k] else np.inf, ids[k]))
    best = order[0]
    if len(supports[best]) < 2:
        return None
    return dict(point=ids[best], supportingCaptureGroups=sorted(map(str, supports[best])),
                sourceErrors=errors[best])


def evaluate(dataset, dense, reference_cameras=False):
    dataset, dense = Path(dataset), Path(dense).resolve()
    bank = make_bank(dataset)
    manifest = json.loads((dense/'manifest.json').read_text())
    model = Path(manifest['source'])
    snapshot = json.loads((model/'source-snapshot.json').read_text())
    reserved = json.loads((dataset/'manifest.json').read_text())
    seen = {(r['videoId'], r['frame']) for r in snapshot['observations']}
    rgb = {r['rgbSHA256'] for r in snapshot['uniqueImages']}
    if any((r['videoId'], r['frame']) in seen or r['rgbSHA256'] in rgb for r in reserved['observations']):
        raise ValueError('Reserved native frame leaked into dense-model training')
    immutable = [dense/'cloud.npz', dense/'cameras.json', dense/'manifest.json', PROJECT]
    hashes = {str(p): sha256(p) for p in immutable}
    with np.load(dense/'cloud.npz', allow_pickle=False) as archive:
        vertices = np.asarray(archive['vertices'], float)
    camera_rows = json.loads((dense/'cameras.json').read_text())['cameras']
    if reference_cameras:
        if manifest.get('geometry_world_frame') != 'source_camera_world':
            raise ValueError('Full reference-camera testing requires explicitly bound source-world geometry')
        camera_rows = json.loads((model/manifest.get('source_component', 'component-000')/'cameras.json').read_text())['cameras']
    cameras = {c['image']: c for c in camera_rows}
    K = np.asarray(camera_rows[0]['K'])
    if not all(np.array_equal(c['K'], K) for c in camera_rows):
        raise ValueError('Dense validation expects one shared native calibration')
    groups = {}
    if (model/'capture-groups.json').exists():
        group_data = json.loads((model/'capture-groups.json').read_text())['groups']
        image_ids = {c['image']: c.get('image_id') for c in camera_rows}
        for item in manifest['inputs']:
            if image_ids.get(item['image']) is None:
                image_ids[item['image']] = item.get('source_image_id')
        for name, image_id in image_ids.items():
            groups[name] = group_data.get(str(image_id), name)
    needed = {m['image'] for frame in bank['frames'] for m in frame['matches'] if m['image'] in cameras}
    indices = {name: visible_index(vertices, cameras[name]) for name in sorted(needed)}
    run = dataset/'evaluation-runs'/('dense-'+time.strftime('%Y%m%dT%H%M%SZ', time.gmtime())+'-'+uuid.uuid4().hex[:8])
    (run/'overlays').mkdir(parents=True)
    rows = []
    for frame in bank['frames']:
        proposals = defaultdict(list)
        native = np.asarray(frame['xy'], float).reshape(-1, 2)
        for m in frame['matches']:
            proposals[tuple(np.round(native[m['query']], 3))].append(m)
        matches, used = [], set()
        for xy, measurements in sorted(proposals.items()):
            result = source_consensus(vertices, measurements, cameras, indices, groups)
            if result is not None and result['point'] not in used:
                used.add(result['point'])
                result['xy'] = xy
                matches.append(result)
        X = np.asarray([vertices[m['point']] for m in matches]).reshape(-1, 3)
        xy = np.asarray([m['xy'] for m in matches]).reshape(-1, 2)
        result = locate(X, xy, K)
        result.update(videoId=frame['videoId'], frame=frame['frame'], file=frame['file'],
            neighbors=frame['neighbors'], nativeBankMeasurements=len(frame['matches']),
            correspondences=[dict(pointId=m['point'], xyz=vertices[m['point']].tolist(), xy=list(m['xy']),
                                  supportingCaptureGroups=m['supportingCaptureGroups'], sourceErrors=m['sourceErrors']) for m in matches])
        write_overlay(run/'overlays'/frame['file'], cv2.imread(str(dataset/'images'/frame['file'])), result, xy)
        rows.append(result)
    summary = dict(model=str(model), denseModel=str(dense), denseSHA256=hashes[str(dense/'cloud.npz')],
        output=str(run), rows=rows, matchingVersion='frozen-native-bank-literal-dense-vertices-v1',
        bankSHA256=sha256(dataset/'frozen-native-matches.json'), testedFrames=len(rows),
        fullTrainingReferenceCameras=reference_cameras, referenceCameraCount=len(camera_rows),
        localizedFrames=sum(r['status'] == 'localized' for r in rows), acceptedFrames=sum(r['accepted'] for r in rows),
        frozenSourcesUnchanged=all(sha256(Path(p)) == digest for p, digest in hashes.items()), frozenInputSHA256=hashes,
        policy='Tests actual fused vertices, not sparse initializer or pre-fusion depths. Fixed model-independent native correspondence bank. A literal cloud vertex must agree with matched native features in>=2capture groups within1.5nativepx and source z-buffer visibility before target pose fit. No3Dpoints fitted/interpolated and no target test residual filtered. Fit/test use disjoint8px target cells. Conditional localization, not physical ground truth or proof of complete surfaces.')
    if not summary['frozenSourcesUnchanged']:
        raise ValueError('Dense geometry changed during reserved-frame testing')
    dump(run/'evaluation.json', summary)
    compact = {k: v for k, v in summary.items() if k != 'rows'}
    compact['frames'] = [{k: r.get(k) for k in ('videoId', 'frame', 'status', 'accepted', 'testNativePx')} for r in rows]
    dump(run/'summary.json', compact)
    print(json.dumps({k: v for k, v in summary.items() if k not in ('rows', 'frozenInputSHA256')}, indent=2))
    return summary


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('dataset', type=Path)
    parser.add_argument('--dense', type=Path, required=True)
    parser.add_argument('--reference-cameras', action='store_true', help='Use the full training camera model for a source-world-bound inferred cloud')
    args = parser.parse_args()
    cv2.setNumThreads(2)
    cv2.setRNGSeed(42)
    evaluate(args.dataset, args.dense, args.reference_cameras)

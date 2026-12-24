#!/usr/bin/env python3
"""Check native turn videos for literal image scrolling versus camera-model ambiguity."""
from collections import defaultdict
from contextlib import closing
import json
from pathlib import Path
import sqlite3

import cv2
import numpy as np

from world_selected_sfm import GRAPH, SELECTED
from world_selected_sfm_holdout import TRAIN, feature_tables
from world_sparse import dump, stats

DATABASE = TRAIN.parent/'selected-heldout-20261025T121304Z-d329a251/native-descriptor-source.db'

def audit(destination):
    registry = json.loads(GRAPH.read_text())
    turns = {e['videoId'] for e in registry['edges'] if e['kind'] in ('left', 'right') and e['videoId'] in SELECTED}
    snapshot = json.loads((TRAIN/'source-snapshot.json').read_text())
    source = {r['file']: r for r in snapshot['uniqueImages']}
    features = feature_tables(DATABASE)
    with closing(sqlite3.connect(f'file:{DATABASE}?mode=ro&immutable=1', uri=True)) as db:
        ids = {name: iid for iid, name in db.execute('SELECT image_id,name FROM images')}
        raw = {pid: np.frombuffer(data, np.uint32).reshape(n, c) for pid, n, c, data in db.execute('SELECT pair_id,rows,cols,data FROM matches') if n}
    byvideo = defaultdict(list)
    for name, row in source.items():
        for alias in row['aliases']:
            if alias['videoId'] in turns:
                byvideo[alias['videoId']].append((alias['frame'], name))
    rows = []
    for video, entries in sorted(byvideo.items()):
        entries.sort()
        for (fa, na), (fb, nb) in zip(entries, entries[1:]):
            ia, ib = ids[na], ids[nb]
            first, second = sorted((ia, ib))
            matches = raw.get(first*2147483647+second)
            if matches is None or len(matches) < 40:
                continue
            if ia != first:
                matches = matches[:, ::-1]
            a, b = features[na][0][matches[:, 0]], features[nb][0][matches[:, 1]]
            joint = np.column_stack((a, b))
            _, keep = np.unique(joint, axis=0, return_index=True)
            a, b = a[keep], b[keep]
            H, mask = cv2.findHomography(a, b, cv2.RANSAC, 1.)
            if H is None or int(mask.sum()) < 30:
                continue
            a, b = a[mask.ravel().astype(bool)], b[mask.ravel().astype(bool)]
            shift = np.median(b[::2]-a[::2], axis=0)
            error = np.linalg.norm(a[1::2]+shift-b[1::2], axis=1)
            M = np.linalg.lstsq(np.column_stack((a[::2], np.ones(len(a[::2])))), b[::2], rcond=None)[0]
            affine = np.linalg.norm(np.column_stack((a[1::2], np.ones(len(a[1::2]))))@M-b[1::2], axis=1)
            image = cv2.imread(source[na]['aliases'][0]['path'])
            target = cv2.imread(source[nb]['aliases'][0]['path'])
            transform = np.array([[1., 0, shift[0]], [0, 1., shift[1]]])
            warped = cv2.warpAffine(image, transform, (320, 240), flags=cv2.INTER_LINEAR)
            valid = cv2.warpAffine(np.ones((240, 320), np.uint8), transform, (320, 240), flags=cv2.INTER_NEAREST).astype(bool)
            gray = cv2.cvtColor(target, cv2.COLOR_BGR2GRAY).astype(float)
            texture = np.abs(gray-cv2.GaussianBlur(gray, (3, 3), 0)) > 2
            valid &= np.any(warped != 0, axis=-1)&np.any(target != 0, axis=-1)&texture
            exact = float(np.mean(np.all(warped[valid] == target[valid], axis=-1))) if valid.any() else None
            rows.append(dict(videoId=video, frames=[fa, fb], nativeMatches=len(a), translation=shift.tolist(),
                translationEvalNativePx=stats(error), affineEvalNativePx=stats(affine), affine=M.T.tolist(),
                texturedComparedPixels=int(valid.sum()), exactRGBFractionAfterTranslation=exact,
                meanAbsRGBDifference=float(np.mean(np.abs(warped[valid].astype(float)-target[valid]))) if valid.any() else None))
    result = dict(rows=rows, evaluatedPairs=len(rows), turnVideos=len({r['videoId'] for r in rows}),
        translationMedianNativePx=stats([r['translationEvalNativePx']['median'] for r in rows]),
        translationExactRGBFraction=stats([r['exactRGBFractionAfterTranslation'] for r in rows if r['exactRGBFractionAfterTranslation'] is not None]),
        literalCopyCandidates=[r for r in rows if r['exactRGBFractionAfterTranslation'] is not None and r['exactRGBFractionAfterTranslation'] >= .9 and r['texturedComparedPixels'] >= 3000],
        policy='Image-only diagnostic. H-supported physical XY pairs deduplicated before alternating fit/eval. Literal scrolling requires90% exact textured native RGB after one translation; near-affine feature motion alone is not proof of cylindrical or orthographic rendering.')
    dump(destination, result)
    print(json.dumps({k: v for k, v in result.items() if k != 'rows'}, indent=2))
    return result


if __name__ == '__main__':
    cv2.setNumThreads(2)
    cv2.setRNGSeed(42)
    audit(Path('/tmp/kilo/selected-native-pan-motion.json'))

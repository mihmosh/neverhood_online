#!/usr/bin/env python3
"""Check that independently certified near-identical native views have one pose."""
import argparse
from collections import defaultdict
import json
from pathlib import Path

import cv2
import numpy as np

from world_selected_sfm_holdout import feature_tables
from world_sparse import dump, stats


def audit(model, features, destination):
    model = Path(model)
    report = json.loads((model/'report.json').read_text())
    root = max(report['components'], key=lambda c: c['cameras'])
    folder = model/root['path']
    cameras = json.loads((folder/'cameras.json').read_text())['cameras']
    snapshot = json.loads((model/'source-snapshot.json').read_text())
    paths = {s['file']: Path(s['aliases'][0]['path']) for s in snapshot['uniqueImages']}
    depths = defaultdict(list)
    for p in json.loads((folder/'points.json').read_text()):
        for o in p['observations']:
            depths[o['image']].append(o['depth'])
    descriptors = feature_tables(features)
    images, thumbs = {}, {}
    for camera in cameras:
        name = camera['image']
        images[name] = cv2.imread(str(paths[name]))
        thumbs[name] = cv2.resize(images[name], (40, 30)).astype(np.int16)
    matcher = cv2.BFMatcher(cv2.NORM_L2)
    rows = []
    for i, a in enumerate(cameras):
        for b in cameras[i+1:]:
            na, nb = a['image'], b['image']
            if np.mean(np.abs(thumbs[na]-thumbs[nb])) > 4:
                continue
            aa, bb = images[na], images[nb]
            equality = float(np.mean(np.all(aa == bb, axis=-1)))
            visible = float(np.mean(np.any(aa != 0, axis=-1) & np.any(bb != 0, axis=-1)))
            if equality < .9 or visible < .5:
                continue
            xa, da = descriptors[na]
            xb, db = descriptors[nb]
            if min(len(da), len(db)) < 2:
                continue
            reverse = {m.queryIdx: m.trainIdx for m, n in matcher.knnMatch(db, da, k=2) if m.distance < .75*n.distance}
            pairs = [m for m, n in matcher.knnMatch(da, db, k=2)
                     if m.distance < .75*n.distance and reverse.get(m.trainIdx) == m.queryIdx]
            if len(pairs) < 16:
                continue
            p, q = np.array([xa[m.queryIdx] for m in pairs]), np.array([xb[m.trainIdx] for m in pairs])
            distances = np.linalg.norm(p-q, axis=1)
            support = float(np.prod(np.ptp(p, axis=0))/320/240)
            if np.median(distances) > .5 or np.percentile(distances, 90) > 1.5 or support < .4:
                continue
            Ra, Rb = np.asarray(a['R']), np.asarray(b['R'])
            rotation = float(np.degrees(np.arccos(np.clip((np.trace(Ra@Rb.T)-1)/2, -1, 1))))
            ca, cb = -Ra.T@a['t'], -Rb.T@b['t']
            scale = np.mean([np.median(depths[na]), np.median(depths[nb])]) if depths[na] and depths[nb] else None
            relative = float(np.linalg.norm(ca-cb)/scale) if scale and scale > 0 else None
            rows.append(dict(images=[na, nb], nativeRGBEquality=equality, visibleFraction=visible,
                mutualMatches=len(pairs), nativeMedianDisplacement=float(np.median(distances)), nativeBBoxFraction=support,
                rotationDegrees=rotation, relativeCenterDistance=relative,
                accepted=bool(relative is not None and rotation <= 1 and relative <= .02)))
    result = dict(component=root['id'], pairs=rows, supportedPairs=len(rows),
                  passedPairs=sum(r['accepted'] for r in rows),
                  rotationDegrees=stats([r['rotationDegrees'] for r in rows]),
                  centerRelativeToDepth=stats([r['relativeCenterDistance'] for r in rows if r['relativeCenterDistance'] is not None]),
                  policy='Native RGB equality>=90%, visible>=50%, mutualSIFT>=16, native matching shift<=.5px median/1.5pxp90 and bbox>=40% certify repeated capture BEFORE checking poses. Geometry thresholds1degree and2%depth.')
    dump(destination, result)
    print(json.dumps({k: v for k, v in result.items() if k != 'pairs'}, indent=2))
    return result


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('model', type=Path)
    parser.add_argument('--features', type=Path, required=True)
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args()
    cv2.setNumThreads(2)
    audit(args.model, args.features, args.output)

#!/usr/bin/env python3
"""Test a candidate against camera captures certified equal from native pixels."""
import argparse
from collections import defaultdict
import json
from pathlib import Path

import numpy as np

from world_selected_sfm import DATA
from world_sparse import dump, stats

CERTIFICATES = DATA/'selected-heldout-20261025T121304Z-d329a251/capture-audit.json'


def projected(points, camera):
    q = points@np.asarray(camera['R']).T+camera['t']
    uvw = q@np.asarray(camera['K']).T
    return uvw[:, :2]/uvw[:, 2:], q[:, 2] > 0


def audit(model, output):
    model = Path(model)
    report = json.loads((model/'report.json').read_text())
    component = max(report['components'], key=lambda c: c['cameras'])
    root = model/component['path']
    cameras = {c['image']: c for c in json.loads((root/'cameras.json').read_text())['cameras']}
    points = json.loads((root/'points.json').read_text())
    memberships = defaultdict(set)
    for i, point in enumerate(points):
        for ob in point['observations']:
            memberships[ob['image']].add(i)
    xyz = np.array([p['xyz'] for p in points])
    rows = []
    for certificate in json.loads(CERTIFICATES.read_text())['pairs']:
        a, b = certificate['images']
        if a not in cameras or b not in cameras:
            rows.append(dict(images=[a, b], status='missing_camera'))
            continue
        selected = sorted(memberships[a]|memberships[b])
        if len(selected) < 30:
            rows.append(dict(images=[a, b], status='insufficient_world_support', points=len(selected)))
            continue
        ua, pa = projected(xyz[selected], cameras[a])
        ub, pb = projected(xyz[selected], cameras[b])
        valid = pa&pb&np.isfinite(ua).all(1)&np.isfinite(ub).all(1)
        errors = np.linalg.norm(ua[valid]-ub[valid], axis=1)
        spread = stats(errors)
        passed = bool(valid.mean() >= .99 and len(errors) and spread['median'] <= .5 and spread['p90'] <= 1.5)
        rows.append(dict(images=[a, b], points=len(selected), positiveInBothFraction=float(valid.mean()),
                         nativeProjectionDifference=spread, accepted=passed, status='passed' if passed else 'failed'))
    result = dict(model=str(model), pairs=rows, certificates=len(rows),
        passed=sum(r['status'] == 'passed' for r in rows), failed=sum(r['status'] == 'failed' for r in rows),
        unscorable=sum(r['status'] not in ('passed', 'failed') for r in rows),
        policy='Certificates were selected solely by nativeRGB/SIFT identity before testing candidate geometry. Same world points must project to the same native pixels in these two captures. No geometry changes or target-frame pose fitting.')
    dump(output, result)
    print(json.dumps({k: v for k, v in result.items() if k != 'pairs'}, indent=2))
    return result


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('model', type=Path)
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args()
    audit(args.model, args.output)

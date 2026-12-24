#!/usr/bin/env python3
"""Measure inferred temporal rotations and navigation-cycle winding, without forcing a prior."""
import argparse
from collections import defaultdict
import json
from pathlib import Path

import numpy as np

from world_selected_sfm import GRAPH, SELECTED
from world_sparse import dump, stats


def audit(model, output):
    model = Path(model)
    report = json.loads((model/'report.json').read_text())
    component = max(report['components'], key=lambda c: c['cameras'])
    cameras = json.loads((model/component['path']/'cameras.json').read_text())['cameras']
    up = -np.median(np.array([c['R'][1] for c in cameras]), axis=0)
    up /= np.linalg.norm(up)
    movies = defaultdict(list)
    for camera in cameras:
        for alias in camera['aliases']:
            movies[alias['videoId']].append((alias['frame'], camera))
    motion = {}
    for video, entries in movies.items():
        entries.sort(key=lambda r: r[0])
        yaw, changes = 0., []
        for (fa, a), (fb, b) in zip(entries, entries[1:]):
            if fa == fb:
                continue
            Ra, Rb = np.array(a['R']), np.array(b['R'])
            x, y = Ra[2]-up*(up@Ra[2]), Rb[2]-up*(up@Rb[2])
            if min(np.linalg.norm(x), np.linalg.norm(y)) < .1:
                continue
            x, y = x/np.linalg.norm(x), y/np.linalg.norm(y)
            delta = float(np.degrees(np.arctan2(up@np.cross(x, y), np.clip(x@y, -1, 1))))
            angle = float(np.degrees(np.arccos(np.clip((np.trace(Ra@Rb.T)-1)/2, -1, 1))))
            yaw += delta
            changes.append(dict(frames=[fa, fb], yawDegrees=delta, rotationDegrees=angle,
                                degreesPerNativeFrame=angle/(fb-fa)))
        motion[video] = dict(yawDegrees=yaw, changes=changes, cameras=len(entries))
    graph = json.loads(GRAPH.read_text())
    right = {e['from']: e for e in graph['edges'] if e['kind'] == 'right' and e['videoId'] in SELECTED}
    seen, cycles = set(), []
    for start in sorted(right):
        if start in seen:
            continue
        node, edges = start, []
        while node in right and node not in seen:
            seen.add(node)
            edge = right[node]
            edges.append(edge)
            node = edge['to']
        if node != start or not edges:
            continue
        values = [motion[e['videoId']]['yawDegrees'] for e in edges if e['videoId'] in motion]
        if len(values) != len(edges):
            continue
        total = float(sum(values))
        cycles.append(dict(nodes=[e['from'] for e in edges], videos=[e['videoId'] for e in edges],
                           movieYawDegrees=values, totalYawDegrees=total, inferredYawWinding=round(total/360)))
    changes = [dict(videoId=v, **r) for v, movie in motion.items() for r in movie['changes']]
    result = dict(model=str(model), upAxis=up.tolist(), navigationRightCycles=cycles,
        frameRotationDegrees=stats([r['rotationDegrees'] for r in changes]),
        largestTemporalRotations=sorted(changes, key=lambda r: -r['degreesPerNativeFrame'])[:20],
        movieMotion=motion, policy='Read-only diagnostic. Navigation direction is an engine action label, not a measured optical angle. Winding is measured from inferred poses, not forced to a prescribed answer.')
    dump(output, result)
    print(json.dumps({k: v for k, v in result.items() if k not in ('movieMotion', 'largestTemporalRotations')}, indent=2))
    print(json.dumps(result['largestTemporalRotations'][:5], indent=2))


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('model', type=Path)
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args()
    audit(args.model, args.output)

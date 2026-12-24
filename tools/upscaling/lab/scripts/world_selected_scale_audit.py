#!/usr/bin/env python3
"""Find exact independent scale gauges hidden inside a connected SfM support graph."""
import argparse
import json
from pathlib import Path

import numpy as np

from world_sparse import dump


def support_graph(points, cameras):
    graph = {('c', c['image']): set() for c in cameras}
    for point in points:
        node = ('p', point['id'])
        graph[node] = set()
        for ob in point['observations']:
            image = ('c', ob['image'])
            if image not in graph:
                raise ValueError('Accepted observation refers to an unexported camera')
            graph[node].add(image)
            graph[image].add(node)
    return graph


def scale_cuts(graph, min_points=20, min_cameras=2):
    discovery, low, parent, end, ordered, cuts, components = {}, {}, {}, {}, [], [], []
    for root in graph:
        if root in discovery:
            continue
        begin = len(ordered)
        discovery[root] = low[root] = len(ordered)
        ordered.append(root)
        stack = [(root, iter(graph[root]))]
        local_cuts = []
        while stack:
            node, neighbors = stack[-1]
            other = next(neighbors, None)
            if other is not None:
                if other not in discovery:
                    parent[other] = node
                    discovery[other] = low[other] = len(ordered)
                    ordered.append(other)
                    stack.append((other, iter(graph[other])))
                elif parent.get(node) != other:
                    low[node] = min(low[node], discovery[other])
                continue
            stack.pop()
            end[node] = len(ordered)
            if node in parent:
                p = parent[node]
                low[p] = min(low[p], low[node])
                if low[node] >= discovery[p]:
                    local_cuts.append((p, node))
        finish = len(ordered)
        components.append((begin, finish))
        cuts.extend((p, child, begin, finish) for p, child in local_cuts)
    cameras = np.cumsum([0]+[int(n[0] == 'c') for n in ordered])
    points = np.cumsum([0]+[int(n[0] == 'p') for n in ordered])
    result = []
    for node, child, begin, finish in cuts:
        a, b = discovery[child], end[child]
        nc, np_ = int(cameras[b]-cameras[a]), int(points[b]-points[a])
        oc = int(cameras[finish]-cameras[begin])-nc-int(node[0] == 'c')
        op = int(points[finish]-points[begin])-np_-int(node[0] == 'p')
        if min(nc, oc) >= min_cameras and min(np_, op) >= min_points:
            result.append(dict(anchor=list(node), branchCameras=nc, branchPoints=np_, outsideCameras=oc,
                               outsidePoints=op, branchNodes=ordered[a:b]))
    result.sort(key=lambda r: -min(r['branchPoints'], r['outsidePoints']))
    return result, [dict(cameras=int(cameras[b]-cameras[a]), points=int(points[b]-points[a])) for a, b in components]


def scale_witness(points, cameras, cut, scale=2.):
    byimage = {c['image']: c for c in cameras}
    bypoint = {p['id']: p for p in points}
    kind, identity = cut['anchor']
    anchor = np.asarray(byimage[identity]['center'] if kind == 'c' else bypoint[identity]['xyz'])
    selected = set(cut['branchNodes'])
    errors, shifts = [], []
    for point in points:
        X = np.asarray(point['xyz'])
        moved_X = anchor+scale*(X-anchor) if ('p', point['id']) in selected else X
        for ob in point['observations']:
            c = byimage[ob['image']]
            R, K, C = np.asarray(c['R']), np.asarray(c['K']), np.asarray(c['center'])
            moved_C = anchor+scale*(C-anchor) if ('c', c['image']) in selected else C
            q, q2 = K@(R@(X-C)), K@(R@(moved_X-moved_C))
            errors.append(float(np.linalg.norm(q[:2]/q[2]-q2[:2]/q2[2])))
            if ('c', c['image']) in selected:
                shifts.append(float(np.linalg.norm(moved_C-C)))
    return dict(branchScaleFactor=scale, checkedNativeObservations=len(errors),
                maxNativeProjectionChange=float(max(errors)), maxCameraDisplacement=float(max(shifts)),
                interpretation='An entire branch changes size while all image predictions remain unchanged; shared coordinates are not a uniquely measured relative scale.')


def audit(model, output):
    model = Path(model)
    report = json.loads((model/'report.json').read_text())
    component = max(report['components'], key=lambda c: c['cameras'])
    root = model/component['path']
    points = json.loads((root/'points.json').read_text())
    cameras = json.loads((root/'cameras.json').read_text())['cameras']
    cuts, components = scale_cuts(support_graph(points, cameras))
    result = dict(model=str(model), supportComponents=components, exactLargeScaleCutCount=len(cuts),
        cuts=[{k: v for k, v in c.items() if k != 'branchNodes'} for c in cuts],
        exactWitness=scale_witness(points, cameras, cuts[0]) if cuts else None,
        policy='Necessary structural observability check, not a full bearing-rigidity certificate. No detected cut does not prove correct metric geometry. No model files changed.')
    dump(output, result)
    print(json.dumps(result, indent=2))
    return result


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('model', type=Path)
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args()
    audit(args.model, args.output)

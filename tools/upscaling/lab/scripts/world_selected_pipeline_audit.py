#!/usr/bin/env python3
"""Locate selected-zone shape degeneration before deciding which stage to rerun."""
import argparse
import json
from pathlib import Path

import numpy as np

from world_sparse import dump, stats

WORLD = Path(__file__).resolve().parents[1]/'data/world-reconstruction'
SPARSE = WORLD/'selected-sfm-global-20261025T121003Z-a20cf1f9'
DENSE = WORLD/'selected-dense-20261025T122249Z-679b153d'


def shape(points):
    points = np.asarray(points, dtype=float)
    center = points.mean(0)
    values, axes = np.linalg.eigh(np.cov(points-center, rowvar=False))
    coordinates = (points-center)@axes[:, ::-1]
    extent = np.quantile(coordinates, .99, axis=0)-np.quantile(coordinates, .01, axis=0)
    return dict(count=len(points), center=center.tolist(), principalVarianceFraction=(values[::-1]/values.sum()).tolist(),
                principalExtents99Minus1=extent.tolist(), relativeExtents=(extent/extent[0]).tolist())


def audit(destination):
    sparse = json.loads((SPARSE/'component-000/points.json').read_text())
    cameras = json.loads((SPARSE/'component-000/cameras.json').read_text())['cameras']
    report = json.loads((DENSE/'report.json').read_text())
    neighbors = json.loads((DENSE/'neighbors.json').read_text())
    with np.load(DENSE/'cloud.npz') as raw:
        dense = np.asarray(raw['vertices'])
    with np.load(DENSE/'validated-samples.npz') as raw:
        unfused = np.asarray(raw['vertices'])
    results = []
    all_steps = []
    for row in report['views']:
        i = row['index']
        path = DENSE/'depths'/f'{i:03d}-raw.npz'
        if not path.exists():
            continue
        lo, hi = row['depth_interval']
        planes = 1/np.linspace(1/lo, 1/hi, report['params']['planes'])
        with np.load(path) as raw:
            depth, texture, cost, photo = [np.asarray(raw[k]) for k in ('depth', 'texture', 'cost', 'photometric_valid')]
        with np.load(DENSE/'depths'/f'{i:03d}-validated.npz') as raw:
            valid = np.asarray(raw['supported'])
        winner = np.argmin(np.abs(depth[..., None]-planes), axis=-1)
        step = (planes[np.clip(winner+1, 0, len(planes)-1)]-planes[np.clip(winner-1, 0, len(planes)-1)])/2/depth
        all_steps.extend(step[valid].tolist())
        textured = texture > report['params']['min_texture']
        boundary = (winner == 0)|(winner == len(planes)-1)
        evidence = [e for e in neighbors['candidate_overlap'] if i in e['images'] and any(j in e['images'] for j in row['neighbors'])]
        results.append(dict(index=i, image=row['image'], videoIds=row['videoIds'], depthRatio=hi/lo,
            acceptedPixels=int(valid.sum()), discreteAcceptedDepthLevels=int(len(np.unique(depth[valid]))),
            acceptedRelativePlaneStep=stats(step[valid]),
            acceptedCoarserThan3PercentFraction=float(np.mean(step[valid] > .03)) if valid.any() else None,
            texturedPixels=int(textured.sum()), intervalBoundaryTexturedPixels=int((textured&boundary).sum()),
            lowCostBoundaryTexturedPixels=int((textured&boundary&(cost < .5)).sum()),
            neighborParallaxDegrees=[e['median_parallax_deg'] for e in evidence]))
    result = dict(sparseShape=shape([p['xyz'] for p in sparse]), cameraShape=shape([c['center'] for c in cameras]),
                  denseUnfusedShape=shape(unfused), denseFusedShape=shape(dense),
                  allAcceptedRelativePlaneStep=stats(all_steps),
                  acceptedStepsOver3PercentFraction=float(np.mean(np.asarray(all_steps) > .03)),
                  views=results,
                  interpretation='Shape ratios locate where degeneration first exists; they do not certify physical ground truth. Depth steps measure pre-fusion quantization, not added geometry.')
    dump(destination, result)
    print(json.dumps({k: v for k, v in result.items() if k != 'views'}, indent=2))
    return result


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args()
    audit(args.output)

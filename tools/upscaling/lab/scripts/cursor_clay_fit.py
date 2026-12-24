#!/usr/bin/env python3
"""Fit low-dimensional true cone/sausage parameters to reference alpha targets.

Images enter the objective only. The geometry generator accepts no image data.
Projection uses convex hulls of each volume, then validates actual Blender renders.
"""
import argparse
import hashlib
import json
import time
from pathlib import Path

import numpy as np
from PIL import Image, ImageDraw
from scipy.optimize import differential_evolution, minimize
from scipy.spatial import ConvexHull
from scipy import ndimage

from cursor_clay_geometry import NAMES, INITIAL, BOUNDS, surfaces

ROOT = Path(__file__).resolve().parents[1]
OUT = ROOT / 'data/cursor-study/blender-sculpt/fitted-v2'
SCALE = 4


def project(parameters, scale=SCALE):
    raster_scale=scale*2
    mask = Image.new('L', (32*raster_scale, 32*raster_scale))
    draw = ImageDraw.Draw(mask)
    for vertices, _ in surfaces(parameters, sides=32, rings=12, include_faces=False):
        sections=(vertices[:,:2]*raster_scale).reshape(-1,32,2)
        # Local hulls project each actual loft segment. A global hull falsely
        # fills the inward curve of a pinched cone or a bent sausage.
        for i in range(len(sections)-1):
            points=np.vstack([sections[i],sections[i+1]])
            hull=ConvexHull(points)
            draw.polygon([tuple(p) for p in points[hull.vertices]],fill=255)
    mask=mask.resize((32*scale,32*scale),Image.Resampling.BOX)
    return np.array(mask, dtype=float)/255


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--iterations', type=int, default=140)
    parser.add_argument('--refine',action='store_true')
    args = parser.parse_args()
    OUT.mkdir(parents=True, exist_ok=True)
    report = {'method': 'Parameter fitting of full round cone and tapered sausage; images only in objective',
        'parameterNames': NAMES, 'geometryGeneratorSHA256': hashlib.sha256(
            (ROOT/'scripts/cursor_clay_geometry.py').read_bytes()).hexdigest(), 'frames': []}
    started = time.monotonic()
    existing=json.loads((OUT/'fit-parameters.json').read_text()) if args.refine else None
    if existing:
        (OUT/'fit-convex-approximation.json').write_text(json.dumps(existing,indent=2)+'\n')
    previous = None
    for frame in range(3):
        path = ROOT / f'data/cursor-study/sheets/6520a400/r4-f{frame}-native.png'
        native = Image.open(path).convert('RGBA')
        target = np.array(native.getchannel('A').resize((128,128), Image.Resampling.NEAREST)) > 127
        edge = target ^ ndimage.binary_erosion(target)
        outside_distance = ndimage.distance_transform_edt(~target)
        inside_distance = ndimage.distance_transform_edt(target)
        weight = 1+np.minimum(outside_distance+inside_distance, 12)*.1
        best = [float('inf'), None, 0.]
        count = [0]

        def objective(x):
            prediction = project(x) > .5
            union = (prediction | target).sum()
            iou = (prediction & target).sum()/union
            mismatch = (np.not_equal(prediction, target)*weight).sum()/target.sum()
            # A physically widening shaft is a structural constraint, not a
            # fitted 2D mask. Keep its end larger even when the objective disagrees.
            widening = max(0, x[15]*1.12-x[16])**2
            loss = (1-iou)+.3*mismatch+2*widening
            count[0] += 1
            if loss < best[0]:
                best[:] = [float(loss), x.copy(), float(iou)]
            return loss

        bounds = list(BOUNDS)
        if existing:
            initial=existing['frames'][frame]['values']
            widths=[.7,.7,1.5,1.5,2.5,1.5,.6,1.5,1.5,.7,1.5,1.5,1.3,1.3,2.5,1.2,1.2,.8,1.5,1.5,.3]
            bounds=[(max(lo,x-w),min(hi,x+w)) for (lo,hi),x,w in zip(BOUNDS,initial,widths)]
        elif previous is None:
            initial = INITIAL
        else:
            initial = previous
            # Per-pose clay motions stay close to the common sculpt, instead of
            # becoming three unrelated unconstrained silhouettes.
            widths = [1,1,1.2,1.2,2,1,.3,1,1,.4,1.2,1.2,1,1,2,.8,.8,.5,1,1,.2]
            bounds = [(max(lo, x-w), min(hi, x+w)) for (lo,hi), x,w in zip(BOUNDS, previous, widths)]
        def progress(x, convergence):
            if count[0]//147%10==0:
                print(f'f{frame}: evaluations={count[0]} bestIoU={best[2]:.5f} loss={best[0]:.5f}', flush=True)
        result = differential_evolution(objective, bounds, x0=initial, seed=41+frame,
            maxiter=args.iterations, popsize=7, polish=False, updating='immediate', callback=progress)
        result = minimize(objective, best[1], method='Powell', bounds=bounds,
            options={'maxiter': 45, 'xtol': .003, 'ftol': .00002})
        parameters = best[1]
        previous = parameters
        mask = Image.fromarray(np.uint8(project(parameters)*255))
        mask.save(OUT / f'f{frame}-projected-mask.png')
        record = {'ordinal': frame, 'sourceSHA256': hashlib.sha256(path.read_bytes()).hexdigest(),
            'parameters': dict(zip(NAMES, map(float, parameters))), 'values': list(map(float, parameters)),
            'projectedIoU': best[2], 'objective': best[0], 'evaluations': count[0]}
        report['frames'].append(record)
        report['seconds'] = time.monotonic()-started
        (OUT/'fit-parameters.json').write_text(json.dumps(report, indent=2)+'\n')
        print('FRAME_DONE', json.dumps(record), flush=True)


if __name__ == '__main__':
    main()

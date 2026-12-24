#!/usr/bin/env python3
"""Infer private closed rounded volumes from native alpha; depth is authored."""
import hashlib
import argparse
import importlib.metadata
import json
from pathlib import Path

import numpy as np
from PIL import Image
from scipy import ndimage
from skimage.measure import marching_cubes

ROOT = Path(__file__).resolve().parents[1]
OUT = ROOT / 'data/cursor-study/blender-r4'


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--refined', action='store_true')
    args = parser.parse_args()
    OUT.mkdir(parents=True, exist_ok=True)
    poses = []
    step = .25
    xy = np.arange(-1, 33 + step / 2, step)
    yy, xx = np.meshgrid(xy, xy, indexing='ij')
    coords = [yy - .5, xx - .5]
    zz = np.arange(-6, 6 + step / 2, step)
    for frame in range(3):
        path = ROOT / f'data/cursor-study/sheets/6520a400/r4-f{frame}-native.png'
        source = np.array(Image.open(path).convert('RGBA'))
        mask = source[:, :, 3] > 0
        sdf = ndimage.distance_transform_edt(mask) - ndimage.distance_transform_edt(~mask)
        sdf = ndimage.gaussian_filter(sdf, .8 if args.refined else .35)
        distance = ndimage.map_coordinates(sdf, coords, order=3, mode='nearest')
        nearest = ndimage.distance_transform_edt(~mask, return_distances=False, return_indices=True)
        rgb = source[:, :, :3].astype(float) / 255
        rgb[~mask] = rgb[tuple(nearest[:, ~mask])]
        rgb = ndimage.gaussian_filter(rgb, (.55, .55, 0))
        lightness = rgb @ np.array([.2126, .7152, .0722])
        pale = ndimage.map_coordinates(lightness, coords, order=3, mode='nearest')
        # A rounded lenticular volume, thicker under the pale masses. No original
        # 3D depth exists: this is a deliberately testable reconstruction hypothesis.
        gain = 1.55 if args.refined else 1.25 + .55 * np.clip(pale, 0, 1)
        gain = np.broadcast_to(gain, distance.shape)
        field = distance[None, :, :] - (zz[:, None, None] / gain[None, :, :]) ** 2
        vertices, faces, _, _ = marching_cubes(field.astype(np.float32), 0, spacing=(step,) * 3)
        vertices += np.array([zz[0], xy[0], xy[0]])
        vcolor = np.stack([ndimage.map_coordinates(rgb[:, :, c],
            [vertices[:, 1] - .5, vertices[:, 2] - .5], order=1, mode='nearest') for c in range(3)], axis=1)
        positions = np.stack([vertices[:, 2] - 16, 16 - vertices[:, 1], vertices[:, 0]], axis=1)
        edge = np.sort(np.concatenate([faces[:, [0, 1]], faces[:, [1, 2]], faces[:, [2, 0]]]), axis=1)
        counts = np.unique(edge, axis=0, return_counts=True)[1]
        assert np.all(counts == 2), 'Mesh must be closed, every edge incident to two faces'
        poses.append({'ordinal': frame, 'source': str(path.relative_to(ROOT)),
            'sourceSHA256': hashlib.sha256(path.read_bytes()).hexdigest(),
            'vertices': np.round(positions, 5).tolist(), 'faces': faces.tolist(),
            'sourceColorsSRGB': np.round(vcolor, 5).tolist(), 'closedManifoldEdges': True})
        print(f'f{frame}: {len(vertices)} vertices, {len(faces)} triangles, closed edges')
    payload = {'resource': '6520a400', 'row': 4, 'logicalSize': [32, 32], 'hotspot': [3, 7],
        'depth': ('Authored symmetric rounded volume from smoothed alpha only; no source RGB depth guidance'
            if args.refined else 'Authored symmetric rounded volume from alpha SDF with source-luminance thickness guidance'),
        'silhouetteSmoothingSigmaLogicalPixels': .8 if args.refined else .35,
        'stepLogicalPixels': step, 'poses': poses,
        'dependencies': {p: importlib.metadata.version(p) for p in ('numpy', 'scipy', 'pillow', 'scikit-image', 'mcp')}}
    (OUT / ('geometry-refined.json' if args.refined else 'geometry.json')).write_text(json.dumps(payload, separators=(',', ':')) + '\n')


if __name__ == '__main__':
    main()

#!/usr/bin/env python3
"""Verify saved neural candidates and measure straight-lever boundary waviness."""
import argparse
import json
from pathlib import Path

import numpy as np
from PIL import Image
from scipy import ndimage

from room_baselines import digest, mask_metrics, upscale

ROOT = Path(__file__).resolve().parents[1]


def edge_waviness(image, fit):
    start = np.array(fit['shaftStartSourcePx'])
    end = np.array(fit['shaftEndSourcePx'])
    axis = (end - start) / np.linalg.norm(end - start)
    normal = np.array([-axis[1], axis[0]])
    t = np.linspace(.2, .7, 80)
    offset = np.linspace(-5, 5, 1001)
    centers = start + t[:, None] * (end - start)
    points = centers[:, None, :] + offset[None, :, None] * normal
    alpha = np.asarray(image.getchannel('A')).astype(float)
    samples = ndimage.map_coordinates(alpha, [points[:, :, 1] * 4 - .5, points[:, :, 0] * 4 - .5],
                                      order=1, mode='constant')
    edges = []
    for row in samples:
        visible = np.flatnonzero(row >= 127.5)
        if not len(visible) or visible[0] == 0 or visible[-1] == len(row) - 1:
            return {'rmsOutputPx': None, 'note': 'Could not isolate both shaft edges'}
        boundaries = []
        for i, j in [(visible[0] - 1, visible[0]), (visible[-1], visible[-1] + 1)]:
            fraction = (127.5 - row[i]) / (row[j] - row[i])
            boundaries.append((offset[i] + fraction * (offset[j] - offset[i])) * 4)
        edges.append(boundaries)
    edges = np.array(edges)
    rms = []
    for side in range(2):
        residual = edges[:, side] - np.polyval(np.polyfit(t, edges[:, side], 1), t)
        rms.append(float(np.sqrt(np.mean(residual ** 2))))
    return {'rmsOutputPx': float(np.mean(rms)), 'eachSideRmsOutputPx': rms,
            'note': 'Middle shaft edges, alpha=0.5 crossing, linear trend removed; straight-lever diagnostic only'}


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--run', default='neural-v1')
    args = parser.parse_args()
    if not args.run or any(c not in 'abcdefghijklmnopqrstuvwxyz0123456789-_' for c in args.run):
        parser.error('Invalid run name')
    base = ROOT / 'data/room-baselines'
    output = base / args.run
    report = json.loads((output / 'manifest.json').read_text())
    input_file = base / 'inputs/manifest.json'
    assert digest(input_file) == report['inputManifestSHA256']
    inputs = json.loads(input_file.read_text())
    sources = {e['frame']: e for e in inputs['entries'] if e['alpha'] != 'opaque'}
    fits = {r['frame']: r['structuralFit'] for r in report['entries'] if r['structuralFit']}
    summary = {}
    records = []
    seen = set()
    for record in report['entries']:
        key = (record['frame'], record['variant'])
        assert key not in seen
        seen.add(key)
        file = (output / record['file']).resolve()
        assert file.is_relative_to(output.resolve()) and digest(file) == record['sha256']
        source = sources[record['frame']]
        source_file = base / 'inputs' / source['file']
        assert digest(source_file) == source['sha256'] == record['inputSHA256']
        assert source['metadata'] == record['metadata'] and source['placement'] == record['placement']
        candidate = Image.open(file).convert('RGBA')
        assert candidate.size == (source['width'] * 4, source['height'] * 4)
        reference = upscale(Image.open(source_file), 'nearest')
        assert mask_metrics(reference, candidate) == record['metrics']
        metric = edge_waviness(candidate, fits[record['frame']])
        records.append({'frame': record['frame'], 'variant': record['variant'], **metric})
        if metric['rmsOutputPx'] is not None:
            summary.setdefault(record['variant'], []).append(metric['rmsOutputPx'])
    variants = {r['variant'] for r in report['entries']}
    expected_frames = sorted({r['frame'] for r in report['entries']})
    assert seen == {(frame, variant) for frame in expected_frames for variant in variants}
    with Image.open(output / 'animation.webp') as animation:
        assert animation.n_frames == len(expected_frames)
        for i, frame in enumerate(expected_frames):
            animation.seek(i)
            animation.load()
            assert animation.info['duration'] == sources[frame]['metadata']['durationTicks'] * 41
    result = {'verifiedPNGs': len(seen), 'verifiedFrames': len(expected_frames),
              'meanShaftEdgeWavinessOutputPx': {v: round(float(np.mean(values)), 4) for v, values in summary.items()},
              'diagnostics': records}
    (output / 'verification.json').write_text(json.dumps(result, indent=2) + '\n')
    print(json.dumps({k: v for k, v in result.items() if k != 'diagnostics'}, indent=2))


if __name__ == '__main__':
    main()

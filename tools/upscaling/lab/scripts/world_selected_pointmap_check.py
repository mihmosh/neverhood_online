#!/usr/bin/env python3
"""Check corresponding native pixels in raw pointmaps, without assuming pinhole K."""
import argparse
from collections import defaultdict
import json
from pathlib import Path

import numpy as np

from world_selected_stitch import sample_native_surface
from world_sparse import dump, stats


def audit(arrays_path, manifest_path, points_path, output):
    manifest = json.loads(Path(manifest_path).read_text())
    points = json.loads(Path(points_path).read_text())
    byimage = {}
    for i, item in enumerate(manifest['inputs']):
        names = [item.get('sfm_image')]
        names += [f"{a['videoId']}-{a['frame']:05d}.png" for a in item['aliases']]
        for name in names:
            if name:
                byimage[name] = i
    with np.load(arrays_path, allow_pickle=False) as archive:
        world, depth = [archive[k] for k in ('pts3d', 'depth_z')]
    depth = depth[..., 0] if depth.ndim == 4 else depth
    observations = defaultdict(list)
    for point in points:
        seen = set()
        for ob in point['observations']:
            i = byimage.get(ob['image'])
            if i is not None and i not in seen:
                seen.add(i)
                observations[i].append((point['id'], ob['xy']))
    sampled = defaultdict(dict)
    pixels = defaultdict(dict)
    for i, rows in observations.items():
        ids, xy = zip(*rows)
        xy = np.asarray(xy)
        X, z, good = sample_native_surface(world[i], depth[i], xy, [320, 240])
        good &= np.isfinite(X).all(1) & (z > 0)
        for pid, point, native, value, valid in zip(ids, X, xy, z, good):
            if valid:
                sampled[pid][i] = (point, float(value))
                pixels[pid][i] = native
    pairs = defaultdict(list)
    for pid, rows in sampled.items():
        keys = sorted(rows)
        for slot, a in enumerate(keys):
            for b in keys[slot+1:]:
                xa, za = rows[a]
                xb, zb = rows[b]
                pairs[a, b].append((pid, xa, xb, (za+zb)/2, pixels[pid][a], pixels[pid][b]))
    records, depth_errors, extent_errors = [], [], []
    for (a, b), rows in pairs.items():
        if len(rows) < 15:
            continue
        xa, xb, za, ua, ub = [np.asarray([r[i] for r in rows]) for i in range(1, 6)]
        spread = [float(np.prod(np.ptp(uv, axis=0))/320/240) for uv in (ua, ub)]
        if min(spread) < .2:
            continue
        distance = np.linalg.norm(xa-xb, axis=1)
        extent = np.mean([np.linalg.norm(np.quantile(X, .95, axis=0)-np.quantile(X, .05, axis=0)) for X in (xa, xb)])
        if extent <= 0:
            continue
        relative_z, relative_extent = distance/za, distance/extent
        depth_errors.extend(relative_z.tolist())
        extent_errors.extend(relative_extent.tolist())
        records.append(dict(inputs=[a, b], matches=len(rows), bboxFractions=spread,
            relativeDepth=stats(relative_z.tolist()), relativeOverlapExtent=stats(relative_extent.tolist()),
            landmarkIDs=[r[0] for r in rows], worldXYZ_A=xa.tolist(), worldXYZ_B=xb.tolist()))
    result = dict(arrays=str(arrays_path), manifest=str(manifest_path), supportedPairs=len(records),
        sourcePointObservations=len(sampled), relativeDepth=stats(depth_errors), relativeOverlapExtent=stats(extent_errors),
        pairs=records, policy='Same accepted source-native feature identities for each supplied array variant. No K projection, pose alignment, depth fitting or geometry change. Reject mixed-depth sampling. Overlap-extent normalization avoids hiding object separation behind a large camera range.')
    dump(output, result)
    print(json.dumps({k: v for k, v in result.items() if k != 'pairs'}, indent=2))
    return result


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--arrays', type=Path, required=True)
    parser.add_argument('--manifest', type=Path, required=True)
    parser.add_argument('--points', type=Path, required=True)
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args()
    audit(args.arrays, args.manifest, args.points, args.output)

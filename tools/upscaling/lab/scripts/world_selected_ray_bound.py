#!/usr/bin/env python3
"""CPU-only diagnostic: bind unchanged inferred ranges to conditional prior rays."""
import argparse
import json
from pathlib import Path

import numpy as np

import world_selected_auto as auto


def bind_range(ranges, K, poses, scale):
    ranges = np.asarray(ranges, dtype=float)
    if ranges.ndim == 4 and ranges.shape[-1] == 1:
        ranges = ranges[..., 0]
    if ranges.ndim != 3 or not np.isfinite(scale) or scale <= 0:
        raise ValueError('Expected NxHxW ranges and one positive finite scale')
    n, h, w = ranges.shape
    if np.shape(K) != (n, 3, 3) or np.shape(poses) != (n, 4, 4):
        raise ValueError('Prior camera count/shape mismatch')
    yy, xx = np.indices((h, w))
    pixels = np.stack((xx, yy, np.ones_like(xx)), axis=-1)
    rays = np.einsum('hwj,nkj->nhwk', pixels, np.linalg.inv(K))
    rays /= np.linalg.norm(rays, axis=-1, keepdims=True)
    safe_ranges = np.where(np.isfinite(ranges) & (ranges > 0), ranges, np.nan)
    local = rays * (safe_ranges * scale)[..., None]
    valid = np.isfinite(ranges) & (ranges > 0) & np.isfinite(local).all(-1) & (local[..., 2] > 0)
    local[~valid] = np.nan
    world = np.einsum('nhwj,nkj->nhwk', local, poses[:, :3, :3]) + poses[:, None, None, :3, 3]
    return world.astype(np.float32), local.astype(np.float32), local[..., 2:3].astype(np.float32)


def build(root):
    root = Path(root).resolve()
    run = json.loads((root/'run.json').read_text())
    joint = root/run['primary_artifact']
    output = joint/'ray-bound'
    manifest = json.loads((root/'manifest.json').read_text())
    audit = json.loads((joint/'geometry-audit.json').read_text())
    sources = [joint/'predictions.npz', joint/'input-geometry.npz', joint/'geometry-audit.json',
               root/'manifest.json', root/'native-input-priors.npz', joint/'camera-fixed/geometry.npz']
    hashes = {str(p): auto.sha(p) for p in sources}
    with np.load(joint/'predictions.npz', allow_pickle=False) as raw:
        ranges, original_local, rgb = [raw[k] for k in ('depth_along_ray', 'pts3d_cam', 'rgb')]
    with np.load(joint/'input-geometry.npz', allow_pickle=False) as prior:
        K, poses, native_K = [prior[k] for k in ('intrinsics', 'camera_poses', 'native_intrinsics')]
    h, w = rgb.shape[1:3]
    resize = np.array([[w/320, 0, (w/320-1)/2], [0, h/240, (h/240-1)/2], [0, 0, 1]])
    np.testing.assert_allclose(K, resize@native_K, rtol=1e-6, atol=2e-5)
    np.testing.assert_allclose(np.linalg.norm(original_local, axis=-1), ranges[..., 0], rtol=2e-6, atol=2e-6)
    scale = audit['output_world_to_prior']['scale']
    world, local, z = bind_range(ranges, K, poses, scale)
    finite = np.isfinite(local).all(-1)
    np.testing.assert_allclose(np.linalg.norm(local, axis=-1)[finite], (ranges[..., 0]*scale)[finite], rtol=2e-6, atol=2e-6)
    q = np.einsum('nhwj,nkj->nhwk', local.astype(float), K)
    yy, xx = np.indices((h, w))
    error = np.linalg.norm(q[..., :2]/q[..., 2:3]-np.stack((xx, yy), -1), axis=-1)
    output.mkdir(exist_ok=False)
    construction = ('DERIVED DIAGNOSTIC: normalized supplied processed pinhole rays * unchanged predicted '
                    'depth_along_ray * existing ONE camera-center Sim3 scale, transformed by supplied prior C2W. '
                    'No inference, depth fitting, per-view scale, fusion or verified-surface claim. Priors are not ground truth.')
    manifest = dict(manifest, geometryConstruction=construction, cameraSemantics=construction)
    for item in manifest['inputs']:
        item['file'] = str(root/item['file'])
    arrays = dict(pts3d=world, pts3d_cam=local, depth_z=z, rgb=rgb, camera_poses=poses, intrinsics=K)
    np.savez_compressed(output/'geometry.npz', **arrays)
    cloud = auto.export(output, arrays, manifest)
    auto.save(output/'manifest.json', manifest)
    report = dict(status='diagnostic-NOT-ACCEPTED', construction=construction, cloud=cloud, commonScale=scale,
                  rangePreserved=True, halfPixelIntrinsicsChecked=True,
                  priorRayProjectionMaxPixels=float(error[finite].max()), sourceSHA256=hashes,
                  sourcesUnchanged=all(auto.sha(Path(p)) == digest for p, digest in hashes.items()))
    if not report['sourcesUnchanged']:
        raise ValueError('Source artifacts changed')
    auto.save(output/'report.json', report)
    print(json.dumps(report, indent=2))
    return output


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('root', type=Path)
    build(parser.parse_args().root)

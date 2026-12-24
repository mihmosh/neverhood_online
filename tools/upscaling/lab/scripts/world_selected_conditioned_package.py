#!/usr/bin/env python3
"""Adapt an unchanged derived inferred cloud to the result/validation contract."""
import argparse
import hashlib
import json
from pathlib import Path
import shutil

import numpy as np


def digest(path):
    with Path(path).open('rb') as stream:
        return hashlib.file_digest(stream, 'sha256').hexdigest()


def package(root, variant='camera-fixed'):
    if variant not in ('camera-fixed', 'ray-bound'):
        raise ValueError('Unknown derived geometry variant')
    root = Path(root).resolve()
    run = json.loads((root/'run.json').read_text())
    original = json.loads((root/'manifest.json').read_text())
    joint = root/run['primary_artifact']
    source = joint/variant
    output = root/('packaged-'+variant)
    output.mkdir(exist_ok=False)
    camera_source = Path(original['sourceModel'])
    component = original['sourceComponent']
    source_cameras = {c['image']: c for c in json.loads((camera_source/component/'cameras.json').read_text())['cameras']}
    audit = json.loads((joint/'geometry-audit.json').read_text())
    immutable = {str(p): digest(p) for p in (joint/'predictions.npz', source/'cloud.npz', source/'pointcloud.ply', root/'native-input-priors.npz')}
    shutil.copy2(source/'cloud.npz', output/'cloud.npz')
    shutil.copy2(source/'pointcloud.ply', output/'scene.ply')
    with np.load(root/'native-input-priors.npz', allow_pickle=False) as priors:
        poses, K = priors['camera_poses'], priors['native_intrinsics']
    with np.load(output/'cloud.npz', allow_pickle=False) as cloud:
        groups = cloud['input_indices']
        counts = np.bincount(groups, minlength=len(original['inputs']))
    inputs, cameras, views = [], [], []
    for i, sample in enumerate(original['inputs']):
        path = root/sample['file']
        c = source_cameras[sample['sfm_image']]
        aliases = sample['aliases']
        inputs.append(dict(index=i, image=sample['sfm_image'], path=str(path), source_image_id=c['image_id'],
                           sourcealiases=aliases, videoIds=sorted({a['videoId'] for a in aliases}),
                           pngSHA256=digest(path), native_wh=[320, 240]))
        R = poses[i, :3, :3].T
        t = -R@poses[i, :3, 3]
        cameras.append(dict(image=sample['sfm_image'], image_id=c['image_id'],
            R=R.tolist(), t=t.tolist(), K=K[i].tolist(), center=poses[i, :3, 3].tolist(),
            cam2world=poses[i].tolist(), intrinsics=K[i].tolist(), image_wh=[320, 240],
            sample=dict(sample, file=str(path))))
        views.append(dict(index=i, image=sample['sfm_image'], inferred_pixels=int(counts[i]), supported_pixels=0,
                          verification='NONE: network inferred, not MVS verified'))
    manifest = dict(selectedVideos=original['selectedVideos'], inputs=inputs, producer='mapanything-camera-conditioned',
                    source=str(camera_source), source_component=component, geometry_world_frame='source_camera_world',
                     source_observations=original['observationCount'], geometry_source=str(source), uncertainty='Model inferred depth conditioned on estimated cameras, not measured geometry',
                     construction=json.loads((source/'manifest.json').read_text())['geometryConstruction'])
    report = dict(status='completed-inferred-candidate-NOT-ACCEPTED', source=str(camera_source), views=views,
                  rawSourceFilesUnchanged=all(digest(Path(p)) == value for p, value in immutable.items()),
                  sourceFileSHA256=immutable, scaleGauge=audit['output_world_to_prior'],
                   neuralInputCameraEnforcement=False, derivedCameraBinding=True, construction=manifest['construction'])
    if not report['rawSourceFilesUnchanged']:
        raise ValueError('Raw conditioned outputs changed during packaging')
    if digest(output/'cloud.npz') != immutable[str(source/'cloud.npz')] or digest(output/'scene.ply') != immutable[str(source/'pointcloud.ply')]:
        raise ValueError('Packaged geometry differs from source')
    for name, value in (('manifest.json', manifest), ('cameras.json', dict(cameras=cameras)), ('report.json', report)):
        (output/name).write_text(json.dumps(value, ensure_ascii=False, indent=2, allow_nan=False))
    print(output)
    return output


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('root', type=Path)
    parser.add_argument('--variant', choices=('camera-fixed', 'ray-bound'), default='camera-fixed')
    args = parser.parse_args()
    package(args.root, args.variant)

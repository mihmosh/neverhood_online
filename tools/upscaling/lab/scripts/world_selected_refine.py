#!/usr/bin/env python3
"""One physically feasible local bundle continuation of the temporal checkpoint."""
import argparse
from contextlib import closing
import json
import os
from pathlib import Path
import shutil
import sqlite3
import time
import uuid

import numpy as np
import pycolmap
import cv2

from world_selected_safe_bundle import safe_bundle_adjustment
from world_selected_sfm import DATA, PROJECT, finalize
from world_selected_sfm_merge import export_merged
from world_sparse import dump, sha256


def refine(source, refine_focal=False):
    source = Path(source).resolve()
    source.relative_to(DATA.resolve())
    if hasattr(os, 'sched_getaffinity'):
        os.sched_setaffinity(0, sorted(os.sched_getaffinity(0))[:2])
    start = time.monotonic()
    out = DATA/('selected-temporal-refined-'+time.strftime('%Y%m%dT%H%M%SZ', time.gmtime())+'-'+uuid.uuid4().hex[:8])
    out.mkdir(mode=0o700)
    print('OUTPUT', out, flush=True)
    immutable = [p for p in source.rglob('*') if p.is_file() and not p.name.endswith('-shm')]
    hashes = {str(p): sha256(p) for p in immutable}
    hashes[str(PROJECT)] = sha256(PROJECT)
    for name in ('source-snapshot.json', 'union.json', 'feature-lineage.json', 'capture-groups.json',
                 'trusted-tracks.json', 'track-audit.json', 'native-feature-graph.json'):
        if (source/name).exists():
            shutil.copy2(source/name, out/name)
    shutil.copytree(source/'images', out/'images')
    with closing(sqlite3.connect(f'file:{source}/database.db?mode=ro', uri=True)) as src:
        with closing(sqlite3.connect(out/'database.db')) as dest:
            src.backup(dest)
    snapshot = json.loads((out/'source-snapshot.json').read_text())
    report = json.loads((source/'report.json').read_text())
    seed_focal = report['settings']['common_focal_px']
    report.update(output=str(out), source=str(source), components=[], status='physically_feasible_local_bundle',
                  optimization_only=True, reran_global_positioning=False)
    rec = pycolmap.Reconstruction(source/'component-000/pre-bundle-model')
    folder = out/'component-000'
    folder.mkdir()
    (folder/'pre-bundle-model').mkdir()
    rec.write(folder/'pre-bundle-model')
    native_groups = json.loads((source/'capture-groups.json').read_text())['groups']
    groups = {rec.images[i].frame_id: native_groups[str(i)] for i in rec.reg_image_ids()}
    # No 3-pixel initialization cull: every positive structural input is frozen.
    result = safe_bundle_adjustment(rec, capture_groups=groups, refine_focal=refine_focal,
                                   max_proposals=32, initial_mode='local', total_seconds=60., proposal_seconds=8.)
    dump(folder/'safe-bundle-report.json', dict(result))
    refined = result.reconstruction
    assert result['final']['valid'] and result['final']['cost'] <= result['initial']['cost']
    actual_focal = float(next(iter(refined.cameras.values())).params[0])
    provenance = {r['file']: r for r in snapshot['uniqueImages']}
    images = {}
    for point in refined.points3D.values():
        rgb = []
        for ob in point.track.elements:
            image = refined.images[ob.image_id]
            if image.name not in images:
                images[image.name] = cv2.imread(str(out/'images'/image.name))
            x, y = np.rint(image.points2D[ob.point2D_idx].xy).astype(int)
            if 0 <= x < 320 and 0 <= y < 240:
                rgb.append(images[image.name][y, x, ::-1])
        if rgb:
            point.color = np.rint(np.mean(rgb, axis=0)).astype(np.uint8)
    export_merged(refined, folder, provenance, actual_focal)
    points = json.loads((folder/'points.json').read_text())
    supported = {ob['image'] for p in points for ob in p['observations']}
    camera_doc = json.loads((folder/'cameras.json').read_text())
    camera_doc['cameras'] = [c for c in camera_doc['cameras'] if c['image'] in supported]
    dump(folder/'cameras.json', camera_doc)
    metrics = json.loads((folder/'metrics.json').read_text())
    metrics.update(cameras=len(camera_doc['cameras']), videos=sorted({a['videoId'] for c in camera_doc['cameras'] for a in c['aliases']}),
                   fixed_input_observations=result['initial']['observations'],
                   invalid_accepted_observations=result['final']['invalid_observations'],
                   safe_native_cost_initial=result['initial']['cost'], safe_native_cost_final=result['final']['cost'])
    dump(folder/'metrics.json', metrics)
    report['settings'].update(seed_focal_px=seed_focal, common_focal_px=actual_focal,
                              refine_focal=refine_focal, single_step_local_bundle=True,
                              final_calibration_status='training-fit shared lens, not known physical FOV',
                              database_calibration_role='Initialization and native feature identities only; final K is in model/cameras.json')
    report['components'] = [dict(id=folder.name, path=folder.name, **metrics)]
    report['source_artifact_unchanged'] = all(sha256(Path(p)) == digest for p, digest in hashes.items())
    if not report['source_artifact_unchanged']:
        raise ValueError('Temporal source/project changed during optimization')
    report['elapsed_seconds'] = time.monotonic()-start
    dump(out/'source-artifact-sha256.json', hashes)
    finalize(out, snapshot, report)
    summary = json.loads((out/'summary.json').read_text())
    summary['warning'] = 'One local-bundle candidate, not an accepted scene. Native test frames and free-view geometry must pass before release.'
    dump(out/'summary.json', summary)
    print('REFINED_READY', out, json.dumps(dict(focal=actual_focal, status=result['status'],
        initial=result['initial'], final=result['final'], accepted_steps=result['accepted_steps'],
        supported_cameras=len(camera_doc['cameras']), exported_points=len(points))), flush=True)
    return out


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--source', type=Path, required=True)
    parser.add_argument('--refine-focal', action='store_true')
    args = parser.parse_args()
    refine(args.source, args.refine_focal)

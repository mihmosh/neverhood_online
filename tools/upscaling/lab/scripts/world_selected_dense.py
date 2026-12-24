#!/usr/bin/env python3
"""Bounded native-image MVS and one fused world voxel cloud from fixed global SfM."""
import json
import argparse
import hashlib
from pathlib import Path
import shutil
import time
import uuid

import cv2
import numpy as np

from world_mvs import capture_key, consistent, project, sweep, world_points
from world_selected_sfm import DATA, PROJECT, SELECTED
from world_sparse import dump, sha256, stats
from world_selected_scale_audit import scale_cuts, support_graph

SOURCE = DATA / 'selected-sfm-global-20261025T121003Z-a20cf1f9'
PARAMS = dict(width=160, height=120, planes=64, patch=5, max_cost=.25,
              min_uniqueness=.025, min_texture=.025, relative_depth=.03,
              cycle_pixels=1., min_angle_degrees=1., min_other_views=2, photometric_sources=2,
              adaptive_depth_bounds=True, boundary_probe_cost=.5, boundary_min_pixels=64, expanded_plane_cap=192)


def sweep_reference(reference, sources, interval, params, allow_expansion=True):
    lo, hi = interval
    initial = sweep(reference, sources, interval, params)
    depth = initial['depth']
    textured = (initial['texture'] > params['min_texture']) & (reference['gray'] > 0)
    promising = textured & (initial['cost'] < params.get('boundary_probe_cost', .5))
    near = promising & np.isclose(depth, lo, rtol=2e-6)
    far = promising & np.isclose(depth, hi, rtol=2e-6)
    count = max(int(params.get('boundary_min_pixels', 64)), int(textured.sum()*.01))
    extend_near, extend_far = int(near.sum()) >= count, int(far.sum()) >= count
    evidence = dict(initial_interval=list(interval), near_boundary_pixels=int(near.sum()), far_boundary_pixels=int(far.sum()),
                    required_boundary_pixels=count, expanded=False, planes=params['planes'])
    if not (extend_near or extend_far):
        return initial, list(interval), evidence
    if not allow_expansion:
        evidence['unresolved'] = 'depth_minimum_at_search_boundary_but_time_budget_exhausted'
        return initial, list(interval), evidence
    actual = [lo/2 if extend_near else lo, hi*2 if extend_far else hi]
    old_step = (1/lo-1/hi)/(params['planes']-1)
    needed = int(np.ceil((1/actual[0]-1/actual[1])/old_step))+1
    used = dict(params, planes=min(int(params.get('expanded_plane_cap', 192)), max(params['planes'], needed)))
    refined = sweep(reference, sources, actual, used)
    evidence.update(expanded=True, actual_interval=actual, planes=used['planes'], resolution_capped=used['planes'] < needed,
                    policy='Broaden a measured boundary minimum; original texture, uniqueness and multi-view gates remain unchanged.')
    return refined, actual, evidence


def half_K(K):
    return np.array([[.5, 0, -.25], [0, .5, -.25], [0, 0, 1.]]) @ np.asarray(K)


def verified_support(points, cameras):
    graph = support_graph(points, cameras)
    active = {node: neighbors for node, neighbors in graph.items() if neighbors}
    cuts, components = scale_cuts(active)
    if len(components) != 1 or cuts:
        raise ValueError(f'Accepted sparse observations do not establish one relative-scale-connected scene: '
                         f'{len(components)} components, {len(cuts)} exact scale cuts')
    return dict(components=components, exact_scale_cut_count=len(cuts),
                policy='Necessary observability gate on ACCEPTED observations after filtering, not raw positioning tracks or a scene-shape certificate.')


def edge_mask(result):
    depth = result['depth']
    low = cv2.erode(depth, np.ones((3, 3), np.uint8))
    high = cv2.dilate(depth, np.ones((3, 3), np.uint8))
    return result['photometric_valid'] & (low > 0) & ((high - low) / np.maximum(low, 1e-12) <= .06)


def choose_neighbors(cameras, sparse):
    names = {c['image']: i for i, c in enumerate(cameras)}
    visible = [set() for _ in cameras]
    depths = [[] for _ in cameras]
    xy = [{} for _ in cameras]
    xyz = {}
    pair_points = {}
    for p in sparse:
        pid = p['id']
        xyz[pid] = np.array(p['xyz'])
        seen = []
        for ob in p['observations']:
            i = names[ob['image']]
            visible[i].add(pid)
            depths[i].append(ob['depth'])
            xy[i][pid] = np.array(ob['xy'])
            seen.append(i)
        for a in seen:
            for b in seen:
                if a < b:
                    pair_points.setdefault((a, b), []).append(pid)
    candidates = [[] for _ in cameras]
    evidence = []
    for (a, b), pids in pair_points.items():
        if len(pids) < 15:
            continue
        X = np.array([xyz[p] for p in pids])
        rays = []
        for i in (a, b):
            ray = X - cameras[i]['center']
            rays.append(ray / np.linalg.norm(ray, axis=1)[:, None])
        angles = np.degrees(np.arccos(np.clip(np.sum(rays[0] * rays[1], axis=1), -1, 1)))
        angle = float(np.median(angles))
        tiles = []
        for i in (a, b):
            cells = np.floor(np.array([xy[i][p] for p in pids]) / [80, 80]).astype(int)
            tiles.append(len(np.unique(cells, axis=0)))
        if not (1 <= angle <= 45) or min(tiles) < 4:
            continue
        score = len(pids) * min(angle, 12.) / max(1., angle / 20.)
        row = {'images': [a, b], 'shared_native_tracks': len(pids), 'median_parallax_deg': angle,
               'native_overlap_tiles': tiles, 'score': score}
        evidence.append(row)
        candidates[a].append((score, b))
        candidates[b].append((score, a))
    neighbors = []
    for i, rows in enumerate(candidates):
        chosen, seen = [], {capture_key(cameras[i])}
        for score, j in sorted(rows, reverse=True):
            key = capture_key(cameras[j])
            if key not in seen:
                seen.add(key)
                chosen.append(j)
            if len(chosen) == 4:
                break
        neighbors.append(chosen)
    intervals = []
    for support in depths:
        if len(support) < 20:
            intervals.append(None)
        else:
            lo, hi = np.percentile(support, [5, 95])
            intervals.append([float(lo * .9), float(hi * 1.1)] if 0 < lo < hi else None)
    return neighbors, intervals, evidence, visible, depths


def fusion(vertices, colors, reference_indices, pixels, support_bits, costs, voxel):
    """Consolidate one global voxel; retain an actual validated raw medoid, never fill."""
    if not len(vertices):
        raise RuntimeError('No geometrically validated MVS samples; no cloud fabricated')
    cells = np.floor(vertices / voxel).astype(np.int64)
    unique, inverse = np.unique(cells, axis=0, return_inverse=True)
    counts = np.bincount(inverse)
    means = np.column_stack([np.bincount(inverse, weights=vertices[:, k]) / counts for k in range(3)])
    agree = np.linalg.norm(vertices - means[inverse], axis=1) <= .8 * voxel
    ids = np.flatnonzero(agree)
    distances = np.linalg.norm(vertices[ids] - means[inverse[ids]], axis=1)
    order = np.lexsort((ids, costs[ids], distances, inverse[ids]))
    ordered = ids[order]
    starts = np.r_[True, np.diff(inverse[ordered]) != 0]
    primary = ordered[starts]
    raw_order = ids[np.argsort(inverse[ids], kind='stable')]
    raw_counts = np.bincount(inverse[ids], minlength=len(unique))
    kept_cells = inverse[primary]
    retained_counts = raw_counts[kept_cells]
    offsets = np.r_[0, np.cumsum(retained_counts)].astype(np.int64)
    return {'vertices': vertices[primary], 'colors': colors[primary],
            'point_inputs': reference_indices[primary], 'primary_pixels': pixels[primary],
            'primary_sample_indices': primary, 'primary_support_bits': support_bits[primary],
            'voxel_keys': cells[primary], 'raw_sample_counts': retained_counts,
            'raw_sample_offsets': offsets, 'raw_sample_indices': raw_order,
            'faces': np.empty((0, 3), np.uint32)}


def binary_ply(path, vertices, colors):
    dtype = np.dtype([('x', '<f4'), ('y', '<f4'), ('z', '<f4'), ('red', 'u1'), ('green', 'u1'), ('blue', 'u1')])
    data = np.empty(len(vertices), dtype=dtype)
    for k, name in enumerate(('x', 'y', 'z')):
        data[name] = vertices[:, k]
    for k, name in enumerate(('red', 'green', 'blue')):
        data[name] = colors[:, k]
    header = ('ply\nformat binary_little_endian 1.0\n' + f'element vertex {len(vertices)}\n'
              + 'property float x\nproperty float y\nproperty float z\nproperty uchar red\nproperty uchar green\nproperty uchar blue\nend_header\n')
    with path.open('wb') as stream:
        stream.write(header.encode('ascii'))
        stream.write(data.tobytes())


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--source', type=Path, required=True)
    parser.add_argument('--component', default='component-000')
    args = parser.parse_args()
    source = args.source.resolve()
    source.relative_to(DATA.resolve())
    component = source/args.component
    component.resolve().relative_to(source)
    cv2.setNumThreads(2)
    start = time.monotonic()
    out = DATA / ('selected-dense-' + time.strftime('%Y%m%dT%H%M%SZ', time.gmtime()) + '-' + uuid.uuid4().hex[:8])
    out.mkdir(mode=0o700)
    (out / 'depths').mkdir()
    snapshot = json.loads((source / 'source-snapshot.json').read_text())
    assert snapshot['selectedVideos'] == SELECTED
    native = {r['file']: r for r in snapshot['uniqueImages']}
    sparse = json.loads((component/'points.json').read_text())
    raw_cameras = json.loads((component/'cameras.json').read_text())['cameras']
    if not raw_cameras or not sparse:
        raise ValueError('Dense reconstruction requires verified cameras and sparse source support')
    support_audit = verified_support(sparse, raw_cameras)
    shared_K = np.asarray(raw_cameras[0]['K'])
    native_groups = (json.loads((source/'capture-groups.json').read_text())['groups']
                     if (source/'capture-groups.json').exists() else {})
    expected = {str(p): sha256(p) for p in (component/'model').iterdir() if p.is_file()}
    for p in (PROJECT, source/'source-snapshot.json', component/'points.json', component/'cameras.json'):
        expected[str(p)] = sha256(p)
    cameras, inputs, viewer_cameras = [], [], []
    for i, c in enumerate(raw_cameras):
        capture = native_groups.get(str(c['image_id']), f"image-{c['image_id']}")
        assert c['image'] in native
        aliases = native[c['image']]['aliases']
        path = source / 'images' / c['image']
        digest = sha256(path)
        assert any(a['pngSHA256'] == digest for a in aliases)
        expected[str(path)] = digest
        bgr = cv2.imread(str(path), cv2.IMREAD_COLOR)
        assert bgr.shape == (240, 320, 3)
        assert hashlib.sha256(cv2.cvtColor(bgr, cv2.COLOR_BGR2RGB).tobytes()).hexdigest() == native[c['image']]['rgbSHA256']
        rgb = cv2.cvtColor(cv2.resize(bgr, (160, 120), interpolation=cv2.INTER_AREA), cv2.COLOR_BGR2RGB)
        K, R, t = np.array(c['K']), np.array(c['R']), np.array(c['t'])
        assert np.array_equal(K, shared_K) and min(K[0, 0], K[1, 1]) > 0
        assert np.array_equal(K[2], [0, 0, 1])
        center = np.array(c['center'])
        cameras.append({'image': c['image'], 'K': half_K(K), 'native_K': K, 'R': R, 't': t,
                        'capture_group': capture, 'center': center, 'gray': cv2.cvtColor(rgb, cv2.COLOR_RGB2GRAY).astype(np.float32) / 255., 'rgb': rgb})
        inputs.append({'index': i, 'image': c['image'], 'path': str(path), 'pngSHA256': digest,
                       'videoIds': sorted({a['videoId'] for a in aliases}), 'sourcealiases': aliases,
                       'source_image_id': c['image_id'], 'capture_group': capture, 'native_wh': [320, 240], 'processed_wh': [160, 120]})
        pose = np.eye(4)
        pose[:3, :3], pose[:3, 3] = R.T, center
        sample = {'sourceFrame': 1000 + i, 'sourceClipHash': aliases[0]['videoId'],
                  'sourceVideoFrame': aliases[0]['frame'], 'file': c['image']}
        viewer_cameras.append({'image': c['image'], 'capture_group': capture, 'sample': sample, 'cam2world': pose.tolist(),
                               'intrinsics': K.tolist(), 'image_wh': [320, 240],
                               'K': K.tolist(), 'R': R.tolist(), 't': t.tolist(), 'center': center.tolist(),
                               'processed_K': half_K(K).tolist(), 'sourcealiases': aliases})
    represented = {v for item in inputs for v in item['videoIds']}
    if represented != set(SELECTED):
        raise ValueError(f'Cannot claim one full selected-zone dense reconstruction; missing videos {sorted(set(SELECTED)-represented)}')
    dump(out / 'source-input-sha256.json', expected)
    dump(out / 'source-support-graph.json', support_audit)
    dump(out / 'cameras.json', {'processed_wh': [320, 240], 'cameras': viewer_cameras})
    dump(out / 'manifest.json', {'selectedVideos': SELECTED, 'source': str(source), 'source_component': args.component, 'inputs': inputs,
                                'source_observations': len(snapshot['observations']), 'registered_training_inputs': len(cameras),
                                'forbidden_external_inputs': 'No heldout images, extra frames, neural geometry or outside areas are read'})
    report = {'status': 'preparing-native-mvs', 'output': str(out), 'source': str(source), 'source_component': args.component, 'params': PARAMS,
              'native_camera_count': len(cameras), 'selectedVideos': SELECTED, 'views': [],
              'geometry': 'Source global R,t,K frozen exactly; processed K uses (u+.5)*.5-.5. One world gauge. No per-frame scale or depth warp.',
              'fusion': 'One world voxel, actual validated raw medoid per voxel; no concatenated depth grids, mesh or hole filling.',
              'limitations': 'Conditional fixed renderer lens; photometric training-view consistency is not independent geometric truth. Accepted partial observed cloud is not solid or closed walls.'}
    dump(out / 'report.json', report)
    print('OUTPUT', out, flush=True)
    neighbors, intervals, evidence, visible, depth_support = choose_neighbors(cameras, sparse)
    assert all(len({capture_key(cameras[j]) for j in row}) == len(row) and
               capture_key(cameras[i]) not in {capture_key(cameras[j]) for j in row}
               for i, row in enumerate(neighbors))
    dump(out / 'neighbors.json', {'neighbors': neighbors, 'intervals': intervals, 'candidate_overlap': evidence})
    # Prioritize one well-supported registered source per every selected video, then their depth neighbors.
    representatives = []
    for video in SELECTED:
        available = [i for i, inp in enumerate(inputs) if video in inp['videoIds']]
        best = max(available, key=lambda i: (len(neighbors[i]) >= 3 and intervals[i] is not None, len(visible[i])))
        if best not in representatives:
            representatives.append(best)
    order = representatives + [j for i in representatives for j in neighbors[i]] + list(range(len(cameras)))
    order = list(dict.fromkeys(order))
    results, range_searches = {}, {}
    report['status'] = 'sweeping-fixed-native-geometry'
    dump(out / 'report.json', report)
    for i in order:
        if time.monotonic() - start > 165:
            break
        if intervals[i] is None or len(neighbors[i]) < PARAMS['min_other_views']:
            continue
        result, actual_interval, interval_search = sweep_reference(cameras[i], [cameras[j] for j in neighbors[i]],
            intervals[i], PARAMS, allow_expansion=time.monotonic()-start < 150.)
        intervals[i], range_searches[i] = actual_interval, interval_search
        result['raw_photometric_valid'] = result['photometric_valid'].copy()
        result['photometric_valid'] = edge_mask(result)
        results[i] = result
        np.savez_compressed(out / 'depths' / f'{i:03d}-raw.npz', **result,
                            K=cameras[i]['K'], R=cameras[i]['R'], t=cameras[i]['t'])
        print('DEPTH', len(results), f'/{len(cameras)}', i, cameras[i]['image'], 'seconds', round(time.monotonic() - start, 2), flush=True)
    dump(out / 'neighbors.json', {'neighbors': neighbors, 'intervals': intervals, 'candidate_overlap': evidence})
    report['status'] = 'validating-depth-cycles-and-fusing'
    report['swept_views'] = len(results)
    dump(out / 'report.json', report)
    all_xyz, all_rgb, all_refs, all_pixels, all_bits, all_costs = [], [], [], [], [], []
    for i, camera in enumerate(cameras):
        row = {'index': i, 'image': camera['image'], 'videoIds': inputs[i]['videoIds'],
               'neighbors': neighbors[i], 'depth_interval': intervals[i], 'sparse_depth_support': len(depth_support[i])}
        if i in range_searches:
            row['depth_search'] = range_searches[i]
        if i not in results:
            row.update(status='not_swept', reason='insufficient sparse/overlap support' if intervals[i] is None or len(neighbors[i]) < PARAMS['min_other_views'] else '165second_sweep_budget', supported_pixels=0)
            report['views'].append(row)
            continue
        result = results[i]
        bits = np.zeros((120, 160), np.uint8)
        count = np.zeros((120, 160), np.uint8)
        residuals, cycles = [], []
        for k, j in enumerate(neighbors[i]):
            if j not in results:
                continue
            accepted, counts, rs, cs = consistent(camera, [cameras[j]], result, [results[j]], dict(PARAMS, min_other_views=1))
            bits |= accepted.astype(np.uint8) << k
            count += accepted
            residuals.extend(rs)
            cycles.extend(cs)
        valid = result['photometric_valid'] & (count >= 2)
        yy, xx = np.where(valid)
        xyz = world_points(camera, result['depth'])[valid]
        all_xyz.append(xyz)
        all_rgb.append(camera['rgb'][valid])
        all_refs.append(np.full(len(xyz), i, np.int32))
        all_pixels.append(np.column_stack((xx, yy)).astype(np.uint16))
        all_bits.append(bits[valid])
        all_costs.append(result['cost'][valid])
        np.savez_compressed(out / 'depths' / f'{i:03d}-validated.npz', supported=valid, other_view_count=count,
                            support_bits=bits, supported_depth=np.where(valid, result['depth'], np.nan))
        row.update(status='depth_supported' if len(xyz) else 'no_consistent_depth_samples', supported_pixels=len(xyz),
                   raw_photometric_pixels=int(result['raw_photometric_valid'].sum()), edge_safe_photometric_pixels=int(result['photometric_valid'].sum()),
                   depth_consistency_relative=stats(residuals), cycle_pixels=stats(cycles), accepted_cost=stats(result['cost'][valid]))
        report['views'].append(row)
    vertices, colors = np.concatenate(all_xyz), np.concatenate(all_rgb)
    refs, pixels, bits, costs = np.concatenate(all_refs), np.concatenate(all_pixels), np.concatenate(all_bits), np.concatenate(all_costs)
    voxel = float(np.median([o['depth'] for p in sparse for o in p['observations']]) / cameras[0]['K'][0, 0] * .75)
    cloud = fusion(vertices, colors, refs, pixels, bits, costs, voxel)
    support_offsets = [0]
    support_indices = []
    for ref, support in zip(cloud['point_inputs'], cloud['primary_support_bits']):
        support_indices.extend([int(ref)] + [neighbors[ref][k] for k in range(len(neighbors[ref])) if int(support) & (1 << k)])
        support_offsets.append(len(support_indices))
    cloud.update(support_offsets=np.array(support_offsets, np.int64), support_image_indices=np.array(support_indices, np.int32),
                 voxel_size=np.array(voxel))
    np.savez_compressed(out / 'validated-samples.npz', vertices=vertices, colors=colors, reference_indices=refs,
                        pixels=pixels, support_bits=bits, costs=costs)
    np.savez_compressed(out / 'cloud.npz', **cloud)
    binary_ply(out / 'scene.ply', cloud['vertices'], cloud['colors'])
    dump(out / 'point-inputs.json', inputs)
    accepted_refs = set(cloud['point_inputs'].tolist())
    accepted_support = set(cloud['support_image_indices'].tolist())
    report['coverage'] = [{'videoId': video, 'registered_source_views': sum(video in inp['videoIds'] for inp in inputs),
                           'swept_depth_views': [i for i in results if video in inputs[i]['videoIds']],
                           'fused_primary_views': [i for i in sorted(accepted_refs) if video in inputs[i]['videoIds']],
                           'fused_support_views': [i for i in sorted(accepted_support) if video in inputs[i]['videoIds']],
                           'status': 'dense_supported' if any(video in inputs[i]['videoIds'] for i in accepted_support) else 'no_accepted_dense_support'}
                          for video in SELECTED]
    report.update(status='completed_partial_validated_dense_cloud', raw_validated_samples=len(vertices),
                  fused_points=len(cloud['vertices']), voxel_size=voxel,
                  fused_primary_source_views=len(accepted_refs), fused_support_source_views=len(accepted_support),
                  source_inputs_unchanged=all(sha256(Path(p)) == h for p, h in expected.items()),
                  elapsed_seconds=time.monotonic() - start)
    assert report['source_inputs_unchanged']
    dump(out / 'coverage.json', report['coverage'])
    dump(out / 'report.json', report)
    dump(out / 'model-ready.json', {'event': 'FUSED_DENSE_CLOUD_READY', 'cloud': 'cloud.npz', 'ply': 'scene.ply',
                                   'cameras': 'cameras.json', 'point_inputs': 'point-inputs.json', 'points': report['fused_points']})
    print('FUSED_DENSE_CLOUD_READY', out, report['fused_points'], 'POINTS', report['elapsed_seconds'], 'SECONDS', flush=True)


if __name__ == '__main__':
    main()

#!/usr/bin/env python3
"""Selected-only per-movie neural reconstruction and automatic rigid stitching."""
import argparse
import gc
import hashlib
import json
import os
from pathlib import Path
import resource
import shutil
import sys
import time
import traceback

for _thread_variable in ('OMP_NUM_THREADS', 'MKL_NUM_THREADS', 'OPENBLAS_NUM_THREADS'):
    os.environ[_thread_variable] = '2'

import numpy as np
import world_selected_auto as shared

JOINT = shared.WORLD / 'selected-auto-20261025T080749Z'
CRITERIA = dict(ratio=.75, ransac_pixels=1.5, min_pair_inliers=20,
                min_native_bbox_area=.05, rank_second_over_first=.01,
                sim3_inlier_relative_depth=.05, median_relative_depth=.03,
                p90_relative_depth=.10, heldout_every=5, scale_min=.02, scale_max=50.,
                endpoint_rgb_mae=.08, endpoint_homography_corner_pixels=5.,
                cross_reprojection_native_median=8., cross_reprojection_native_p90=24.,
                same_capture_camera_center_over_scene_extent=.15, same_capture_camera_rotation_degrees=8.,
                spatial_holdout_cell_native_pixels=4, bilinear_depth_range_over_mean=.10,
                visual_inspection_required=True)
EVIDENCE_VERSION = 'spatial-canonical-v1'


def canonical_feature_ids(xy):
    """Exact native float32 pixel identity, independent of SIFT orientation/order."""
    xy = np.asarray(xy, dtype=np.float32).reshape(-1, 2).copy()
    if not np.isfinite(xy).all() or (xy < 0).any():
        raise ValueError('Canonical pixels must be finite and nonnegative')
    xy[xy == 0] = 0  # Normalize negative zero before taking the IEEE bit identity.
    bits = xy.view(np.uint32).astype(np.int64)
    return (bits[:, 0] << 32) | bits[:, 1]


def canonical_features(keypoints, descriptors):
    """Select one deterministic descriptor per pixel BEFORE Lowe ratio matching."""
    if descriptors is None:
        return [], None, np.empty(0, dtype=np.int64)
    ids = canonical_feature_ids([k.pt for k in keypoints])
    chosen = {}
    for i, (keypoint, identity) in enumerate(zip(keypoints, ids)):
        rank = (-keypoint.response, -keypoint.size, keypoint.octave,
                keypoint.angle, descriptors[i].tobytes())
        if int(identity) not in chosen or rank < chosen[int(identity)][0]:
            chosen[int(identity)] = (rank, i)
    order = [chosen[identity][1] for identity in sorted(chosen)]
    return [keypoints[i] for i in order], descriptors[order], ids[order]


def spatial_heldout(image_identity, xy):
    """One split per native 4px cell and image content, never per descriptor ID."""
    xy = np.asarray(xy, dtype=np.float32).reshape(-1, 2)
    canonical_feature_ids(xy)
    cell = np.floor(xy / CRITERIA['spatial_holdout_cell_native_pixels']).astype(np.int64)
    seed = int.from_bytes(hashlib.sha256(str(image_identity).encode('utf-8')).digest()[:4], 'little')
    return (seed + cell[:, 0]*73856093 + cell[:, 1]*83492791) % CRITERIA['heldout_every'] == 0


def sample_native_surface(points, depth, xy, native_wh):
    """Reject the entire bilinear footprint across a depth jump; never blend it."""
    depth = np.asarray(depth).reshape(points.shape[:2])
    h, w = depth.shape
    if abs(w/h - native_wh[0]/native_wh[1]) > 1e-8:
        raise ValueError('Surface sampling requires uncropped matching-aspect images')
    xy = np.asarray(xy, dtype=float).reshape(-1, 2)
    uv = (xy+.5)*([w, h]/np.asarray(native_wh))-.5
    valid = np.isfinite(uv).all(1) & (uv >= 0).all(1) & (uv <= [w-1, h-1]).all(1)
    lo = np.floor(np.clip(np.where(np.isfinite(uv), uv, 0), [0, 0], [w-1, h-1])).astype(int)
    hi = np.minimum(lo+1, [w-1, h-1])
    x, y = lo.T; xx, yy = hi.T
    corners = np.stack([depth[y, x], depth[y, xx], depth[yy, x], depth[yy, xx]], axis=1)
    point_corners = np.stack([points[y, x], points[y, xx], points[yy, x], points[yy, xx]], axis=1)
    valid &= np.isfinite(corners).all(1) & (corners > 0).all(1) & np.isfinite(point_corners).all((1, 2))
    valid &= np.ptp(corners, axis=1) <= CRITERIA['bilinear_depth_range_over_mean']*np.mean(corners, axis=1)
    sampled_points = np.full((len(xy), 3), np.nan)
    sampled_depth = np.full(len(xy), np.nan)
    if valid.any():
        sampled_points[valid], _ = shared.bilinear_native(points, xy[valid], native_wh)
        z, _ = shared.bilinear_native(depth[..., None], xy[valid], native_wh)
        sampled_depth[valid] = z[:, 0]
    return sampled_points, sampled_depth, valid


def gate_failures(metrics):
    """Keep the unchanged acceptance limits and expose every failed gate."""
    failures = []
    def check(name, value, limit, minimum=False):
        if not np.isfinite(value) or (value < limit if minimum else value > limit):
            failures.append(f'{name}={value:.9g} must be {">=" if minimum else "<="} {limit:.9g}')
    for name, criterion in (('fit_median', 'median_relative_depth'), ('fit_p90', 'p90_relative_depth'),
                            ('heldout_median', 'median_relative_depth'), ('heldout_p90', 'p90_relative_depth')):
        check(name, metrics[name], CRITERIA[criterion])
    ray = metrics['heldoutCrossReprojectionNative']
    check('heldout_cross_reprojection_native_median', ray['median'], CRITERIA['cross_reprojection_native_median'])
    check('heldout_cross_reprojection_native_p90', ray['p90'], CRITERIA['cross_reprojection_native_p90'])
    check('heldout_cross_reprojection_positive_fraction', ray['positive_fraction'], .95, minimum=True)
    for camera in metrics['sameCaptureCameraChecks']:
        prefix = f'same_capture_pair_{camera["pairID"]}_'
        check(prefix+'centre_distance_over_scene_extent', camera['centre_distance_over_scene_extent'],
              CRITERIA['same_capture_camera_center_over_scene_extent'])
        check(prefix+'rotation_degrees', camera['rotation_degrees'],
              CRITERIA['same_capture_camera_rotation_degrees'])
    return failures


def uniform_frames(count):
    if count < 20:
        raise ValueError('Expected selected motion clips with at least20 frames')
    frames = [round(i*(count-1)/7) for i in range(8)]
    if len(set(frames)) != 8:
        raise ValueError('Eight distinct frames required')
    return frames


def prepare(output):
    from PIL import Image, ImageDraw
    from world_zone_map_server import Workspace
    snapshot = (JOINT / 'project.snapshot.json').read_bytes()
    if shared.PROJECT.read_bytes() != snapshot:
        raise ValueError('Human project no longer equals the authorized snapshot')
    (output / 'project.snapshot.json').write_bytes(snapshot)
    workspace = Workspace(shared.GRAPH, world=shared.WORLD, output=output / 'native-cache')
    ids = shared.validate(json.loads(snapshot), workspace)
    graph = json.loads(shared.GRAPH.read_text())
    selected_edges = [e for e in graph['edges'] if e.get('videoId') in ids]
    shared.save(output / 'criteria.json', CRITERIA)
    clips = []
    contact = Image.new('RGB', (8*160, 34*140), '#202020')
    draw = ImageDraw.Draw(contact)
    for row, video in enumerate(ids):
        registry = workspace.videos[video]
        workspace.verify_source(registry)
        clip = output / 'clips' / video
        (clip / 'images').mkdir(parents=True)
        samples = []
        for slot, frame in enumerate(uniform_frames(registry['frameCount'])):
            alias = workspace.frame(video, frame)
            source = workspace.local_url(alias['imageUrl'])
            filename = f'images/{slot:02d}-{video}-{frame:05d}.png'
            shutil.copyfile(source, clip / filename)
            samples.append(dict(sourceFrame=1000+row*8+slot, sourceClipHash=video,
                                sourceVideoFrame=frame, file=filename, native_wh=[320, 240],
                                aliases=[{k: alias[k] for k in ('videoId', 'frame', 'pngSHA256', 'rgbSHA256', 'sourceSHA256')}]))
            with Image.open(source) as image:
                contact.paste(image.resize((160, 120)), (slot*160, row*140))
            draw.text((slot*160+2, row*140+122), f'{video}/{frame}', fill='white')
        manifest = dict(selectedVideos=[video], observationCount=8, inputs=samples,
                        coverage=dict(representedVideos=1, perVideo={video: [s['sourceVideoFrame'] for s in samples]}),
                        scopeFingerprint=shared.FINGERPRINT, projectSHA256=hashlib.sha256(snapshot).hexdigest(),
                        sourceGraphSHA256=shared.sha(shared.GRAPH),
                        geometrySemantics='Raw independent neural world gauge, no ground-truth calibration')
        shared.save(clip / 'manifest.json', manifest)
        clips.append(dict(videoId=video, output=str(clip), status='prepared'))
    contact.save(output / 'contacts.png')
    manifest = dict(selectedVideos=ids, clips=clips, observationCount=272, selectedEdges=selected_edges,
                    scopeFingerprint=shared.FINGERPRINT, projectSHA256=hashlib.sha256(snapshot).hexdigest(),
                    scriptSHA256=shared.sha(__file__), criteria=CRITERIA)
    shared.save(output / 'manifest.json', manifest)
    shared.save(output / 'run.json', dict(status='prepared', mode='selected_pervideo_auto_stitch', clips=clips))
    return manifest


def inference(output):
    import torch
    import world_gpu
    manifest = json.loads((output / 'manifest.json').read_text())
    started = time.monotonic()
    model, loading = world_gpu.load_gpu_model()
    shared.save(output / 'model.json', loading)
    print(json.dumps(dict(event='model_loaded', output=str(output), clips=34, framesPerClip=8, size=224)), flush=True)
    for number, record in enumerate(manifest['clips']):
        clip = Path(record['output'])
        local = json.loads((clip / 'manifest.json').read_text())
        report = dict(status='running', mode='pervideo_auto', videoId=record['videoId'],
                      samples=local['inputs'], quality='UNVALIDATED raw inferred local geometry')
        start = time.monotonic()
        try:
            arrays, metrics = world_gpu.infer_window(model, [clip / s['file'] for s in local['inputs']],
                                                     size=224, precision='amp-fp16', max_views=8)
            np.savez_compressed(clip / 'predictions.npz', **arrays)
            report.update(metrics)
            report['finite_arrays'] = {k: bool(np.isfinite(v).all()) for k, v in arrays.items()}
            report['positive_depth_fraction'] = float(np.mean(arrays['depth_z'] > 0))
            report['cloud'] = shared.export(clip, arrays, local)
            report['samples'] = local['inputs']
            report['resolution'] = metrics['resolution']
            poses, K = arrays['camera_poses'], arrays['intrinsics']
            report['pose_determinants'] = np.linalg.det(poses[:, :3, :3]).tolist()
            report['positive_focal'] = bool((K[:, [0, 1], [0, 1]] > 0).all())
            report['status'] = ('completed' if all(report['finite_arrays'].values())
                                and report['positive_depth_fraction'] == 1. and report['positive_focal'] else 'invalid')
            del arrays
        except Exception as error:
            report.update(status='failed', error=repr(error), traceback=traceback.format_exc())
            traceback.print_exc()
        report['elapsed_seconds'] = time.monotonic()-start
        record.update(status=report['status'], forward_seconds=report.get('forward_seconds'))
        shared.save(clip / 'run.json', report)
        shared.save(output / 'run.json', dict(status='inference_running', clips=manifest['clips'],
                    completed=number+1, elapsed_seconds=time.monotonic()-started))
        print(json.dumps(dict(event='video_completed', number=number+1, total=34, videoId=record['videoId'],
                              output=str(clip), status=report['status'], forward_seconds=report.get('forward_seconds'),
                              points=report.get('cloud', {}).get('points'))), flush=True)
        gc.collect()
    del model
    gc.collect()
    torch.cuda.empty_cache()
    shared.save(output / 'inference.json', dict(clips=manifest['clips'], elapsed_seconds=time.monotonic()-started,
                peak_rss_kib=resource.getrusage(resource.RUSAGE_SELF).ru_maxrss,
                human_project_unchanged=shared.sha(shared.PROJECT) == manifest['projectSHA256']))
    print(json.dumps(dict(event='inference_complete', output=str(output), elapsed_seconds=time.monotonic()-started)), flush=True)


def transform(matrix, points):
    return np.asarray(points) @ matrix[:3, :3].T + matrix[:3, 3]


def scale_of(matrix):
    return float(np.cbrt(np.linalg.det(matrix[:3, :3])))


def fit_sim3(source, target, weights=None):
    """Positive-scale, proper-rotation weighted Umeyama; reject collinear anchors."""
    source, target = np.asarray(source, float), np.asarray(target, float)
    if len(source) < 3 or source.shape != target.shape or not np.isfinite([source, target]).all():
        raise ValueError('Need three finite corresponding XYZ anchors')
    weights = np.ones(len(source)) if weights is None else np.asarray(weights, float)
    weights = weights / weights.sum()
    ca, cb = weights @ source, weights @ target
    a, b = source-ca, target-cb
    singular = np.linalg.svd(a*np.sqrt(weights[:, None]), compute_uv=False)
    target_singular = np.linalg.svd(b*np.sqrt(weights[:, None]), compute_uv=False)
    if min(singular[1]/max(singular[0], 1e-15), target_singular[1]/max(target_singular[0], 1e-15)) < CRITERIA['rank_second_over_first']:
        raise ValueError('Collinear or spatially degenerate anchor geometry')
    u, d, vt = np.linalg.svd((b*weights[:, None]).T @ a)
    signs = np.ones(3)
    signs[2] = np.linalg.det(u @ vt)
    rotation = (u*signs) @ vt
    scale = float(d @ signs / np.sum(weights[:, None]*a*a))
    if not np.isfinite(scale) or scale <= 0:
        raise ValueError('Nonpositive Sim3 scale')
    matrix = np.eye(4)
    matrix[:3, :3] = scale*rotation
    matrix[:3, 3] = cb-scale*rotation @ ca
    return matrix


def relative_errors(matrix, a, b, za, zb):
    """matrix maps B to A; no shared-camera-baseline normalization."""
    denominator = np.maximum((np.asarray(za)+scale_of(matrix)*np.asarray(zb))*.5, 1e-8)
    return np.linalg.norm(np.asarray(a)-transform(matrix, b), axis=1)/denominator


def robust_sim3(a, b, za, zb, seed=2300):
    rng = np.random.default_rng(seed)
    best, best_count, best_score = None, 0, np.inf
    if len(a) < CRITERIA['min_pair_inliers']:
        raise ValueError(f'fit_correspondence_count={len(a)} must be >= {CRITERIA["min_pair_inliers"]}')
    for _ in range(192):
        ids = rng.choice(len(a), 3, replace=False)
        try:
            matrix = fit_sim3(b[ids], a[ids])
        except ValueError:
            continue
        scale = scale_of(matrix)
        if not CRITERIA['scale_min'] <= scale <= CRITERIA['scale_max']:
            continue
        errors = relative_errors(matrix, a, b, za, zb)
        inliers = errors < CRITERIA['sim3_inlier_relative_depth']
        count = int(inliers.sum())
        score = float(np.median(errors[inliers])) if count else np.inf
        if count > best_count or count == best_count and score < best_score:
            best, best_count, best_score = inliers, count, score
    if best is None or best_count < CRITERIA['min_pair_inliers']:
        raise ValueError(f'nondegenerate_sim3_inlier_count={best_count} must be >= {CRITERIA["min_pair_inliers"]}')
    matrix = fit_sim3(b[best], a[best])
    for _ in range(3):
        errors = relative_errors(matrix, a, b, za, zb)
        best = errors < CRITERIA['sim3_inlier_relative_depth']
        if best.sum() < CRITERIA['min_pair_inliers']:
            raise ValueError(f'refitted_sim3_inlier_count={int(best.sum())} must be >= {CRITERIA["min_pair_inliers"]}')
        matrix = fit_sim3(b[best], a[best], np.minimum(1., .02/np.maximum(errors[best], 1e-8)))
    return matrix, relative_errors(matrix, a, b, za, zb)


def endpoint_states(edges, video_ids):
    result = {}
    for edge in edges:
        video = edge.get('videoId')
        if video not in video_ids:
            continue
        result.setdefault((video, 0), set()).add(edge['from'])
        result.setdefault((video, 7), set()).add(edge['to'])
    return result


def same_capture(rgb_mae, corners, inliers):
    return (rgb_mae <= CRITERIA['endpoint_rgb_mae'] and inliers >= CRITERIA['min_pair_inliers']
            and corners <= CRITERIA['endpoint_homography_corner_pixels'])


def rotation_degrees(matrix):
    rotation = matrix[:3, :3]/scale_of(matrix)
    return float(np.degrees(np.arccos(np.clip((np.trace(rotation)-1)*.5, -1., 1.))))


def reprojection_errors(matrix, rows, table, inputs, cameras):
    errors, positive = [], []
    for source_side, target_side, M in (('b', 'a', matrix), ('a', 'b', np.linalg.inv(matrix))):
        world = transform(M, table[source_side+'Point'][rows])
        indices = table[target_side+'Input'][rows]
        for index in np.unique(indices):
            keep = indices == index
            camera = cameras[int(index)]
            inv = np.linalg.inv(camera['cam2world'])
            xyz = transform(inv, world[keep])
            projection = xyz @ np.asarray(camera['intrinsics']).T
            valid = xyz[:, 2] > 0
            uv = projection[:, :2]/np.maximum(projection[:, 2:], 1e-8)
            native = (uv+.5)*([320, 240]/np.asarray(camera['image_wh']))-.5
            e = np.linalg.norm(native-table['nativeXY'+target_side.upper()][rows][keep], axis=1)
            errors.extend(e[valid & np.isfinite(e)].tolist())
            positive.extend(valid.tolist())
    return dict(median=float(np.median(errors)) if errors else 1e9,
                p90=float(np.percentile(errors, 90)) if errors else 1e9,
                positive_fraction=float(np.mean(positive)) if positive else 0., errors=errors)


def components(video_ids, edges):
    neighbors = {v: set() for v in video_ids}
    for edge in edges:
        a, b = edge['videos']
        neighbors[a].add(b); neighbors[b].add(a)
    result, visited = [], set()
    for video in video_ids:
        if video in visited:
            continue
        group, queue = [], [video]
        while queue:
            v = queue.pop()
            if v in visited:
                continue
            visited.add(v); group.append(v)
            queue.extend(neighbors[v]-visited)
        result.append([v for v in video_ids if v in group])
    return result


def initial_transforms(videos, edges):
    reference = '0008a0c3' if '0008a0c3' in videos else videos[0]
    matrices = {reference: np.eye(4)}
    queue = [reference]
    while queue:
        a = queue.pop(0)
        for edge in sorted(edges, key=lambda e: e.get('fit_median', 1)):
            x, y = edge['videos']
            if a == x and y not in matrices:
                matrices[y] = matrices[x] @ np.asarray(edge['b_to_a'])
                queue.append(y)
            elif a == y and x not in matrices:
                matrices[x] = matrices[y] @ np.linalg.inv(edge['b_to_a'])
                queue.append(x)
    if set(matrices) != set(videos):
        raise ValueError('Disconnected component must not share a gauge')
    return matrices, reference


def refine_tracks(videos, transforms, reference, tracks, iterations=25):
    """Block-coordinate robust generalized Procrustes with ONE XYZ per shared track."""
    matrices = {v: t.copy() for v, t in transforms.items()}
    history = []
    world = np.zeros((len(tracks), 3))
    for iteration in range(iterations):
        observations = {v: [] for v in videos}
        costs = []
        for track_id, track in enumerate(tracks):
            xyz = np.array([transform(matrices[o['videoId']], o['point']) for o in track])
            depths = np.array([scale_of(matrices[o['videoId']])*o['depth'] for o in track])
            centre = np.median(xyz, axis=0)
            for _ in range(3):
                residuals = np.linalg.norm(xyz-centre, axis=1)
                weights = np.minimum(1., .03*depths/np.maximum(residuals, 1e-8)) / np.maximum(depths, 1e-8)**2
                centre = np.average(xyz, axis=0, weights=weights)
            world[track_id] = centre
            for obs, weight, point, depth in zip(track, weights, xyz, depths):
                observations[obs['videoId']].append((obs['point'], centre, weight))
                costs.append(float(np.linalg.norm(point-centre)/max(depth, 1e-8)))
        previous = {v: t.copy() for v, t in matrices.items()}
        for video in videos:
            if video == reference or len(observations[video]) < 3:
                continue
            a, b, w = zip(*observations[video])
            try:
                candidate = fit_sim3(a, b, w)
                if .02 <= scale_of(candidate) <= 50.:
                    matrices[video] = candidate
            except ValueError:
                pass
        change = max(float(np.max(np.abs(matrices[v]-previous[v]))) for v in videos)
        history.append(dict(iteration=iteration, median_relative_residual=float(np.median(costs)) if costs else None,
                            max_transform_change=change))
        if change < 1e-7:
            break
    # Recompute the single shared coordinate using the final whole-movie transforms.
    for i, track in enumerate(tracks):
        xyz = np.array([transform(matrices[o['videoId']], o['point']) for o in track])
        depths = np.array([scale_of(matrices[o['videoId']])*o['depth'] for o in track])
        centre = np.median(xyz, axis=0)
        for _ in range(3):
            weights = np.minimum(1., .03*depths/np.maximum(np.linalg.norm(xyz-centre, axis=1), 1e-8)) / np.maximum(depths, 1e-8)**2
            centre = np.average(xyz, axis=0, weights=weights)
        world[i] = centre
    return matrices, world, history


def automatic_edges(output, manifest):
    if (output / 'automatic-observations.npz').exists():
        raise ValueError('Existing stitching evidence is historical; use a new output directory, never overwrite it')
    import cv2
    cv2.setNumThreads(2)
    cv2.setRNGSeed(2300)
    inputs, features, thumbs, rgb_images, local, cameras = [], [], [], [], {}, []
    sift = cv2.SIFT_create(nfeatures=700)
    for record in manifest['clips']:
        clip = Path(record['output'])
        run = json.loads((clip / 'run.json').read_text())
        if run['status'] != 'completed':
            continue
        video = record['videoId']
        cm = json.loads((clip / 'manifest.json').read_text())
        cameras.extend(json.loads((clip / 'cameras.json').read_text())['cameras'])
        with np.load(clip / 'predictions.npz') as raw:
            local[video] = dict(points=raw['pts3d'], depth=raw['depth_z'])
        for slot, sample in enumerate(cm['inputs']):
            image = cv2.imread(str(clip / sample['file']))
            gray = cv2.cvtColor(image, cv2.COLOR_BGR2GRAY)
            features.append(canonical_features(*sift.detectAndCompute(gray, (gray > 10).astype(np.uint8)*255)))
            thumbs.append(cv2.resize(image, (20, 15)).astype(np.float32).reshape(-1))
            rgb_images.append(image)
            inputs.append(dict(**sample, slot=slot, videoId=video, absoluteFile=str(clip / sample['file'])))
    shared.save(output / 'automatic-inputs.json', inputs)
    states = endpoint_states(manifest['selectedEdges'], set(manifest['selectedVideos']))
    thumbs = np.stack(thumbs)
    distances = np.mean((thumbs[:, None]-thumbs[None])**2, axis=-1)
    candidates = set()
    for i, sample in enumerate(inputs):
        # Local selected-only overlap index, then actual native feature verification.
        others = [int(j) for j in np.argsort(distances[i]) if inputs[j]['videoId'] != sample['videoId']]
        for j in others[:4]:
            candidates.add(tuple(sorted((i, j))))
        if sample['slot'] not in (0, 7):
            continue
        state = states.get((sample['videoId'], sample['slot']), set())
        for j, other in enumerate(inputs):
            if j > i and other['videoId'] != sample['videoId'] and state & states.get((other['videoId'], other['slot']), set()):
                candidates.add((i, j))
    columns = {k: [] for k in ('aPoint', 'bPoint', 'aDepth', 'bDepth', 'aInput', 'bInput',
                'aFeature', 'bFeature', 'nativeXYA', 'nativeXYB', 'inlier2D', 'valid', 'pairID')}
    pairs, row_count = [], 0
    matcher = cv2.BFMatcher(cv2.NORM_L2)
    for pair_id, (i, j) in enumerate(sorted(candidates)):
        ai, bi = inputs[i], inputs[j]
        ka, da, aid = features[i]; kb, db, bid = features[j]
        pair = dict(inputs=[i, j], videos=[ai['videoId'], bi['videoId']], rowStart=row_count, rowCount=0,
                    sharedStates=sorted(states.get((ai['videoId'], ai['slot']), set()) & states.get((bi['videoId'], bi['slot']), set())),
                    sameCapture=False, independentParallaxEvidence=False)
        pairs.append(pair)
        if da is None or db is None or min(len(da), len(db)) < 2:
            continue
        f = {m.queryIdx: m.trainIdx for p in matcher.knnMatch(da, db, k=2) if len(p) == 2
             for m, n in [p] if m.distance < CRITERIA['ratio']*n.distance}
        r = {m.queryIdx: m.trainIdx for p in matcher.knnMatch(db, da, k=2) if len(p) == 2
             for m, n in [p] if m.distance < CRITERIA['ratio']*n.distance}
        matches = [(a, b) for a, b in f.items() if r.get(b) == a]
        pair['mutualRatioMatches'] = len(matches)
        if len(matches) < 20:
            continue
        a = np.array([ka[x].pt for x, _ in matches], dtype=np.float32)
        b = np.array([kb[y].pt for _, y in matches], dtype=np.float32)
        _, fm = cv2.findFundamentalMat(a, b, cv2.FM_RANSAC, CRITERIA['ransac_pixels'], .999)
        mask = np.zeros(len(a), bool) if fm is None else fm.reshape(-1).astype(bool)
        if pair['sharedStates']:
            H, hm = cv2.findHomography(a, b, cv2.RANSAC, 2.)
            mae = float(np.mean(np.abs(rgb_images[i].astype(float)-rgb_images[j]))/255)
            corners = np.array([[[0., 0.], [319., 0.], [319., 239.], [0., 239.]]], dtype=np.float32)
            displacement = float(np.max(np.linalg.norm(cv2.perspectiveTransform(corners, H)-corners, axis=-1))) if H is not None else 1e9
            if not np.isfinite(displacement):
                displacement = 1e9
            pair.update(endpointRGBMAE=mae, endpointHomographyCornerPixels=displacement,
                        endpointHomography=H.tolist() if H is not None else None)
            if same_capture(mae, displacement, int(hm.sum()) if hm is not None else 0):
                mask = hm.reshape(-1).astype(bool)
                pair['sameCapture'] = True
        # Exact aliases are retained as capture ties, never counted as independent views.
        pair['exactRGBAlias'] = ai['aliases'][0]['rgbSHA256'] == bi['aliases'][0]['rgbSHA256']
        pa, za, va = sample_native_surface(local[ai['videoId']]['points'][ai['slot']],
                                          local[ai['videoId']]['depth'][ai['slot']], a, ai['native_wh'])
        pb, zb, vb = sample_native_surface(local[bi['videoId']]['points'][bi['slot']],
                                          local[bi['videoId']]['depth'][bi['slot']], b, bi['native_wh'])
        valid = va & vb
        pair['invalidSurfaceSamples'] = int((~valid).sum())
        keep = mask & valid
        spread = [float(np.prod(np.ptp(x[keep], axis=0))/(320*240)) if keep.any() else 0. for x in (a, b)]
        pair.update(nativeBBoxAreaFraction=spread, inlierCount=int(keep.sum()),
                    spatiallySupported=bool(keep.sum() >= 20 and min(spread) >= CRITERIA['min_native_bbox_area']),
                    rowCount=len(matches))
        values = dict(aPoint=pa, bPoint=pb, aDepth=za.reshape(-1), bDepth=zb.reshape(-1),
                      aInput=np.full(len(a), i), bInput=np.full(len(a), j),
                       aFeature=aid[[x for x, _ in matches]], bFeature=bid[[y for _, y in matches]],
                      nativeXYA=a, nativeXYB=b, inlier2D=mask, valid=valid, pairID=np.full(len(a), pair_id))
        for key, value in values.items():
            columns[key].append(value)
        row_count += len(matches)
    table = {k: (np.concatenate(v) if v else np.empty((0, 3) if k in ('aPoint', 'bPoint') else (0, 2) if k in ('nativeXYA', 'nativeXYB') else (0,)))
             .astype(np.float32 if k in ('aPoint', 'bPoint', 'aDepth', 'bDepth', 'nativeXYA', 'nativeXYB')
                      else bool if k in ('inlier2D', 'valid') else np.int64 if k in ('aFeature', 'bFeature')
                      else np.int32) for k, v in columns.items()}
    for side in ('a', 'b'):
        table[side+'Heldout'] = np.zeros(len(table['pairID']), dtype=bool)
        for i in np.unique(table[side+'Input']):
            rows = table[side+'Input'] == i
            table[side+'Heldout'][rows] = spatial_heldout(inputs[i]['aliases'][0]['rgbSHA256'],
                                                       table['nativeXY'+side.upper()][rows])
    np.savez_compressed(output / 'automatic-observations.npz', **table)
    shared.save(output / 'automatic-pairs.json', pairs)
    del local, rgb_images, features, thumbs, distances
    gc.collect()
    groups = {}
    for pair_id, pair in enumerate(pairs):
        if pair.get('spatiallySupported'):
            groups.setdefault(tuple(pair['videos']), []).append(pair_id)
    edges = []
    for number, (videos, pair_ids) in enumerate(sorted(groups.items())):
        rows = np.flatnonzero(np.isin(table['pairID'], pair_ids) & table['inlier2D'] & table['valid'])
        # Global spatial split: duplicate descriptors and aliases cannot cross the split.
        hold = table['aHeldout'][rows] | table['bHeldout'][rows]
        fit, test = rows[~hold], rows[hold]
        edge = dict(videos=list(videos), pairIDs=pair_ids, fitRows=fit.tolist(), heldoutRows=test.tolist(),
                    accepted=False, evidenceVersion=EVIDENCE_VERSION,
                    heldoutSemantics='Image-content/native-spatial-cell split; excluded from ALL transforms/shared-anchor fits, used for compatibility gate, not unbiased ground truth',
                    verifiedSameCapturePairs=sum(pairs[p]['sameCapture'] for p in pair_ids),
                    nonAliasImagePairs=sum(not pairs[p]['exactRGBAlias'] and not pairs[p]['sameCapture'] for p in pair_ids))
        try:
            if len(test) < 5:
                raise ValueError(f'heldout_observation_count={len(test)} must be >= 5')
            matrix, error = robust_sim3(*(table[k][fit] for k in ('aPoint', 'bPoint', 'aDepth', 'bDepth')), seed=2300+number)
            test_error = relative_errors(matrix, *(table[k][test] for k in ('aPoint', 'bPoint', 'aDepth', 'bDepth')))
            edge.update(b_to_a=matrix.tolist(), scale=scale_of(matrix), fit_median=float(np.median(error)),
                        fit_p90=float(np.percentile(error, 90)), heldout_median=float(np.median(test_error)),
                        heldout_p90=float(np.percentile(test_error, 90)), fitErrors=error.tolist(), heldoutErrors=test_error.tolist(),
                        fitInlierRows=fit[error < CRITERIA['sim3_inlier_relative_depth']].tolist())
            ray = reprojection_errors(matrix, test, table, inputs, cameras)
            edge['heldoutCrossReprojectionNative'] = ray
            camera_checks = []
            extent = max(float(np.percentile(np.linalg.norm(table['aPoint'][fit]-np.median(table['aPoint'][fit], axis=0), axis=1), 90)), 1e-6)
            for pair_id in pair_ids:
                if not pairs[pair_id]['sameCapture']:
                    continue
                ia, ib = pairs[pair_id]['inputs']
                ca, cb = np.asarray(cameras[ia]['cam2world']), np.asarray(cameras[ib]['cam2world'])
                delta = np.linalg.inv(ca) @ matrix @ cb
                camera_checks.append(dict(pairID=pair_id,
                    centre_distance_over_scene_extent=float(np.linalg.norm(ca[:3, 3]-transform(matrix, cb[:3, 3]))/extent),
                    rotation_degrees=rotation_degrees(delta), scene_extent=extent,
                    semantics='Same-photo camera diagnostic; NOT dividing by shared-camera baseline'))
            edge['sameCaptureCameraChecks'] = camera_checks
            edge['gateFailures'] = gate_failures(edge)
            edge['accepted'] = not edge['gateFailures']
            if not edge['accepted']:
                edge['rejection'] = '; '.join(edge['gateFailures'])
        except ValueError as error:
            edge['rejection'] = str(error)
            edge['gateFailures'] = [str(error)]
        edges.append(edge)
    shared.save(output / 'automatic-edges.json', edges)
    print(json.dumps(dict(event='automatic_edges', candidatePairs=len(pairs), spatiallySupportedPairs=sum(p.get('spatiallySupported', False) for p in pairs),
                          videoEdges=len(edges), acceptedEdges=sum(e['accepted'] for e in edges))), flush=True)
    return inputs, table, pairs, edges


def make_tracks(videos, edges, table, inputs):
    parents, members, data, adjacency = {}, {}, {}, {}
    def find(key):
        if key not in parents:
            parents[key] = key
            members[key] = {key[0]: key[1]}
        while parents[key] != key:
            parents[key] = parents[parents[key]]
            key = parents[key]
        return key
    for edge in edges:
        if not edge['accepted'] or not set(edge['videos']).issubset(videos):
            continue
        for row in edge['fitInlierRows']:
            if any(side+'Heldout' in table and table[side+'Heldout'][row] for side in ('a', 'b')):
                continue
            a = (int(table['aInput'][row]), int(canonical_feature_ids([table['nativeXYA'][row]])[0]))
            b = (int(table['bInput'][row]), int(canonical_feature_ids([table['nativeXYB'][row]])[0]))
            for key, side in ((a, 'a'), (b, 'b')):
                sample = inputs[key[0]]
                data[key] = dict(videoId=sample['videoId'], inputIndex=key[0], featureId=key[1],
                                 point=table[side+'Point'][row].astype(float), depth=float(table[side+'Depth'][row]),
                                 nativeXY=table['nativeXY'+side.upper()][row].tolist())
            ra, rb = find(a), find(b)
            # Reject the proposed link, not the two already consistent tracks.
            if ra != rb and any(i in members[ra] and members[ra][i] != feature
                                for i, feature in members[rb].items()):
                continue
            adjacency.setdefault(a, set()).add(b)
            adjacency.setdefault(b, set()).add(a)
            if ra != rb:
                parents[rb] = ra
                members[ra].update(members.pop(rb))
    groups = {}
    for key in parents:
        data[key]['linkedObservationKeys'] = sorted(adjacency.get(key, ()))
        groups.setdefault(find(key), []).append(data[key])
    tracks, seen = [], set()
    for track in groups.values():
        signature = tuple(sorted((o['inputIndex'], o['featureId']) for o in track))
        if len({o['videoId'] for o in track}) >= 2 and signature not in seen:
            tracks.append(track)
            seen.add(signature)
    return tracks


def global_edge_errors(edge, matrices, table, inputs, cameras, pairs):
    a, b = edge['videos']
    M = np.linalg.inv(matrices[a]) @ matrices[b]
    fit, test = np.array(edge['fitRows'], dtype=int), np.array(edge['heldoutRows'], dtype=int)
    fit_e = relative_errors(M, *(table[k][fit] for k in ('aPoint', 'bPoint', 'aDepth', 'bDepth')))
    test_e = relative_errors(M, *(table[k][test] for k in ('aPoint', 'bPoint', 'aDepth', 'bDepth')))
    delta = np.linalg.inv(np.asarray(edge['b_to_a'])) @ M
    extent = max(float(np.percentile(np.linalg.norm(table['bPoint'][fit]-np.median(table['bPoint'][fit], axis=0), axis=1), 90)), 1e-8)
    result = dict(fit_median=float(np.median(fit_e)), fit_p90=float(np.percentile(fit_e, 90)),
                  heldout_median=float(np.median(test_e)), heldout_p90=float(np.percentile(test_e, 90)),
                  heldoutErrors=test_e.tolist(), fitErrors=fit_e.tolist(),
                  loop_rotation_degrees=rotation_degrees(delta), loop_log_scale=float(np.log(scale_of(delta))),
                  loop_translation_over_scene_extent=float(np.linalg.norm(delta[:3, 3])/extent))
    result['heldoutCrossReprojectionNative'] = reprojection_errors(M, test, table, inputs, cameras)
    tie_checks = []
    extent_a = max(float(np.percentile(np.linalg.norm(table['aPoint'][fit]-np.median(table['aPoint'][fit], axis=0), axis=1), 90)), 1e-8)
    for pair_id in edge['pairIDs']:
        if not pairs[pair_id]['sameCapture']:
            continue
        ia, ib = pairs[pair_id]['inputs']
        ca, cb = np.asarray(cameras[ia]['cam2world']), np.asarray(cameras[ib]['cam2world'])
        delta_camera = np.linalg.inv(ca) @ M @ cb
        check = dict(pairID=pair_id,
                     centre_distance_over_scene_extent=float(np.linalg.norm(ca[:3, 3]-transform(M, cb[:3, 3]))/extent_a),
                     rotation_degrees=rotation_degrees(delta_camera))
        tie_checks.append(check)
    result['sameCaptureCameraChecks'] = tie_checks
    result['gateFailures'] = gate_failures(result)
    result['accepted'] = not result['gateFailures']
    if not result['accepted']:
        result['rejection'] = '; '.join(result['gateFailures'])
    return result


def binary_ply(path, vertices, colors):
    packed = np.empty(len(vertices), dtype=[('x', '<f4'), ('y', '<f4'), ('z', '<f4'),
                     ('red', 'u1'), ('green', 'u1'), ('blue', 'u1')])
    for i, name in enumerate(('x', 'y', 'z')):
        packed[name] = vertices[:, i]
    for i, name in enumerate(('red', 'green', 'blue')):
        packed[name] = colors[:, i]
    header = ('ply\nformat binary_little_endian 1.0\nelement vertex '+str(len(vertices))+
              '\nproperty float x\nproperty float y\nproperty float z\nproperty uchar red\nproperty uchar green\nproperty uchar blue\nend_header\n')
    with open(path, 'wb') as stream:
        stream.write(header.encode('ascii')); stream.write(packed.tobytes())


def export_component(output, number, videos, matrices, reference, tracks, world, history, edges, inputs):
    directory = output / 'components' / f'component-{number:02d}'
    directory.mkdir(parents=True, exist_ok=False)
    samples, cameras, points, colors, indices = [], [], [], [], []
    transforms = {}
    for video in videos:
        clip = output / 'clips' / video
        manifest = json.loads((clip / 'manifest.json').read_text())
        local_cameras = json.loads((clip / 'cameras.json').read_text())['cameras']
        M = matrices[video]
        scale = scale_of(M)
        rotation = M[:3, :3]/scale
        transforms[video] = dict(matrix=M.tolist(), scale=scale, rotation=rotation.tolist(), translation=M[:3, 3].tolist(),
                                 semantics='ONE positive-scale proper rigid Sim3 for the ENTIRE video; not per-frame deformation')
        offset = len(samples)
        with np.load(clip / 'cloud.npz') as cloud:
            points.append(transform(M, cloud['vertices']).astype(np.float32))
            colors.append(cloud['colors'])
            indices.append(cloud['input_indices']+np.uint32(offset))
        for sample, camera in zip(manifest['inputs'], local_cameras):
            merged = dict(sample, sourceFrame=1000+len(samples), originalLogicalID=sample['sourceFrame'],
                          file=os.path.relpath(clip / sample['file'], directory), localRawDirectory=os.path.relpath(clip, directory),
                          rawDepthScale=scale)
            samples.append(merged)
            pose = np.asarray(camera['cam2world'])
            global_pose = np.eye(4)
            global_pose[:3, :3] = rotation @ pose[:3, :3]
            global_pose[:3, 3] = transform(M, pose[:3, 3])
            cameras.append(dict(sample=merged, cam2world=global_pose.tolist(), intrinsics=camera['intrinsics'],
                                image_wh=camera['image_wh'], localRawCam2World=pose.tolist(), rawDepthScale=scale))
    vertices, color, source = np.concatenate(points), np.concatenate(colors), np.concatenate(indices)
    del points, colors, indices
    np.savez_compressed(directory / 'cloud.npz', vertices=vertices, colors=color, input_indices=source)
    binary_ply(directory / 'pointcloud.ply', vertices, color)
    del vertices, color, source
    shared.save(directory / 'transforms.json', transforms)
    shared.save(directory / 'manifest.json', dict(selectedVideos=videos, inputs=samples, observationCount=len(samples),
                coverage=dict(representedVideos=len(videos), perVideo={v: [s['sourceVideoFrame'] for s in samples if s['sourceClipHash'] == v] for v in videos}),
                scopeFingerprint=shared.FINGERPRINT, componentGauge=reference,
                semantics='Only accepted rigid gauges in this component. Other components remain separate; cloud stage only, no walls/mesh/ground-truth claim'))
    shared.save(directory / 'cameras.json', dict(processed_wh=[224, 168], cameras=cameras,
                semantics='Global R@localR and sR@localCentre+t; K unchanged; raw depth scale separately recorded'))
    anchors = []
    for i, (track, X) in enumerate(zip(tracks, world)):
        observations, errors = [], []
        for o in track:
            v = o['videoId']
            sample = inputs[o['inputIndex']]
            point = transform(matrices[v], o['point'])
            relative = float(np.linalg.norm(point-X)/max(scale_of(matrices[v])*o['depth'], 1e-8))
            errors.append(relative)
            alias = sample['aliases'][0]
            observations.append(dict(videoId=v, sourceVideoFrame=sample['sourceVideoFrame'],
                pngSHA256=alias['pngSHA256'], rgbSHA256=alias['rgbSHA256'], sourceSHA256=alias['sourceSHA256'],
                nativeXY=o['nativeXY'], localRawPoint=o['point'].tolist(), depth=o['depth'],
                transformedPoint=point.tolist(), relativeResidual=relative, fitOnly=True,
                inputIndex=o['inputIndex'], featureId=o['featureId']))
        by_key = {(o['inputIndex'], o['featureId']): o for o in track}
        neighbors = {k: set(map(tuple, o.get('linkedObservationKeys', []))) for k, o in by_key.items()}
        triangles = []
        for ka in sorted(by_key):
            for kb in sorted(k for k in neighbors[ka] if k > ka):
                for kc in sorted(k for k in neighbors[ka] & neighbors[kb] if k > kb):
                    obs = [by_key[k] for k in (ka, kb, kc)]
                    if len({o['videoId'] for o in obs}) != 3:
                        continue
                    p = [transform(matrices[o['videoId']], o['point']) for o in obs]
                    depth = float(np.mean([scale_of(matrices[o['videoId']])*o['depth'] for o in obs]))
                    triangles.append(dict(observationKeys=[ka, kb, kc], maxPairDistanceOverMeanDepth=
                        max(float(np.linalg.norm(p[a]-p[b])) for a, b in ((0, 1), (1, 2), (0, 2)))/max(depth, 1e-8)))
        anchors.append(dict(id=f'auto-component{number:02d}-track{i:06d}', worldXYZ=X.tolist(),
                            observations=observations, automatic=True, humanConfirmed=False,
                            accepted=bool(np.median(errors) <= .03 and np.percentile(errors, 90) <= .10),
                            closedThreeVideoFeatureCycles=triangles,
                            independentParallax='Not established by shared captured-photo aliases'))
    shared.save(directory / 'automatic-anchors.json', dict(anchors=anchors, variableSemantics='ONE shared XYZ variable per automatic track, jointly refined with whole-video transforms',
                humanProjectModified=False, inferredNotGroundTruth=True))
    local_edges = [e for e in edges if e['accepted'] and set(e['videos']).issubset(videos)]
    report = dict(status='completed', mode='selected_pervideo_sim3_component', selectedVideos=videos,
                   evidenceVersion=EVIDENCE_VERSION,
                  samples=len(samples), reference=reference, positiveScaleRigidOnly=True,
                  anchors=len(anchors), acceptedAnchors=sum(a['accepted'] for a in anchors),
                  threeOrMoreVideoTracks=sum(len({o['videoId'] for o in t}) >= 3 for t in tracks),
                  closedThreeVideoFeatureCycles=sum(len(a['closedThreeVideoFeatureCycles']) for a in anchors),
                  edges=len(local_edges), independentGraphLoops=max(0, len(local_edges)-len(videos)+1),
                  refinement=history, edgeResiduals=[dict(videos=e['videos'], **e['global']) for e in local_edges],
                  quality='Compatibility gates only; no ground-truth or solid-wall/mesh claim; visual inspection required')
    shared.save(directory / 'run.json', report)
    print(json.dumps(dict(event='component_completed', output=str(directory), selectedVideos=len(videos), anchors=len(anchors))), flush=True)
    return dict(id=number, output=str(directory), selectedVideos=videos, anchors=len(anchors),
                acceptedAnchors=report['acceptedAnchors'], tracks3Plus=report['threeOrMoreVideoTracks'],
                closedThreeVideoFeatureCycles=report['closedThreeVideoFeatureCycles'],
                independentGraphLoops=report['independentGraphLoops'])


def stitch(output):
    started = time.monotonic()
    manifest = json.loads((output / 'manifest.json').read_text())
    inference_report = json.loads((output / 'inference.json').read_text())
    if shared.sha(shared.PROJECT) != manifest['projectSHA256']:
        raise ValueError('Human project changed: refusing a different selection')
    inputs, table, pairs, edges = automatic_edges(output, manifest)
    cameras = []
    for record in inference_report['clips']:
        if record['status'] == 'completed':
            cameras.extend(json.loads((Path(record['output']) / 'cameras.json').read_text())['cameras'])
    good_videos = [c['videoId'] for c in inference_report['clips'] if c['status'] == 'completed']
    refinement_passes = []
    final_groups = []
    for pruning_pass in range(4):
        active = [e for e in edges if e['accepted']]
        final_groups, rejected = [], []
        for videos in components(good_videos, active):
            local_edges = [e for e in active if set(e['videos']).issubset(videos)]
            matrices, reference = initial_transforms(videos, local_edges)
            tracks = make_tracks(videos, local_edges, table, inputs)
            matrices, world, history = refine_tracks(videos, matrices, reference, tracks) if tracks else (matrices, np.empty((0, 3)), [])
            for edge in local_edges:
                edge['global'] = global_edge_errors(edge, matrices, table, inputs, cameras, pairs)
                if not edge['global']['accepted']:
                    rejected.append(edge)
            final_groups.append((videos, matrices, reference, tracks, world, history))
        refinement_passes.append(dict(passNumber=pruning_pass, components=len(final_groups),
                                      acceptedEdges=len(active), rejectedAfterLoopRefinement=len(rejected)))
        if not rejected:
            break
        if pruning_pass == 3:
            # Refuse any still-incompatible group rather than manufacture a shared map.
            incompatible = set(v for e in rejected for v in e['videos'])
            for group in final_groups:
                if incompatible.intersection(group[0]):
                    for edge in edges:
                        if set(edge['videos']).issubset(group[0]):
                            edge['accepted'] = False
                            failures = list(edge.get('global', {}).get('gateFailures', edge.get('gateFailures', [])))
                            failures.append('component_refinement_budget: component loop consistency did not converge within bounded refinement')
                            edge.update(gateFailures=failures, rejection='; '.join(failures))
            final_groups = [g for g in final_groups if not incompatible.intersection(g[0])]
            covered = {v for g in final_groups for v in g[0]}
            final_groups.extend(([v], {v: np.eye(4)}, v, [], np.empty((0, 3)), []) for v in good_videos if v not in covered)
            break
        for edge in rejected:
            failures = ['global: '+failure for failure in edge['global']['gateFailures']]
            edge.update(accepted=False, gateFailures=failures, rejection='; '.join(failures))
    shared.save(output / 'automatic-edges.json', edges)
    component_reports = []
    for number, group in enumerate(final_groups):
        component_reports.append(export_component(output, number, *group, edges, inputs))
    fit_errors, test_errors = [], []
    for edge in edges:
        if edge['accepted']:
            fit_errors.extend(edge['global']['fitErrors'])
            test_errors.extend(edge['global']['heldoutErrors'])
    def stats(errors):
        return dict(count=len(errors), median=float(np.median(errors)) if errors else None,
                    p90=float(np.percentile(errors, 90)) if errors else None)
    report = dict(status='completed', mode='selected_pervideo_auto_stitch', selectedVideos=manifest['selectedVideos'],
                  clips=inference_report['clips'], successfulVideos=len(good_videos), observations=len(inputs),
                  components=component_reports, acceptedEdges=sum(e['accepted'] for e in edges),
                   rejectedEdges=sum(not e['accepted'] for e in edges), criteria=CRITERIA,
                   evidenceHandling=dict(version=EVIDENCE_VERSION, featureIdentity='Exact native float32 XY bits; int64',
                       split='Stable RGB SHA256 identity + native spatial cell; identical RGB aliases share split',
                       historicalArtifacts='Unversioned artifacts retain descriptor-index splits and are historical only'),
                  verifiedSameCapturePairs=sum(p['sameCapture'] for p in pairs),
                  exactAliasPairs=sum(p.get('exactRGBAlias', False) for p in pairs),
                  fit=stats(fit_errors), heldoutCompatibility=stats(test_errors), refinementPasses=refinement_passes,
                  inference_seconds=inference_report['elapsed_seconds'], cpu_seconds=time.monotonic()-started,
                  cpu_peak_rss_kib=resource.getrusage(resource.RUSAGE_SELF).ru_maxrss,
                  stitchingScriptSHA256=shared.sha(__file__),
                  human_project_unchanged=shared.sha(shared.PROJECT) == manifest['projectSHA256'],
                  quality='Automatic compatibility experiment, not ground truth. Disconnected gauges remain separate. No solid walls/mesh.')
    shared.save(output / 'run.json', report)
    links = ''.join(f'<li><a href="components/component-{c["id"]:02d}/index.html">Component {c["id"]}: {len(c["selectedVideos"])} videos</a> '
                    + ', '.join(c['selectedVideos']) + '</li>' for c in component_reports)
    clips = ''.join(f'<li>{c["videoId"]}: {c["status"]} <a href="clips/{c["videoId"]}/index.html">local raw cloud</a></li>' for c in report['clips'])
    (output / 'index.html').write_text('<!doctype html><meta charset="utf-8"><title>Automatic selected-video stitch</title>'
        '<style>body{background:#181c22;color:#eee;font:16px monospace;max-width:1100px;margin:2em auto}a{color:#8cd9ff}</style>'
        '<h1>34 selected movies / eight frames each</h1><p>Automatic rigid compatibility experiment. Components are separate gauges, '
        'not arbitrarily placed into one map. Only raw point clouds, not solid walls or a mesh.</p><p><a href="contacts.png">272 native contacts</a> '
        '<a href="run.json">Numerical report</a></p><h2>Accepted Components</h2><ul>'+links+'</ul><h2>All Movies</h2><ul>'+clips+'</ul>')
    print(json.dumps({k: report[k] for k in ('status', 'successfulVideos', 'observations', 'acceptedEdges', 'rejectedEdges', 'fit', 'heldoutCompatibility', 'inference_seconds', 'cpu_seconds')}), flush=True)
    return report


def finalize(output):
    """Add the viewer's PLY download name without copying or changing any raw data."""
    report = json.loads((output / 'run.json').read_text())
    folders = [output / 'clips' / v for v in report['selectedVideos']]
    folders.extend(Path(c['output']) for c in report['components'])
    for folder in folders:
        source, alias = folder / 'pointcloud.ply', folder / 'cloud.ply'
        if source.exists() and not alias.exists():
            alias.hardlink_to(source)
    # Singleton components have byte-identical identity-gauge exports. Share storage,
    # leaving raw predictions and all visible file bytes unchanged.
    for component in report['components']:
        if len(component['selectedVideos']) != 1:
            continue
        clip = output / 'clips' / component['selectedVideos'][0]
        directory = Path(component['output'])
        for name in ('cloud.npz', 'pointcloud.ply', 'cloud.ply'):
            source, target = clip / name, directory / name
            if target.exists() and not source.samefile(target) and shared.sha(source) == shared.sha(target):
                temporary = target.with_name(target.name+'.hardlink-tmp')
                temporary.hardlink_to(source)
                temporary.replace(target)
    seen, size = set(), 0
    for path in output.rglob('*'):
        if path.is_file():
            info = path.stat()
            key = (info.st_dev, info.st_ino)
            if key not in seen:
                size += info.st_size
                seen.add(key)
    summary = dict(selectedVideos=34, observations=272, successfulVideos=report['successfulVideos'],
                   rawColoredPoints=sum(json.loads((output / 'clips' / v / 'run.json').read_text()).get('cloud', {}).get('points', 0)
                                        for v in report['selectedVideos']),
                   components=len(report['components']), componentSizes=sorted([len(c['selectedVideos']) for c in report['components']], reverse=True),
                   anchors=sum(c['anchors'] for c in report['components']),
                   threePlusVideoTracks=sum(c['tracks3Plus'] for c in report['components']),
                   closedThreeVideoFeatureCycles=sum(c['closedThreeVideoFeatureCycles'] for c in report['components']),
                   independentGraphLoops=sum(c['independentGraphLoops'] for c in report['components']),
                   retained_unique_inode_bytes=size, disk_free_bytes=shutil.disk_usage(output).free,
                   project_unchanged=shared.sha(shared.PROJECT) == json.loads((output / 'manifest.json').read_text())['projectSHA256'],
                   warning='Accepted-subset compatibility only; all34 did NOT cohere into one map. No solid-wall or mesh claim.')
    shared.save(output / 'summary.json', summary)
    print(json.dumps(summary), flush=True)
    return summary


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--infer', type=Path)
    parser.add_argument('--stitch', type=Path)
    parser.add_argument('--finalize', type=Path)
    parser.add_argument('--infer-only', action='store_true')
    args = parser.parse_args()
    if args.infer:
        inference(args.infer)
        return 0
    if args.stitch:
        stitch(args.stitch.resolve())
        finalize(args.stitch.resolve())
        return 0
    if args.finalize:
        finalize(args.finalize.resolve())
        return 0
    output = shared.WORLD / ('selected-stitch-' + time.strftime('%Y%m%dT%H%M%SZ', time.gmtime()))
    output.mkdir(exist_ok=False)
    print(json.dumps(dict(event='output', output=str(output))), flush=True)
    prepare(output)
    inference(output)
    if not args.infer_only:
        stitch(output)
        finalize(output)
    return 0


if __name__ == '__main__':
    raise SystemExit(main())

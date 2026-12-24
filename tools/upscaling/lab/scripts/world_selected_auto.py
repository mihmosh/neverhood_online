#!/usr/bin/env python3
"""One offline joint reconstruction of the exact saved 34-video selection."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import resource
import shutil
import signal
import subprocess
import sys
import time
import traceback

ROOT = Path(__file__).resolve().parents[1]
WORLD = ROOT / 'data/world-reconstruction'
PROJECT = WORLD / 'zone-map/project.json'
GRAPH = WORLD / 'opening-routes-20261025T011637Z-42d2ec0f/graph.json'
FINGERPRINT = 'abba9614448d8854c1cc423a8818b43b93eca1a60fc2f75df08bf7a2a70f31e5'


def save(path, value):
    path.write_text(json.dumps(value, indent=2, allow_nan=False))


def sha(path):
    h = hashlib.sha256()
    with open(path, 'rb') as stream:
        for block in iter(lambda: stream.read(8 * 1024**2), b''):
            h.update(block)
    return h.hexdigest()


def validate(project, workspace):
    ids = project['selectedVideos']
    if (project['revision'] != 1 or project['scopeFingerprint'] != FINGERPRINT
            or workspace.scope_fingerprint != FINGERPRINT or project['anchors']
            or len(ids) != 34 or len(set(ids)) != 34):
        raise ValueError('Expected exact revision1 / fingerprint / 34 videos / zero anchors')
    if workspace.graph['scope']['module'] != 2300 or workspace.graph['scope']['state'] != {'V_WALL_BROKEN': 0, 'isDemo': False}:
        raise ValueError('Not the normal Module2300 scope')
    if any(i not in workspace.videos or workspace.videos[i]['kind'] != 'motion' for i in ids):
        raise ValueError('Selection must contain only registry motion IDs')
    return ids


def frames_for(count):
    if count < 3:
        raise ValueError('Need three distinct source frames')
    return [0, (count - 1) // 2, count - 1]


def prepare(output):
    import numpy as np
    from PIL import Image, ImageDraw
    from world_zone_map_server import Workspace
    snapshot = PROJECT.read_bytes()
    (output / 'project.snapshot.json').write_bytes(snapshot)
    project = json.loads(snapshot)
    workspace = Workspace(GRAPH, world=WORLD, output=output / 'native-cache')
    ids = validate(project, workspace)
    (output / 'images').mkdir()
    inputs, observations, lookup = [], [], {}
    contact = Image.new('RGB', (960, 264 * 34), '#202020')
    draw = ImageDraw.Draw(contact)
    for row, video_id in enumerate(ids):
        video = workspace.videos[video_id]
        workspace.verify_source(video)
        for col, frame in enumerate(frames_for(video['frameCount'])):
            record = workspace.frame(video_id, frame)
            source = workspace.local_url(record['imageUrl'])
            with Image.open(source) as image:
                image = image.convert('RGB')
                rgb = np.asarray(image)
                key = (image.size, rgb.tobytes())
                alias = {k: record[k] for k in ('videoId', 'frame', 'pngSHA256', 'rgbSHA256', 'sourceSHA256')}
                if key not in lookup:
                    i = len(inputs)
                    lookup[key] = i
                    filename = f'images/{i:03d}-{video_id}-{frame:05d}.png'
                    shutil.copyfile(source, output / filename)
                    inputs.append(dict(sourceFrame=1000+i, sourceClipHash=video_id, sourceVideoFrame=frame,
                                       file=filename, native_wh=list(image.size), aliases=[]))
                i = lookup[key]
                inputs[i]['aliases'].append(alias)
                observations.append(dict(**alias, inputIndex=i))
                contact.paste(image, (320 * col, 264 * row))
                draw.text((320*col+4, 264*row+242), f'{video_id} frame {frame} / input {i}', fill='white')
    contact.save(output / 'contacts.png')
    coverage = {v: [o['frame'] for o in observations if o['videoId'] == v] for v in ids}
    if len(observations) != 102 or any(len(f) != 3 for f in coverage.values()):
        raise ValueError('Incomplete selected-video coverage')
    manifest = dict(selectedVideos=ids, observations=observations, observationCount=102, inputs=inputs,
                    coverage=dict(representedVideos=len(coverage), perVideo=coverage),
                    scope=workspace.graph['scope'], scopeFingerprint=FINGERPRINT, projectRevision=1,
                    projectSHA256=hashlib.sha256(snapshot).hexdigest(), graphSHA256=sha(GRAPH),
                    preparationScriptSHA256=sha(__file__),
                    deduplication='Exact native RGB bytes AND width/height; all selected aliases retained',
                    cameraSemantics='Joint neural estimates, not measured ground truth')
    save(output / 'manifest.json', manifest)
    cards = ''.join(f'<figure><img width="320" src="{s["file"]}"><figcaption>input {i}: '
                    + ', '.join(f'{a["videoId"]}/{a["frame"]}' for a in s['aliases']) + '</figcaption></figure>'
                    for i, s in enumerate(inputs))
    (output / 'index.html').write_text('<!doctype html><meta charset="utf-8"><title>Selected joint inputs</title>'
        '<style>body{background:#202020;color:white;font-family:monospace}main{display:flex;flex-wrap:wrap}figure{margin:8px;max-width:320px}</style>'
        '<h1>34 selected videos / 102 observations</h1><p>Joint inferred geometry, visual inspection required. '
        '<a href="viewer.html">Point cloud viewer</a></p><main>'+cards+'</main>')
    if PROJECT.read_bytes() != snapshot:
        raise ValueError('Human project changed during preparation')
    return manifest


def joint_infer(model, paths, size):
    import numpy as np
    import torch
    from mapanything.utils.image import load_images
    from torch.nn.attention import SDPBackend, sdpa_kernel
    views = load_images(list(map(str, paths)), resize_mode='longest_side', size=size,
                        norm_type='dinov2', patch_size=14)
    # Invert the actual DINO-normalized tensors, not a separately resized image.
    mean = torch.tensor([.485, .456, .406]).reshape(1, 3, 1, 1)
    std = torch.tensor([.229, .224, .225]).reshape(1, 3, 1, 1)
    rgb = np.stack([((v['img'].cpu()*std+mean).clamp(0, 1)*255).round().to(torch.uint8)
                    .squeeze(0).permute(1, 2, 0).numpy() for v in views])
    hashes = [hashlib.sha256(v['img'].numpy().tobytes()).hexdigest() for v in views]
    torch.cuda.synchronize()
    torch.cuda.reset_peak_memory_stats()
    start = time.monotonic()
    def deadline(signum, frame):
        raise TimeoutError('Joint forward exceeded hard 300-second budget')
    old = signal.signal(signal.SIGALRM, deadline)
    signal.alarm(300)
    try:
        with torch.inference_mode(), sdpa_kernel(SDPBackend.EFFICIENT_ATTENTION):
            predictions = model.infer(views, memory_efficient_inference=True, minibatch_size=1,
                                      use_amp=True, amp_dtype='fp16', apply_mask=False,
                                      mask_edges=False, use_multiview_confidence=False)
        torch.cuda.synchronize()
    finally:
        signal.alarm(0)
        signal.signal(signal.SIGALRM, old)
    metrics = dict(forward_seconds=time.monotonic()-start, preprocessing_sha256=hashes,
                   cuda_peak_allocated_bytes=torch.cuda.max_memory_allocated(),
                   cuda_peak_reserved_bytes=torch.cuda.max_memory_reserved())
    arrays = {}
    for i, prediction in enumerate(predictions):
        for key, value in prediction.items():
            if torch.is_tensor(value):
                arrays[f'view_{i:03d}__{key}'] = value.detach().cpu().numpy()
    for key in predictions[0]:
        if torch.is_tensor(predictions[0][key]):
            arrays[key] = np.concatenate([p[key].detach().cpu().numpy() for p in predictions], axis=0)
    arrays['rgb'] = rgb
    return arrays, metrics


def export(output, arrays, manifest):
    import numpy as np
    pts, rgb = arrays['pts3d'], arrays['rgb']
    if pts.shape != rgb.shape or pts.shape[0] != len(manifest['inputs']):
        raise ValueError('Raw world pointmap / RGB shape mismatch')
    valid = np.isfinite(pts).all(axis=-1) & np.any(rgb != 0, axis=-1)
    vertices = pts[valid].astype(np.float32)
    colors = rgb[valid].astype(np.uint8)
    indices = np.broadcast_to(np.arange(len(pts), dtype=np.uint32)[:, None, None], valid.shape)[valid]
    np.savez_compressed(output / 'cloud.npz', vertices=vertices, colors=colors, input_indices=indices)
    packed = np.empty(len(vertices), dtype=[('x', '<f4'), ('y', '<f4'), ('z', '<f4'),
                                          ('red', 'u1'), ('green', 'u1'), ('blue', 'u1')])
    for i, name in enumerate(('x', 'y', 'z')):
        packed[name] = vertices[:, i]
    for i, name in enumerate(('red', 'green', 'blue')):
        packed[name] = colors[:, i]
    header = ('ply\nformat binary_little_endian 1.0\nelement vertex '+str(len(vertices))+
              '\nproperty float x\nproperty float y\nproperty float z\nproperty uchar red\nproperty uchar green\nproperty uchar blue\nend_header\n')
    with open(output / 'pointcloud.ply', 'wb') as stream:
        stream.write(header.encode('ascii'))
        stream.write(packed.tobytes())
    wh = [rgb.shape[2], rgb.shape[1]]
    cameras = []
    for i, (sample, pose, k) in enumerate(zip(manifest['inputs'], arrays['camera_poses'], arrays['intrinsics'])):
        local = (pts[i]-pose[:3, 3]) @ pose[:3, :3]
        projected = local @ k.T
        yy, xx = np.indices(local.shape[:2])
        usable = np.isfinite(projected).all(-1) & (local[..., 2] > 0)
        errors = np.linalg.norm(projected[usable, :2]/projected[usable, 2:]
                                - np.stack((xx, yy), -1)[usable], axis=-1)
        fit = dict(count=len(errors), median_px=float(np.median(errors)) if len(errors) else None,
                   p90_px=float(np.percentile(errors, 90)) if len(errors) else None)
        cameras.append(dict(sample=sample, cam2world=pose.tolist(), intrinsics=k.tolist(), image_wh=wh,
                            projectionModel='Pinhole approximation to predicted rays; not exact calibration',
                            pinholeFit=fit))
    save(output / 'cameras.json', dict(processed_wh=wh, cameras=cameras,
         semantics=manifest.get('cameraSemantics',
             'Raw inferred C2W and fitted pinhole K; pinholeFit measures source-ray mismatch. Aliases are not independent evidence.')))
    return dict(points=len(vertices), cameras=len(cameras), processed_wh=wh,
                construction=manifest.get('geometryConstruction',
                    'RAW joint WORLD pts3d; finite nonblack observed RGB only; no pinhole regeneration, affine depth fitting, mesh or fusion'))


def bilinear_native(field, xy, native_wh):
    """PIL resize pixel-centre mapping; this scope has an exact 4:3 resize, no crop."""
    import numpy as np
    h, w = field.shape[:2]
    if abs(w / h - native_wh[0] / native_wh[1]) > 1e-8:
        raise ValueError('Audit requires uncropped matching-aspect native/processed images')
    uv = (np.asarray(xy) + .5) * ([w, h] / np.asarray(native_wh)) - .5
    valid = (uv >= 0).all(1) & (uv <= [w-1, h-1]).all(1)
    uv = np.clip(uv, [0, 0], [w-1, h-1])
    lo = np.floor(uv).astype(int)
    hi = np.minimum(lo+1, [w-1, h-1])
    d = uv-lo
    a = field[lo[:, 1], lo[:, 0]]
    b = field[lo[:, 1], hi[:, 0]]
    c = field[hi[:, 1], lo[:, 0]]
    e = field[hi[:, 1], hi[:, 0]]
    dx, dy = d[:, :1], d[:, 1:]
    return a*(1-dx)*(1-dy)+b*dx*(1-dy)+c*(1-dx)*dy+e*dx*dy, valid


def consistency_verdict(result, input_count):
    """A completed forward is not an accepted geometric reconstruction."""
    pairs = [p for p in result['pairs'] if p.get('spatiallySupported')]
    limits = result['thresholds']
    failed = [p['inputs'] for p in pairs if p['median'] > limits['median_relative_world_distance']
              or p['p90'] > limits['p90_relative_world_distance']]
    represented = {i for p in pairs for i in p['inputs']}
    graph = {i: set() for i in range(input_count)}
    for pair in pairs:
        a, b = pair['inputs']
        graph[a].add(b)
        graph[b].add(a)
    unseen, component_sizes = set(graph), []
    while unseen:
        todo, group = [min(unseen)], set()
        while todo:
            node = todo.pop()
            if node not in group:
                group.add(node)
                unseen.discard(node)
                todo.extend(graph[node]-group)
        component_sizes.append(len(group))
    identity_failures = [p['inputs'] for p in pairs if p.get('sameCaptureEvidence', {}).get('verified')
                         and p['inputs'] in failed]
    return dict(status='requires_pose_refinement' if failed else 'insufficient_evidence'
                if len(represented) != input_count or len(component_sizes) != 1
                else 'within_declared_tolerances_not_ground_truth',
                supported_pairs=len(pairs), failed_pairs=failed,
                inconsistent_same_capture_pairs=identity_failures,
                supported_inputs=len(represented), total_inputs=input_count,
                supported_component_sizes=sorted(component_sizes, reverse=True),
                accepted_as_world=False,
                reason='Shared inference gauge does not enforce agreement of per-view geometry; visual validation still required.')


def audit(output):
    import cv2
    import numpy as np
    cv2.setNumThreads(2)
    cv2.setRNGSeed(2300)
    started = time.monotonic()
    manifest = json.loads((output / 'manifest.json').read_text())
    inputs = manifest['inputs']
    thresholds = dict(median_relative_world_distance=.03, p90_relative_world_distance=.10,
                      minimum_ransac_matches=12, minimum_native_bbox_area_fraction=.05,
                      visual_inspection_required=True)
    # Write criteria before measuring; this is a diagnostic, never ground-truth acceptance.
    save(output / 'consistency.criteria.json', thresholds)
    with np.load(output / 'predictions.npz', allow_pickle=False) as archive:
        points, depths = archive['pts3d'], archive['depth_z']
    sift = cv2.SIFT_create(nfeatures=1000)
    features, thumbnails, native_images = [], [], []
    for sample in inputs:
        image = cv2.imread(str(output / sample['file']))
        native_images.append(image)
        features.append(sift.detectAndCompute(cv2.cvtColor(image, cv2.COLOR_BGR2GRAY), None))
        thumbnails.append(cv2.resize(image, (20, 15)).astype(np.float32).reshape(-1))
    thumbnails = np.stack(thumbnails)
    distances = np.mean((thumbnails[:, None]-thumbnails[None])**2, axis=-1)
    candidates = set()
    for i, sample in enumerate(inputs):
        eligible = [j for j in np.argsort(distances[i]) if inputs[j]['sourceClipHash'] != sample['sourceClipHash']
                    and inputs[j]['aliases'][0]['rgbSHA256'] != sample['aliases'][0]['rgbSHA256']]
        for j in eligible[:6]:
            candidates.add(tuple(sorted((i, int(j)))))
    matcher = cv2.BFMatcher(cv2.NORM_L2)
    records, track_edges, accepted_errors, supported_pairs = [], {}, [], 0
    for i, j in sorted(candidates):
        ka, da = features[i]
        kb, db = features[j]
        if da is None or db is None or min(len(da), len(db)) < 2:
            continue
        forward = {m.queryIdx: m.trainIdx for pair in matcher.knnMatch(da, db, k=2)
                   if len(pair) == 2 for m, n in [pair] if m.distance < .75*n.distance}
        reverse = {m.queryIdx: m.trainIdx for pair in matcher.knnMatch(db, da, k=2)
                   if len(pair) == 2 for m, n in [pair] if m.distance < .75*n.distance}
        matches = [(a, b) for a, b in forward.items() if reverse.get(b) == a]
        record = dict(inputs=[i, j], videoIds=[inputs[i]['sourceClipHash'], inputs[j]['sourceClipHash']],
                      nativeImagesDifferent=True, mutualRatioMatches=len(matches))
        if len(matches) < 8:
            records.append(record)
            continue
        a = np.array([ka[m].pt for m, _ in matches])
        b = np.array([kb[n].pt for _, n in matches])
        _, mask = cv2.findFundamentalMat(a, b, cv2.FM_RANSAC, 1.5, .999)
        mask = np.zeros(len(matches), dtype=bool) if mask is None else mask.reshape(-1).astype(bool)
        pa, va = bilinear_native(points[i], a, inputs[i]['native_wh'])
        pb, vb = bilinear_native(points[j], b, inputs[j]['native_wh'])
        za, _ = bilinear_native(depths[i], a, inputs[i]['native_wh'])
        zb, _ = bilinear_native(depths[j], b, inputs[j]['native_wh'])
        mean_depth = (za.reshape(-1)+zb.reshape(-1))*.5
        error = np.linalg.norm(pa-pb, axis=1) / np.maximum(mean_depth, 1e-8)
        valid = va & vb & np.isfinite(error) & (mean_depth > 0)
        keep = mask & valid
        spreads = [float(np.prod(np.ptp(x[keep], axis=0)) / (320*240)) if keep.any() else 0. for x in (a, b)]
        record.update(nativeXYA=a.tolist(), nativeXYB=b.tolist(), featureIDs=matches,
                      ransacInliers=mask.tolist(), sampleValid=valid.tolist(),
                      relativeWorldErrors=[float(e) if v else None for e, v in zip(error, valid)],
                      meanDepth=mean_depth.tolist(), nativeBBoxAreaFraction=spreads,
                      ransacInlierCount=int(keep.sum()))
        if keep.any():
            record.update(median=float(np.median(error[keep])), p90=float(np.percentile(error[keep], 90)))
        supported = int(keep.sum()) >= 12 and min(spreads) >= .05
        record['spatiallySupported'] = supported
        if supported:
            shifts = np.linalg.norm(a[keep]-b[keep], axis=1)
            equal_fraction = float(np.mean(np.all(native_images[i] == native_images[j], axis=-1)))
            visible_fraction = float(np.mean(np.any(native_images[i] != 0, axis=-1)
                                            & np.any(native_images[j] != 0, axis=-1)))
            record['sameCaptureEvidence'] = dict(exactNativeRGBFraction=equal_fraction,
                nonblackFraction=visible_fraction, medianMatchDisplacementPx=float(np.median(shifts)),
                p90MatchDisplacementPx=float(np.percentile(shifts, 90)),
                verified=bool(equal_fraction >= .9 and visible_fraction >= .5
                              and np.median(shifts) <= .5 and np.percentile(shifts, 90) <= 1.5))
            supported_pairs += 1
            accepted_errors.extend(error[keep].tolist())
            for (fa, fb), use in zip(matches, keep):
                if use:
                    na, nb = (i, fa), (j, fb)
                    track_edges.setdefault(na, set()).add(nb)
                    track_edges.setdefault(nb, set()).add(na)
        records.append(record)
    cycles = []
    for a, neighbors in sorted(track_edges.items()):
        for b in sorted(n for n in neighbors if n > a):
            for c in sorted(n for n in neighbors & track_edges.get(b, set()) if n > b):
                if len({inputs[n[0]]['sourceClipHash'] for n in (a, b, c)}) < 3:
                    continue
                xyz, z = [], []
                for view, feature in (a, b, c):
                    xy = np.array([features[view][0][feature].pt])
                    p, _ = bilinear_native(points[view], xy, inputs[view]['native_wh'])
                    d, _ = bilinear_native(depths[view], xy, inputs[view]['native_wh'])
                    xyz.append(p[0]); z.append(float(d.reshape(-1)[0]))
                cycle_error = max(float(np.linalg.norm(xyz[x]-xyz[y])) for x, y in ((0, 1), (1, 2), (0, 2))) / max(float(np.mean(z)), 1e-8)
                cycles.append(dict(featureTrack=[a, b, c], maxPairDistanceOverMeanDepth=cycle_error))
    result = dict(thresholds=thresholds, candidateSelection='Six nearest native thumbnail RGB images per input, different video only; not exhaustive',
                  features='Native320x240 SIFT1000, mutual Lowe ratio0.75, fundamental RANSAC1.5px confidence0.999',
                  mapping='PIL pixel centres: processed=(native+0.5)*processed_wh/native_wh-0.5; bilinear RAW world pointmap/depth',
                  exactAliasesExcluded=True, testedPairs=len(records), spatiallySupportedPairs=supported_pairs,
                  pairs=records, threeVideoCycles=cycles, cycleCount=len(cycles),
                  quality='Diagnostic only, inferred correspondence and depth; visual inspection required; NOT ground truth',
                  elapsed_seconds=time.monotonic()-started)
    if accepted_errors:
        result['supportedMatchSummary'] = dict(count=len(accepted_errors), median=float(np.median(accepted_errors)),
                                                p90=float(np.percentile(accepted_errors, 90)))
    result['geometry_verdict'] = consistency_verdict(result, len(inputs))
    save(output / 'consistency.json', result)
    print(json.dumps({k: result.get(k) for k in ('testedPairs', 'spatiallySupportedPairs', 'cycleCount', 'supportedMatchSummary', 'elapsed_seconds')}), flush=True)
    return result


def worker(output, size):
    import numpy as np
    import world_gpu
    manifest = json.loads((output / 'manifest.json').read_text())
    report = dict(status='running', mode='joint_auto', stage='load_model', size=size,
                  selectedVideos=34, observations=102, samples=manifest['inputs'],
                  resolution=dict(native_wh=[320, 240], longest_side=size),
                  output=str(output), quality='UNVALIDATED: finite/coverage is not geometric quality')
    report['joint_script_sha256'] = sha(__file__)
    started = time.monotonic()
    try:
        save(output / 'run.json', report)
        model, loading = world_gpu.load_gpu_model()
        report.update(loading)
        report['stage'] = 'joint_forward'
        save(output / 'run.json', report)
        print(f'JOINT FORWARD: {len(manifest["inputs"])} inputs, size {size}, budget 300s', flush=True)
        arrays, metrics = joint_infer(model, [output / s['file'] for s in manifest['inputs']], size)
        report.update(metrics)
        # Preserve every raw tensor before any validation or filtering.
        np.savez_compressed(output / 'predictions.npz', **arrays)
        report['finite_arrays'] = {k: bool(np.isfinite(a).all()) for k, a in arrays.items()}
        report['positive_depth_fraction'] = float(np.mean(arrays['depth_z'] > 0))
        report['raw_shapes'] = {k: list(v.shape) for k, v in arrays.items()}
        report['stage'] = 'validate_geometry'
        save(output / 'run.json', report)
        report['geometry'] = audit(output)['geometry_verdict']
        report['cloud'] = export(output, arrays, manifest)
        report['resolution']['processed_wh'] = report['cloud']['processed_wh']
        report['project_unchanged'] = sha(PROJECT) == manifest['projectSHA256']
        report.update(status='completed', stage='complete')
    except BaseException as error:
        report.update(status='failed', error=repr(error), traceback=traceback.format_exc(),
                      oom='out of memory' in str(error).lower())
        traceback.print_exc()
    finally:
        report.update(elapsed_seconds=time.monotonic()-started,
                      peak_rss_kib=resource.getrusage(resource.RUSAGE_SELF).ru_maxrss)
        save(output / 'run.json', report)
        print(json.dumps({k: report.get(k) for k in ('status', 'error', 'output', 'cloud', 'forward_seconds', 'peak_rss_kib')}), flush=True)
    return 0 if report['status'] == 'completed' else 1


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--worker', type=Path)
    parser.add_argument('--audit', type=Path)
    parser.add_argument('--size', type=int, choices=(168, 112), default=168)
    args = parser.parse_args()
    for key in ('OMP_NUM_THREADS', 'MKL_NUM_THREADS', 'OPENBLAS_NUM_THREADS'):
        os.environ[key] = '2'
    os.environ.update(HF_HUB_OFFLINE='1', HF_HUB_DISABLE_TELEMETRY='1')
    if args.audit:
        audit(args.audit)
        return 0
    if args.worker:
        return worker(args.worker, args.size)
    stamp = time.strftime('%Y%m%dT%H%M%SZ', time.gmtime())
    output = WORLD / ('selected-auto-' + stamp)
    output.mkdir(exist_ok=False)
    print('OUTPUT:', output, flush=True)
    manifest = prepare(output)
    print(f'PREPARED: 34/34 videos, 102 observations, {len(manifest["inputs"])} unique inputs; contacts saved', flush=True)
    command = [sys.executable, __file__, '--worker', str(output), '--size', '168']
    result = subprocess.run(command)
    report = json.loads((output / 'run.json').read_text())
    if result.returncode and report.get('oom'):
        failed = output / 'failed-168'
        failed.mkdir()
        for name in ('run.json', 'predictions.npz', 'cloud.npz', 'cameras.json', 'pointcloud.ply'):
            if (output / name).exists():
                shutil.move(output / name, failed / name)
        # The first worker has exited: the fallback necessarily loads a fresh model/process.
        result = subprocess.run(command[:-1] + ['112'])
    return result.returncode


if __name__ == '__main__':
    raise SystemExit(main())

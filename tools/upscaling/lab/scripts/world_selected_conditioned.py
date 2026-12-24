#!/usr/bin/env python3
"""One original-weight joint MapAnything run with conditional selected34 cameras."""
import argparse
from collections import defaultdict
import gc
import hashlib
import json
import os
from pathlib import Path
import shutil
import signal
import subprocess
import sys
import time
import traceback
import uuid

import numpy as np
from PIL import Image

import world_selected_auto as auto
import world_gpu
import world_conditioned as contract

SOURCE = auto.WORLD / 'selected-sfm-nav-seed-20261025T180614Z-d6670f9d'
ORIGINAL = auto.WORLD / 'selected-sfm-global-20261025T121003Z-a20cf1f9'
RESERVED = (auto.WORLD / 'selected-heldout-20261025T121304Z-d329a251/manifest.json',
            auto.WORLD / 'selected-heldout-20261025T143620Z-eb0a529f/manifest.json')
PYTHON = auto.ROOT / 'data/map-anything-gpu-py312/bin/python'
FLAGS = dict(memory_efficient_inference=True, minibatch_size=1, use_amp=True, amp_dtype='fp16',
    apply_mask=False, mask_edges=False, apply_confidence_mask=False, use_multiview_confidence=False,
    ignore_calibration_inputs=False, ignore_pose_inputs=False, ignore_depth_inputs=True,
    ignore_depth_scale_inputs=True, ignore_pose_scale_inputs=True)
SEMANTICS = ('Camera-CONDITIONED original MapAnything, soft learned features NOT hard camera locks. '
    'Nav cameras are estimated conditional PRIORS, NOT ground truth. Inferred depth is uncertain, '
    'not a verified surface or three-camera MVS confidence. No publication without strict freeviews.')


def summary(values):
    a = np.asarray(values, float)
    a = a[np.isfinite(a)]
    return dict(count=int(a.size), median=float(np.median(a)), p90=float(np.percentile(a, 90)),
                max=float(a.max()), rmse=float(np.sqrt(np.mean(a * a)))) if a.size else dict(count=0)


def choose_three(eligible, original_ids):
    eligible = sorted(eligible, key=lambda r: (r['frame'], r['image']))
    originals = [r for r in eligible if (r['videoId'], r['frame']) in original_ids]
    if len(originals) >= 3:
        return [originals[j] for j in (0, (len(originals) - 1) // 2, len(originals) - 1)]
    if len(eligible) < 3:
        raise ValueError('A selected video has fewer than three supported blind-safe training frames')
    chosen = list(originals)
    target = (eligible[0]['frame'] + eligible[-1]['frame']) / 2
    for r in sorted(eligible, key=lambda r: (abs(r['frame'] - target), r['frame'])):
        if r not in chosen:
            chosen.append(r)
        if len(chosen) == 3:
            break
    return sorted(chosen, key=lambda r: r['frame'])


def prepare(out):
    out.mkdir(mode=0o700)
    (out / 'images').mkdir()
    snapshot = json.loads((SOURCE / 'source-snapshot.json').read_text())
    project = json.loads(auto.PROJECT.read_text())
    assert project['revision'] == 1 and project['anchors'] == []
    assert snapshot['selectedVideos'] == project['selectedVideos'] and len(project['selectedVideos']) == 34
    source_report = json.loads((SOURCE / 'report.json').read_text())
    assert len(source_report['components']) == 1, 'No independent scene alignments allowed'
    component = source_report['components'][0]['path']
    cameras = {c['image']: c for c in json.loads((SOURCE / component / 'cameras.json').read_text())['cameras']}
    originals = json.loads((ORIGINAL / 'source-snapshot.json').read_text())['observations']
    original_ids = {(r['videoId'], r['frame']) for r in originals}
    forbidden_ids, forbidden_rgb, exclusions = set(), set(), []
    for p in RESERVED:
        for r in json.loads(p.read_text())['observations']:
            forbidden_ids.add((r['videoId'], r['frame']))
            forbidden_rgb.add(r['rgbSHA256'])
            exclusions.append(dict(videoId=r['videoId'], frame=r['frame'], rgbSHA256=r['rgbSHA256'], manifest=str(p)))
    by_video = defaultdict(list)
    for r in snapshot['uniqueImages']:
        if r['file'] not in cameras or r['rgbSHA256'] in forbidden_rgb:
            continue
        for a in r['aliases']:
            if (a['videoId'], a['frame']) not in forbidden_ids:
                by_video[a['videoId']].append(dict(**a, image=r['file']))
    inputs, observations, priors_k, priors_pose, lookup = [], [], [], [], {}
    hashes = {str(p): auto.sha(p) for p in (auto.PROJECT, auto.GRAPH, *RESERVED,
        SOURCE / 'report.json', SOURCE / component / 'cameras.json', SOURCE / 'source-snapshot.json',
        ORIGINAL / 'source-snapshot.json')}
    for path, digest in snapshot['inputSHA256'].items():
        assert auto.sha(Path(path)) == digest, path
        hashes[path] = digest
    for video in project['selectedVideos']:
        chosen = choose_three(by_video[video], original_ids)
        for row in chosen:
            assert (video, row['frame']) not in forbidden_ids and row['rgbSHA256'] not in forbidden_rgb
            source = SOURCE / 'images' / row['image']
            assert auto.sha(source) == row['pngSHA256']
            with Image.open(source) as im:
                native = np.asarray(im.convert('RGB'))
            assert native.shape == (240, 320, 3)
            assert hashlib.sha256(native.tobytes()).hexdigest() == row['rgbSHA256']
            key = native.shape, native.tobytes()
            alias = dict(videoId=video, frame=row['frame'], pngSHA256=row['pngSHA256'],
                rgbSHA256=row['rgbSHA256'], sourceSHA256=row['sourceSHA256'],
                sourceClipTime=row.get('sourceClipTime'), sfm_image=row['image'],
                original272=(video, row['frame']) in original_ids)
            if key not in lookup:
                i = len(inputs)
                lookup[key] = i
                name = f'images/{i:03d}-{video}-{row["frame"]:05d}.png'
                shutil.copy2(source, out / name)
                camera = cameras[row['image']]
                K = np.asarray(camera['K'], float)
                pose = contract.cam2world(camera)
                np.testing.assert_allclose(pose[:3, :3].T @ pose[:3, :3], np.eye(3), atol=1e-6)
                assert np.linalg.det(pose[:3, :3]) > .99999
                priors_k.append(K)
                priors_pose.append(pose)
                inputs.append(dict(sourceFrame=1000 + i, sourceClipHash=video, sourceVideoFrame=row['frame'],
                    file=name, native_wh=[320, 240], sfm_image=row['image'], aliases=[]))
            i = lookup[key]
            inputs[i]['aliases'].append(alias)
            observations.append(dict(**alias, inputIndex=i))
            hashes[str(source)] = row['pngSHA256']
    assert len(observations) == 102
    assert all(sum(a['videoId'] == v for a in observations) == 3 for v in project['selectedVideos'])
    poses, k = np.array(priors_pose), np.array(priors_k)
    np.savez_compressed(out / 'native-input-priors.npz', camera_poses=poses, native_intrinsics=k,
                        is_metric_scale=np.zeros(len(inputs), bool))
    auto.save(out / 'manifest.json', dict(selectedVideos=project['selectedVideos'], observations=observations,
        observationCount=102, inputs=inputs, coverage=dict(representedVideos=34,
        perVideo={v: [a['frame'] for a in observations if a['videoId'] == v] for v in project['selectedVideos']}),
        sourceModel=str(SOURCE), sourceComponent=component, cameraSemantics=SEMANTICS,
        scopeFingerprint=project['scopeFingerprint'], projectRevision=1, projectSHA256=auto.sha(auto.PROJECT),
        excluded=exclusions, deduplication='Exact native RGB bytes+shape only; all102selectedaliases retained',
        selection='First/middle/last supported original272 training frames where possible; supported temporal503 fallback only',
        original272_selected_aliases=sum(a['original272'] for a in observations),
        sourcePointCount=source_report['components'][0]['accepted_points'], sdk_conditioning='intrinsics+RDFcam2world+is_metric_scale=False for EVERYview including0'))
    auto.save(out / 'source-artifact-sha256.json', hashes)
    auto.save(out / 'contract.json', dict(sdkSourceRevision=world_gpu.baseline.SOURCE_REVISION,
        files={str(p): auto.sha(p) for p in (world_gpu.baseline.SOURCE / 'mapanything/utils/inference.py',
            world_gpu.baseline.SOURCE / 'mapanything/utils/image.py', world_gpu.baseline.SOURCE / 'mapanything/models/mapanything/model.py')},
        intrinsics='B3x3; official preprocess_inputs applies native→processed half-pixel resize, same image loader',
        poses='B4x4 RDFcamera→world in ONEunchangedNavgauge; referenceview0 provided',
        input_normalization='SDK transforms all poses toview0 and normalizes translations by mean NONZERO reference-camera baseline; nonmetricflagFalse disablesmetricinputscale',
        output='Predicted geometry/poses/K; NOT hard passthrough and NO automatic restoration toinputworldgauge',
        semantics=SEMANTICS, flags=FLAGS, codeSHA256=auto.sha(__file__)))
    print('CONDITIONED_INPUTS_READY', out, len(inputs), 'unique /102aliases/34videos', flush=True)


def prepare_views(paths, native_k, poses, size):
    import torch
    sys.path.insert(0, str(world_gpu.baseline.SOURCE))
    from mapanything.utils.image import preprocess_inputs
    from mapanything.utils.inference import validate_input_views_for_inference
    images = []
    for path, K, pose in zip(paths, native_k, poses):
        with Image.open(path) as image:
            rgb = image.convert('RGB').copy()
        images.append(dict(img=rgb, intrinsics=np.asarray(K, np.float32), camera_poses=np.asarray(pose, np.float32),
                           is_metric_scale=torch.tensor([False], dtype=torch.bool)))
    views = preprocess_inputs(images, resize_mode='longest_side', size=size, norm_type='dinov2', patch_size=14)
    for view in views:
        for key, value in view.items():
            if torch.is_tensor(value) and value.is_floating_point():
                view[key] = value.float()
        assert view['intrinsics'].shape == (1, 3, 3) and view['camera_poses'].shape == (1, 4, 4)
        assert not view['is_metric_scale'].item()
    validate_input_views_for_inference(views)
    return views


def infer(model, paths, K, poses, size, seconds, folder):
    import torch
    from torch.nn.attention import SDPBackend, sdpa_kernel
    folder.mkdir()
    views = prepare_views(paths, K, poses, size)
    processed_k = np.concatenate([v['intrinsics'].numpy() for v in views])
    input_poses = np.concatenate([v['camera_poses'].numpy() for v in views])
    np.savez_compressed(folder / 'input-geometry.npz', intrinsics=processed_k, native_intrinsics=K,
        camera_poses=input_poses, is_metric_scale=np.zeros(len(views), bool))
    mean = torch.tensor([.485, .456, .406]).reshape(1, 3, 1, 1)
    std = torch.tensor([.229, .224, .225]).reshape(1, 3, 1, 1)
    rgb = np.stack([((v['img'] * std + mean).clamp(0, 1) * 255).round().to(torch.uint8)
                    .squeeze(0).permute(1, 2, 0).numpy() for v in views])
    preprocessing = [hashlib.sha256(v['img'].numpy().tobytes()).hexdigest() for v in views]
    capture, restore = contract.capture_hints(model)
    def deadline(signum, frame):
        raise TimeoutError(f'Conditioned joint forward exceeded {seconds}s budget')
    old = signal.signal(signal.SIGALRM, deadline)
    torch.cuda.synchronize()
    torch.cuda.reset_peak_memory_stats()
    started = time.monotonic()
    signal.alarm(max(1, int(seconds)))
    try:
        with torch.inference_mode(), sdpa_kernel(SDPBackend.EFFICIENT_ATTENTION):
            predictions = model.infer(views, **FLAGS)
        torch.cuda.synchronize()
    finally:
        signal.alarm(0)
        signal.signal(signal.SIGALRM, old)
        restore()
    forward_seconds = time.monotonic() - started
    arrays, nontensor = {}, []
    for i, prediction in enumerate(predictions):
        other = {}
        for key, value in prediction.items():
            if torch.is_tensor(value):
                arrays[f'view_{i:03d}__{key}'] = value.detach().cpu().numpy()
            else:
                other[key] = value if isinstance(value, (str, float, int, bool, list, dict, type(None))) else repr(value)
        nontensor.append(other)
    for key, value in predictions[0].items():
        if torch.is_tensor(value):
            arrays[key] = np.concatenate([arrays[f'view_{i:03d}__{key}'] for i in range(len(predictions))], axis=0)
    arrays['rgb'] = rgb
    # Immutable raw returned tensors are serialized BEFORE any gauge fit/export.
    np.savez_compressed(folder / 'predictions.npz', **arrays)
    auto.save(folder / 'raw-nontensor.json', nontensor)
    auto.save(folder / 'raw-archive.json', dict(sha256=auto.sha(folder / 'predictions.npz'),
        shapes={k: list(v.shape) for k, v in arrays.items()}, dtypes={k: str(v.dtype) for k, v in arrays.items()},
        semantics='ALL returned tensor values unchanged, per-view and concatenated. rgb only is derived from exact inputnormalizedtensors.'))
    expected, factor = contract.reference_gauge(np.asarray(poses))
    np.testing.assert_allclose(capture['cam_trans_encoder_input'], expected[:, :3, 3], atol=2e-4, rtol=2e-4)
    assert all(capture['rays_mask']) and all(capture['poses_mask'])
    assert not any(x for batch in capture['metric_flags'] for x in batch)
    metrics = dict(forward_seconds=forward_seconds, view_count=len(paths), processed_wh=[rgb.shape[2], rgb.shape[1]],
        preprocessing_sha256=preprocessing, cuda_peak_allocated_bytes=torch.cuda.max_memory_allocated(),
        cuda_peak_reserved_bytes=torch.cuda.max_memory_reserved(), captured_hints=capture,
        official_input_normalization=dict(world_to_reference=np.linalg.inv(poses[0]).tolist(),
            mean_nonzero_baseline=factor, normalized_poses=expected.tolist(), restoration='NONE by SDK; output remains predicted'),
        flags=FLAGS, finite_arrays={k: bool(np.isfinite(v).all()) for k, v in arrays.items()},
        positive_depth_fraction=float(np.mean(arrays['depth_z'] > 0)))
    auto.save(folder / 'forward.json', metrics)
    del predictions, views
    gc.collect()
    torch.cuda.empty_cache()
    return arrays, metrics, processed_k


def global_positive_sim3(predicted, target):
    """ONE proper positive Sim3 from all camera CENTERS, never from depth."""
    x, y = np.asarray(predicted, float), np.asarray(target, float)
    mx, my = x.mean(0), y.mean(0)
    xc, yc = x - mx, y - my
    variance = np.sum(xc * xc) / len(x)
    if variance <= 1e-12:
        raise ValueError('Predicted camera centers have no scale support')
    U, singular, Vt = np.linalg.svd(yc.T @ xc / len(x))
    correction = np.diag([1., 1., np.linalg.det(U @ Vt)])
    R = U @ correction @ Vt
    scale = float(np.sum(singular * np.diag(correction)) / variance)
    if not np.isfinite(scale) or scale <= 0:
        raise ValueError('No positive camera-baseline Sim3')
    translation = my - scale * R @ mx
    return scale, R, translation


def camera_fixed_geometry(depth_z, K, poses, scale):
    z = np.asarray(depth_z, float)
    if z.ndim == 4:
        z = z[..., 0]
    n, h, w = z.shape
    yy, xx = np.indices((h, w))
    pixels = np.stack([xx, yy, np.ones_like(xx)], axis=-1)
    local = np.einsum('hwj,nkj->nhwk', pixels, np.linalg.inv(K)) * (z * scale)[..., None]
    world = np.einsum('nhwj,nkj->nhwk', local, poses[:, :3, :3]) + poses[:, None, None, :3, 3]
    valid = np.isfinite(z) & (z > 0)
    world[~valid] = np.nan
    return world.astype(np.float32), local.astype(np.float32), (z * scale)[..., None].astype(np.float32)


def normalize_export_image_paths(root, folder):
    """Standalone cloud folders resolve their source PNGs without copying pixels."""
    manifest = json.loads((root / 'manifest.json').read_text())
    originals = {s['sourceFrame']: s for s in manifest['inputs']}
    for name in ('raw', 'camera-fixed'):
        target = folder / name
        local = json.loads((target / 'manifest.json').read_text())
        for sample in local['inputs']:
            sample['file'] = os.path.relpath(root / originals[sample['sourceFrame']]['file'], target)
        auto.save(target / 'manifest.json', local)
        cameras = json.loads((target / 'cameras.json').read_text())
        for camera in cameras['cameras']:
            sample = camera['sample']
            sample['file'] = os.path.relpath(root / originals[sample['sourceFrame']]['file'], target)
        auto.save(target / 'cameras.json', cameras)


def diagnostics_and_exports(root, folder, arrays, manifest, priors, K):
    frozen = auto.sha(folder / 'predictions.npz')
    raw = folder / 'raw'
    raw.mkdir()
    raw_manifest = dict(manifest, cameraSemantics=SEMANTICS + ' RAWpredictedposes/rays/worldpoints.',
        geometryConstruction='RAW conditioned neural WORLD pts3d, finite nonblack RGB only. No pinhole regeneration or per-view alignment.')
    raw_cloud = auto.export(raw, arrays, raw_manifest)
    auto.save(raw / 'manifest.json', raw_manifest)
    predicted = arrays['camera_poses'].astype(float)
    s, R, t = global_positive_sim3(predicted[:, :3, 3], priors[:, :3, 3])
    centers = s * predicted[:, :3, 3] @ R.T + t
    rotations = np.einsum('ij,njk->nik', R, predicted[:, :3, :3])
    residual = np.einsum('nji,njk->nik', priors[:, :3, :3], rotations)
    angle = np.degrees(np.arccos(np.clip((np.trace(residual, axis1=1, axis2=2) - 1) / 2, -1, 1)))
    baseline = np.linalg.norm(priors[:, :3, 3] - priors[0, :3, 3], axis=1)
    baseline_scale = float(np.median(baseline[baseline > 1e-7]))
    center_error = np.linalg.norm(centers - priors[:, :3, 3], axis=1)
    out_k = arrays['intrinsics'].astype(float)
    focal_error = np.abs(out_k[:, [0, 1], [0, 1]] / K[:, [0, 1], [0, 1]] - 1)
    h, w = arrays['pts3d_cam'].shape[1:3]
    yy, xx = np.indices((h, w))
    xy = np.stack([xx, yy], axis=-1)
    local = arrays['pts3d_cam'].astype(float)
    q = np.einsum('nhwj,nkj->nhwk', local, K)
    valid = np.isfinite(q).all(-1) & (q[..., 2] > 0)
    prior_pixel_error = np.linalg.norm(q[..., :2] / q[..., 2:3] - xy, axis=-1)
    raw_consistent_world = np.einsum('nhwj,nkj->nhwk', local, predicted[:, :3, :3]) + predicted[:, None, None, :3, 3]
    world_internal_error = np.linalg.norm(raw_consistent_world - arrays['pts3d'], axis=-1)
    report = dict(semantics=SEMANTICS, hard_input_geometry_enforced=False,
        output_world_to_prior=dict(scale=s, rotation=R.tolist(), translation=t.tolist(),
            method='ONE positive proper Umeyama Sim3 from all output/inputcamera CENTERS ONLY, not depth; diagnostic, no per-view/per-video alignments.'),
        center_error_prior_world=summary(center_error), center_error_over_median_baseline=summary(center_error / baseline_scale),
        rotation_error_degrees=summary(angle), per_view_rotation_error_degrees=angle.tolist(),
        per_view_center_error=center_error.tolist(), intrinsics_relative_focal_error=summary(focal_error),
        principal_point_error_processed_pixels=summary(np.linalg.norm(out_k[:, :2, 2] - K[:, :2, 2], axis=1)),
        raw_camera_local_rays_vs_prior_K_pixels=summary(prior_pixel_error[valid]),
        raw_local_to_raw_world_internal_error=summary(world_internal_error),
        raw_depthZ_vs_localZ_error=summary(np.abs(arrays['depth_z'][..., 0] - local[..., 2])),
        raw_prediction_sha256=frozen, raw_cloud=raw_cloud)
    derived = folder / 'camera-fixed'
    derived.mkdir()
    world, local_fixed, z_fixed = camera_fixed_geometry(arrays['depth_z'], K, priors, s)
    derived_arrays = dict(pts3d=world, pts3d_cam=local_fixed, depth_z=z_fixed, rgb=arrays['rgb'],
                          camera_poses=priors.astype(np.float64), intrinsics=K.astype(np.float64))
    np.savez_compressed(derived / 'geometry.npz', **derived_arrays)
    derived_manifest = dict(manifest, cameraSemantics=SEMANTICS + ' DERIVEDcamera-fixed geometry, NOTrawnetworkworldpoints.',
        geometryConstruction='DERIVED: declared inputprior pinhole rays * RAWpredictedcamera-localZdepth * ONEglobalcameraSim3scale, through unchangedconditionalpriorC2W. No per-view affine/scale/depth fitting; no verified-surface claim.')
    report['camera_fixed_cloud'] = auto.export(derived, derived_arrays, derived_manifest)
    auto.save(derived / 'manifest.json', derived_manifest)
    cameras = json.loads((derived / 'cameras.json').read_text())
    for camera in cameras['cameras']:
        camera['projectionModel'] = 'EXACT declared prior SIMPLE_PINHOLE ray generation; depth INFERRED, not rawnetworkrays or verified surface'
    cameras['semantics'] = derived_manifest['cameraSemantics']
    cameras['common_depth_scale'] = s
    auto.save(derived / 'cameras.json', cameras)
    normalize_export_image_paths(root, folder)
    q_fixed = np.einsum('nhwj,nkj->nhwk', local_fixed.astype(float), K)
    good = np.isfinite(q_fixed).all(-1) & (q_fixed[..., 2] > 0)
    report['camera_fixed_ray_projection_error_pixels'] = summary(np.linalg.norm(q_fixed[..., :2] / q_fixed[..., 2:3] - xy, axis=-1)[good])
    report['camera_fixed_invalid_depth_pixels'] = int(np.size(good) - good.sum())
    report['raw_archive_unchanged'] = auto.sha(folder / 'predictions.npz') == frozen
    assert report['raw_archive_unchanged']
    auto.save(folder / 'geometry-audit.json', report)
    return report


def worker(root, size, smoke, budget):
    import torch
    attempt = root / f'attempt-{size}'
    attempt.mkdir()
    manifest = json.loads((root / 'manifest.json').read_text())
    priors = np.load(root / 'native-input-priors.npz')
    K, poses = priors['native_intrinsics'], priors['camera_poses']
    paths = [root / r['file'] for r in manifest['inputs']]
    report = dict(status='running', size=size, semantics=SEMANTICS, stage='load_original_cached_model',
        output=str(root), attempt=str(attempt), total_views=len(paths), observations=102, videos=34,
        known_camera_inputs=True, metric_input=False, inference_flags=FLAGS, codeSHA256=auto.sha(__file__))
    auto.save(attempt / 'run.json', report)
    start = time.monotonic()
    try:
        # The shared 12GiB guard covers larger/download-capable jobs. This job
        # is cached/offline, produces <768MiB and must retain a 1GiB reserve.
        bounded_guard = (768 + 1024) * 1024**2
        free = shutil.disk_usage(root).free
        report['disk_budget'] = dict(free_before_bytes=free, output_budget_bytes=768 * 1024**2,
            reserve_bytes=1024**3, process_local_min_free_bytes=bounded_guard,
            legacy_shared_min_free_bytes=world_gpu.MIN_FREE, downloads=False, old_file_cleanup=False)
        if free < bounded_guard:
            raise RuntimeError('Insufficient disk for bounded output plus1GiB reserve; no cleanup permitted')
        world_gpu.MIN_FREE = bounded_guard
        model, loading = world_gpu.load_gpu_model()
        report.update(loading)
        if smoke:
            far = int(np.argmax(np.linalg.norm(poses[:, :3, 3] - poses[0, :3, 3], axis=1)))
            indices = [0, far]
            _, smoke_metrics, _ = infer(model, [paths[i] for i in indices], K[indices], poses[indices], size,
                min(35., budget - (time.monotonic() - start)), attempt / 'smoke')
            report['smoke'] = dict(input_indices=indices, **smoke_metrics)
        report['stage'] = 'ONE_all_training_joint_conditioned_forward'
        auto.save(attempt / 'run.json', report)
        remaining = min(300., budget - (time.monotonic() - start) - 2.)
        if remaining <= 0:
            raise TimeoutError('No remaining GPU budget for full joint forward')
        arrays, metrics, processed_k = infer(model, paths, K, poses, size, remaining, attempt / 'joint')
        report['joint'] = metrics
        report['gpu_phase_seconds'] = time.monotonic() - start
        del model
        gc.collect()
        torch.cuda.empty_cache()
        report['stage'] = 'CPU_raw_and_declared_prior_geometry_audit'
        auto.save(attempt / 'run.json', report)
        report['geometry'] = diagnostics_and_exports(root, attempt / 'joint', arrays, manifest, poses, processed_k)
        report['source_artifact_unchanged'] = all(auto.sha(Path(p)) == h for p, h in json.loads((root / 'source-artifact-sha256.json').read_text()).items())
        assert report['source_artifact_unchanged']
        report.update(status='completed-NOT-PROMOTED', stage='complete')
    except BaseException as error:
        report.update(status='failed', error=repr(error), traceback=traceback.format_exc(),
                      oom=isinstance(error, torch.OutOfMemoryError) or 'out of memory' in str(error).lower())
        traceback.print_exc()
    report['elapsed_seconds'] = time.monotonic() - start
    auto.save(attempt / 'run.json', report)
    print('CONDITIONED_ATTEMPT_RESULT', attempt, report['status'], report.get('error'), flush=True)
    return 0 if report['status'] == 'completed-NOT-PROMOTED' else 1


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--worker', type=Path)
    parser.add_argument('--size', choices=(168, 112), type=int, default=168)
    parser.add_argument('--smoke', action='store_true')
    parser.add_argument('--budget', type=float, default=350.)
    args = parser.parse_args()
    world_gpu.offline_environment()
    if hasattr(os, 'sched_getaffinity'):
        os.sched_setaffinity(0, sorted(os.sched_getaffinity(0))[:2])
    if args.worker:
        return worker(args.worker.resolve(), args.size, args.smoke, args.budget)
    out = auto.WORLD / ('selected-conditioned-' + time.strftime('%Y%m%dT%H%M%SZ', time.gmtime()) + '-' + uuid.uuid4().hex[:8])
    print('OUTPUT', out, flush=True)
    prepare(out)
    started = time.monotonic()
    env = dict(os.environ, OMP_NUM_THREADS='2', OPENBLAS_NUM_THREADS='2', MKL_NUM_THREADS='2')
    for size, smoke in ((168, True), (112, False)):
        remaining = 350. - (time.monotonic() - started)
        if remaining <= 0:
            break
        command = [str(PYTHON), str(Path(__file__).resolve()), '--worker', str(out), '--size', str(size), '--budget', str(remaining)]
        if smoke:
            command.append('--smoke')
        result = subprocess.run(command, env=env, timeout=remaining + 120)
        report = json.loads((out / f'attempt-{size}' / 'run.json').read_text())
        if not result.returncode:
            report['primary_artifact'] = f'attempt-{size}/joint'
            auto.save(out / 'run.json', report)
            print('CAMERA_CONDITIONED_READY_NOT_PROMOTED', out, report['primary_artifact'], flush=True)
            return 0
        if not report.get('oom'):
            auto.save(out / 'run.json', report)
            return result.returncode
        print('OOM_ONLY_CLEAN_PROCESS_FALLBACK', size, 'to112allviews', flush=True)
    return 1


if __name__ == '__main__':
    raise SystemExit(main())

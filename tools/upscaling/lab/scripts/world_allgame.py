#!/usr/bin/env python3
"""Resumable bounded all-game CUDA inference. Execution requires explicit --execute."""
import os
for _key in ('OMP_NUM_THREADS', 'OPENBLAS_NUM_THREADS', 'MKL_NUM_THREADS'):
    os.environ[_key] = '2'

import argparse
from collections import Counter, defaultdict
import fcntl
import gc
import hashlib
import io
import importlib.metadata
import json
from pathlib import Path
import resource
import shutil
import struct
import subprocess
import time
import uuid

import numpy as np

from world_merge_runs import anchor_points, robust_alignment, shared_camera_diagnostics

GIB = 1024**3
SCHEMA = 1
ROOT = Path(__file__).resolve().parents[1]


def sha(path):
    digest = hashlib.sha256()
    with open(path, 'rb') as stream:
        for block in iter(lambda: stream.read(4*1024**2), b''):
            digest.update(block)
    return digest.hexdigest()


def encoded(value):
    return (json.dumps(value, sort_keys=True, allow_nan=False, separators=(',', ':'))+'\n').encode()


def fingerprint(value):
    return hashlib.sha256(encoded(value)).hexdigest()


def read_json(path):
    return json.loads(Path(path).read_text())


def read_jsonl(path):
    with open(path) as stream:
        return [json.loads(line) for line in stream if line.strip()]


class DiskGuard(RuntimeError):
    pass


class Store:
    def __init__(self, root, budget=5*GIB):
        self.root = Path(root)
        self.budget = budget
        self.bytes = sum(p.stat().st_size for p in self.root.rglob('*') if p.is_file())

    def guard(self, size=0):
        if self.bytes+size > self.budget or shutil.disk_usage(self.root).free-size < 12*GIB:
            raise DiskGuard('5GiB output budget or 12GiB free-space floor reached')

    def write(self, path, data):
        self.guard(len(data))
        path = Path(path)
        path.parent.mkdir(parents=True, exist_ok=True)
        temporary = path.with_name(path.name+'.tmp-'+uuid.uuid4().hex)
        old = path.stat().st_size if path.exists() else 0
        try:
            with open(temporary, 'xb') as stream:
                stream.write(data)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temporary, path)
            fd = os.open(path.parent, os.O_DIRECTORY)
            try:
                os.fsync(fd)
            finally:
                os.close(fd)
        finally:
            temporary.unlink(missing_ok=True)
        self.bytes += len(data)-old

    def json(self, path, value):
        self.write(path, encoded(value))

    def event(self, value):
        raw = encoded(value)
        self.guard(len(raw))
        with open(self.root/'updates.jsonl', 'ab') as stream:
            stream.write(raw)
            stream.flush()
            os.fsync(stream.fileno())
        self.bytes += len(raw)

    def npz(self, path, arrays):
        buffer = io.BytesIO()
        np.savez_compressed(buffer, **arrays)
        self.write(path, buffer.getvalue())
        return {'path': str(path), 'sha256': sha(path), 'bytes': path.stat().st_size}


def unique_samples(samples):
    result, seen = [], set()
    for sample in samples:
        if sample['content_key'] not in seen:
            seen.add(sample['content_key'])
            result.append(sample)
    return result


def image_identity(path):
    import cv2
    cv2.setNumThreads(2)
    image = cv2.imread(str(path))
    if image is None:
        raise ValueError('Unreadable cached image: '+str(path))
    rgb = cv2.cvtColor(image, cv2.COLOR_BGR2RGB)
    h, w = rgb.shape[:2]
    raw = rgb.tobytes()
    return dict(content_key=hashlib.sha256(b'native-rgb24-v1\0'+struct.pack('>II', w, h)+raw).hexdigest(),
                rgb_sha256=hashlib.sha256(raw).hexdigest(), native_wh=[w, h])


def alias_texture(path):
    """Conservative evidence gate, not a classifier of scene or state."""
    import cv2
    image = cv2.imread(str(path), cv2.IMREAD_GRAYSCALE)
    if image is None:
        raise ValueError('Unreadable alias image: '+str(path))
    probabilities = np.bincount(image.ravel(), minlength=256)/image.size
    positive = probabilities[probabilities > 0]
    entropy = float(-np.sum(positive*np.log2(positive)))
    deviation = float(image.std())
    return dict(accepted=deviation >= 8. and entropy >= 2., grayscale_std=deviation,
                grayscale_entropy_bits=entropy, min_std=8., min_entropy_bits=2.)


def windows(samples, width=4):
    """Consecutive windows share exactly two anchors; never duplicate a view."""
    if width not in (3, 4):
        raise ValueError('Window width must be 3 or 4')
    samples = unique_samples(samples)
    if not samples:
        return []
    result = [samples[:width]]
    position = width
    while position < len(samples):
        result.append(result[-1][-2:]+samples[position:position+width-2])
        position += width-2
    return result


def state_group(job):
    # Current catalog explicitly leaves state variants unresolved. Exact aliases
    # allow joint inference but do not authorize static geometry across clips.
    state = job.get('verified_static_state')
    if state and job['role'] in ('navigation_motion', 'navigation_hold'):
        return 'verified-static:'+fingerprint(state)
    return 'separate:'+job['source_id']


def load_plan(frames_root, window_size=4, size=336, job_ids=None, overlap_graph=None):
    """Read the frame worker's actual ready queue; no model imports or GPU calls."""
    if not 3 <= window_size <= 4:
        raise ValueError('Only tested windows of 3 or 4 views are enabled (maximum 4)')
    if size <= 0 or size % 14:
        raise ValueError('size must be positive and divisible by 14')
    root = Path(frames_root).resolve()
    queue_path = root/'ready-queue.jsonl'
    cache_path = root/'image-cache.jsonl'
    snapshot_path = root/'input-snapshot.json'
    snapshot = read_json(snapshot_path)
    if sha(snapshot['catalog_path']) != snapshot['catalog_sha256']:
        raise ValueError('Catalog hash drift')
    catalog = {v['id']: v for v in snapshot['catalog']['videos']}
    queue = read_jsonl(queue_path)
    if len({q['source_id'] for q in queue}) != len(queue) or set(catalog) != {q['source_id'] for q in queue}:
        raise ValueError('Queue must contain every catalog video exactly once')
    if job_ids:
        resources = {resource: v['id'] for v in catalog.values() for resource in v.get('resourceHashes', [])}
        job_ids = [resources.get(value, value) for value in job_ids]
        if not set(job_ids) <= set(catalog):
            raise ValueError('Unknown requested source IDs or resource hashes')
    jobs, all_windows, inputs = [], [], {str(queue_path): sha(queue_path), str(snapshot_path): sha(snapshot_path),
                                      str(Path(snapshot['catalog_path']).resolve()): snapshot['catalog_sha256']}
    cache = read_jsonl(cache_path)
    cache_by_id = {entry['content_key']: entry for entry in cache}
    inputs[str(cache_path)] = sha(cache_path)
    queue_by_id = {q['source_id']: q for q in queue}
    reports, checked_aliases = {}, {}

    def source_frames(source_id):
        if source_id not in reports:
            path = Path(queue_by_id[source_id]['report'])
            report = read_json(path)
            video = catalog[source_id]
            if report['id'] != source_id or report['expectedSHA256'] != video['expectedSHA256']:
                raise ValueError('Alias source report identity mismatch')
            inputs[str(path)] = sha(path)
            inputs[video['sourcePath']] = video['expectedSHA256']
            reports[source_id] = (report, {f['frame']: f for f in report['frames']})
        return reports[source_id]

    def source_aliases(entry):
        key = entry['content_key']
        if key not in checked_aliases:
            verified = []
            for alias in entry['aliases']:
                source_id = alias['source_id']
                _, frames = source_frames(source_id)
                frame = frames[alias['frame']]
                if (frame['content_key'] != key or frame['rgb_sha256'] != entry['rgb_sha256'] or
                        frame['pts_time'] != alias['pts_time']):
                    raise ValueError('Alias decoded frame identity mismatch')
                video = catalog[source_id]
                verified.append(dict(**alias, sourceVideoFrame=alias['frame'],
                    sourcePath=video['sourcePath'], expectedSHA256=video['expectedSHA256'],
                    rgb_sha256=frame['rgb_sha256']))
            checked_aliases[key] = verified
        return checked_aliases[key]

    def materialize(entry, job):
        alias = next(a for a in source_aliases(entry) if a['source_id'] == job['source_id'])
        report, _ = source_frames(job['source_id'])
        return dict(**{k: v for k, v in entry.items() if k != 'aliases'},
            frame=alias['frame'], pts_time=alias['pts_time'], source_id=job['source_id'],
            sourcePath=alias['sourcePath'], expectedSHA256=alias['expectedSHA256'],
            sourceClipHashes=job['resourceHashes'], source_codec=report.get('header', {}).get('codec'),
            source_flags=report.get('header', {}).get('flags'), selection_reason='exact_cached_source_alias')
    for row in queue:
        if job_ids and row['source_id'] not in job_ids:
            continue
        row = dict(row)
        video = catalog[row['source_id']]
        report_path = Path(row['report'])
        report, _ = source_frames(row['source_id'])
        inputs[str(report_path)] = sha(report_path)
        row.update(sourcePath=video['sourcePath'], expectedSHA256=video['expectedSHA256'],
                   navigationReferences=video['navigationReferences'], geometryPolicy=video['geometryPolicy'],
                   statePolicy=video['statePolicy'])
        if row['source_id'] != report['id'] or row['samples'] != report.get('selected', []):
            raise ValueError('Queue/report sample mismatch')
        row['samples'] = unique_samples(row['samples'])
        row['group'] = state_group(row)
        row['input_status'] = 'ready' if row['decode_status'].startswith('decoded') and row['samples'] else 'blocked_decode'
        inputs[row['sourcePath']] = row['expectedSHA256']
        for sample in row['samples']:
            inputs[sample['path']] = sample['png_sha256']
        jobs.append(row)
        if row['input_status'] != 'ready':
            continue
        # Native dimension changes cannot share one preprocessing geometry.
        by_shape = defaultdict(list)
        for sample in row['samples']:
            by_shape[tuple(sample['native_wh'])].append(sample)
        for subset in by_shape.values():
            for selected in windows(subset, window_size):
                all_windows.append(dict(kind='within_clip', clip_ids=[row['source_id']],
                                        group=row['group'], samples=selected))
    # Exact image aliases are actual evidence of overlap, not engine adjacency.
    aliases = defaultdict(list)
    by_id = {j['source_id']: j for j in jobs}
    for entry in cache:
        for alias in entry['aliases']:
            if alias['source_id'] in by_id and by_id[alias['source_id']]['input_status'] == 'ready':
                aliases[entry['content_key']].append(alias['source_id'])
    pairs = defaultdict(list)
    rejected_aliases = {}
    non_navigation_aliases = {}
    for image, clips in aliases.items():
        clips = sorted(set(clips))
        if len(clips) < 2:
            continue
        texture = alias_texture(cache_by_id[image]['path'])
        if not texture['accepted']:
            rejected_aliases[image] = dict(reason='Insufficient texture for automatic cross-clip overlap', **texture)
            continue
        excluded = [clip for clip in clips if by_id[clip]['role'] not in ('navigation_motion', 'navigation_hold')]
        if excluded:
            non_navigation_aliases[image] = excluded
        # Shared TV noise, logos, story walls or cinematics are not evidence
        # of one physical navigation scene even when richly textured.
        clips = [clip for clip in clips if clip not in excluded]
        # A linear star bounds duplicate/singleton held-frame pair explosion.
        for clip in clips[1:]:
            pairs[(clips[0], clip)].append(image)
    for (first, second), shared in sorted(pairs.items()):
        a, b = by_id[first], by_id[second]
        by_shape = defaultdict(list)
        for image in shared:
            by_shape[tuple(cache_by_id[image]['native_wh'])].append(image)
        for shape, images in sorted(by_shape.items()):
            selected = [materialize(cache_by_id[image], a) for image in images[:2]]
            # One combined forward; exact evidence frames need not have been
            # chosen as keyframes by either endpoint's sampler.
            for job in (a, b):
                extra = next((s for s in job['samples'] if tuple(s['native_wh']) == shape and
                               s['content_key'] not in {x['content_key'] for x in selected}), None)
                if extra and len(selected) < window_size:
                    selected.append(extra)
            if len(selected) < 2:
                continue
            for sample in selected:
                inputs[sample['path']] = sample['png_sha256']
            group = a['group'] if a['group'] == b['group'] else 'joint-unresolved:'+fingerprint([first, second])
            all_windows.append(dict(kind='joint_cross_clip', clip_ids=[first, second], group=group,
                samples=selected, overlap_evidence={'kind': 'exact_rgb_alias', 'image_ids': images,
                'native_wh': list(shape), 'texture_gate': {'min_grayscale_std': 8., 'min_entropy_bits': 2.}},
                state_join_accepted=a['group'] == b['group']))
    if overlap_graph:
        graph_path = Path(overlap_graph).resolve()
        extraction_path = graph_path.with_name('extraction.json')
        extraction = read_json(extraction_path)
        inputs[str(graph_path)] = sha(graph_path)
        inputs[str(extraction_path)] = sha(extraction_path)
        clips = {clip['clip']: clip for clip in extraction['clips']}
        resources = {resource: job for job in jobs for resource in job['resourceHashes']}
        for edge in read_json(graph_path)['edges']:
            if edge['left'] not in resources or edge['right'] not in resources:
                continue
            a, b = resources[edge['left']], resources[edge['right']]
            if a['source_id'] == b['source_id']:
                continue
            selected = []
            for side, job in [('left', a), ('right', b)]:
                clip = clips[edge[side]]
                if clip['source_smk_sha256'] != job['expectedSHA256']:
                    raise ValueError('Overlap graph source mismatch')
                frame = next(f for f in clip['frames'] if f['frame'] == edge[side+'_frame'])
                if frame['sha256'] != edge[side+'_png_sha256'] or sha(frame['path']) != frame['sha256']:
                    raise ValueError('Overlap graph PNG mismatch')
                pixels = image_identity(frame['path'])
                if pixels['rgb_sha256'] != frame['decoded_frame_rgb_sha256']:
                    raise ValueError('Overlap graph RGB mismatch')
                inputs[frame['path']] = frame['sha256']
                selected.append(dict(**pixels, frame=frame['frame'], path=frame['path'],
                    png_sha256=frame['sha256'], source_id=job['source_id'],
                    sourceClipHashes=job['resourceHashes'], selection_reason='verified_overlap_graph_frame'))
            if selected[0]['native_wh'] != selected[1]['native_wh']:
                continue
            # Recompute the held-out image-overlap gate, not a geometry join.
            p, q = np.asarray(edge['pixels_left']), np.asarray(edge['pixels_right'])
            homogeneous = np.column_stack((p, np.ones(len(p))))@np.asarray(edge['H']).T
            errors = np.linalg.norm(homogeneous[:, :2]/homogeneous[:, 2:]-q, axis=1)
            test = np.isin(edge['left_feature_ids'], edge['test_left_feature_ids'])
            if (test.sum() < 8 or (~test).sum() < 15 or edge['fit_inliers'] < 15 or
                    np.median(errors[test]) > 3 or np.mean(errors[test] < 3) < .6 or
                    min(edge['test_good_hull_image_fraction']) < .025):
                raise ValueError('Overlap graph held-out gate failed')
            selected = unique_samples(selected)
            for job in (a, b):
                extra = next((s for s in job['samples'] if s['native_wh'] == selected[0]['native_wh'] and
                              s['content_key'] not in {x['content_key'] for x in selected}), None)
                if extra and len(selected) < window_size:
                    selected.append(extra)
            if len(selected) < 2:
                continue
            all_windows.append(dict(kind='joint_cross_clip', clip_ids=[a['source_id'], b['source_id']],
                group='joint-unresolved:'+fingerprint([a['source_id'], b['source_id']]), samples=selected,
                state_join_accepted=False, overlap_evidence=dict(kind='verified_frame_overlap_graph',
                    path=str(graph_path), sha256=inputs[str(graph_path)], left=edge['left'], right=edge['right'],
                    left_frame=edge['left_frame'], right_frame=edge['right_frame'],
                    test_count=int(test.sum()), test_median=float(np.median(errors[test])),
                    caveat='2D held-out homography agreement, not metric 3D or state compatibility')))
    for window in all_windows:
        for sample in window['samples']:
            entry = cache_by_id.get(sample['content_key'])
            if entry is not None:
                sample['source_aliases'] = source_aliases(entry)
            else:
                _, frames = source_frames(sample['source_id'])
                frame = frames[sample['frame']]
                if frame['content_key'] != sample['content_key'] or frame['rgb_sha256'] != sample['rgb_sha256']:
                    raise ValueError('External overlap sample decoded frame mismatch')
                video = catalog[sample['source_id']]
                sample['source_aliases'] = [dict(source_id=sample['source_id'], frame=sample['frame'],
                    sourceVideoFrame=sample['frame'], pts_time=frame['pts_time'], sourcePath=video['sourcePath'],
                    expectedSHA256=video['expectedSHA256'], rgb_sha256=frame['rgb_sha256'])]
        window['id'] = fingerprint(window)[:24]
    return dict(schema=SCHEMA, frames_root=str(root), jobs=jobs, windows=all_windows,
                rejected_joint_aliases=rejected_aliases,
                excluded_non_navigation_aliases=non_navigation_aliases,
                coverage_scope='Selected unique image coverage only; NOT every original decoded frame reconstructed',
                verification_scope='All inputs of the loaded plan, before max-jobs execution filtering; job-ids changes the plan signature',
                input_hashes=inputs, settings=dict(window_size=window_size, size=size, precision='amp-fp16',
                max_views=4, cpu_threads=2, selective_fp16=False, min_free_bytes=12*GIB,
                max_output_bytes=5*GIB, geometry='pinhole regenerated from depth_z/K/camera-to-world'),
                script_sha256=sha(__file__), merge_helper_sha256=sha(Path(__file__).with_name('world_merge_runs.py')))


def verify_inputs(plan, paths=None):
    for path, expected in plan['input_hashes'].items():
        if paths is None or path in paths:
            if sha(path) != expected:
                raise ValueError('Input hash drift: '+path)


def verify_pixels(plan):
    checked = {}
    for window in plan['windows']:
        for sample in window['samples']:
            if sample['path'] not in checked:
                checked[sample['path']] = image_identity(sample['path'])
            pixels = checked[sample['path']]
            if any(pixels[k] != sample[k] for k in pixels):
                raise ValueError('Pixel identity mismatch: '+sample['path'])


class GPUBackend:
    """Lazy adapter: neither construction nor identity loads the model."""
    def identity(self):
        import world_gpu
        base = world_gpu.baseline
        cache = ROOT/'data/model-cache'
        snapshot = cache/'models--facebook--map-anything-apache'/'snapshots'/base.REVISION
        weights_sha = sha(snapshot/'model.safetensors')
        if weights_sha != base.WEIGHTS_SHA256:
            raise ValueError('Pinned model cache checkpoint hash drift')
        source_revision = subprocess.check_output(['git', 'rev-parse', 'HEAD'], cwd=base.SOURCE, text=True).strip()
        source_diff = subprocess.check_output(['git', 'diff', '--stat'], cwd=base.SOURCE, text=True)
        if source_revision != base.SOURCE_REVISION or source_diff:
            raise ValueError('Pinned model source revision/diff drift')
        return dict(kind='cuda-offload', gpu_helper_sha256=sha(world_gpu.__file__),
                    cpu_helper_sha256=sha(base.__file__), checkpoint_sha256=weights_sha,
                    checkpoint_config_sha256=sha(snapshot/'config.json'),
                    checkpoint_revision=base.REVISION, source_revision=base.SOURCE_REVISION,
                    dino_revision=base.DINO_REVISION, numpy_version=np.__version__,
                    dino_hubconf_sha256=sha(cache/'torch-hub'/('facebookresearch_dinov2_'+base.DINO_REVISION)/'hubconf.py'),
                    packages={name: importlib.metadata.version(name) for name in ('torch', 'accelerate', 'safetensors')},
                    cuda_visible_devices=os.environ.get('CUDA_VISIBLE_DEVICES'),
                    validation_receipts={str(p): sha(p) for name in (
                        'mapanything-cuda-train-20261024T101257Z-96aeed24',
                        'mapanything-cpu-train-20261024T101202Z-f8344161')
                        for p in [ROOT/'data/world-reconstruction'/name/'run.json'] if p.is_file()})

    def load(self):
        import world_gpu
        import torch
        if torch.get_num_interop_threads() != 2:
            torch.set_num_interop_threads(2)
        return world_gpu.load_gpu_model(selective_fp16=False)

    def infer(self, model, paths, **kwargs):
        import world_gpu
        return world_gpu.infer_window(model, paths, **kwargs)

    def recover(self):
        import torch
        gc.collect()
        torch.cuda.empty_cache()


def compact_arrays(arrays, samples):
    required = ('depth_z', 'intrinsics', 'camera_poses', 'conf', 'non_ambiguous_mask', 'rgb')
    for key, value in arrays.items():
        if not np.isfinite(value).all():
            raise ValueError('Nonfinite inference output: '+key)
    n = len(samples)
    if any(key not in arrays or arrays[key].shape[0] != n for key in required):
        raise ValueError('Missing views or compact fields')
    z = arrays['depth_z']
    if z.ndim != 4 or z.shape[-1] != 1 or not np.all(z > 0):
        raise ValueError('Nonpositive depth or malformed Z')
    h, w = z.shape[1:3]
    if arrays['intrinsics'].shape != (n, 3, 3) or arrays['camera_poses'].shape != (n, 4, 4):
        raise ValueError('Malformed calibration')
    if arrays['rgb'].shape != (n, h, w, 3):
        raise ValueError('Malformed RGB')
    if arrays['rgb'].dtype != np.uint8:
        raise ValueError('RGB must preserve uint8 pixels')
    if any(arrays[k].shape not in ((n, h, w), (n, h, w, 1)) for k in ('conf', 'non_ambiguous_mask')):
        raise ValueError('Malformed confidence/mask')
    K, poses = arrays['intrinsics'], arrays['camera_poses']
    if np.any(K[:, [0, 1], [0, 1]] <= 0) or np.any(np.abs(np.linalg.det(K)) < 1e-8):
        raise ValueError('Invalid intrinsics')
    if not np.allclose(poses[:, 3], [0, 0, 0, 1], atol=1e-4) or not np.allclose(
            np.swapaxes(poses[:, :3, :3], 1, 2)@poses[:, :3, :3], np.eye(3), atol=1e-3):
        raise ValueError('Invalid camera-to-world poses')
    if np.any(np.linalg.det(poses[:, :3, :3]) < .99):
        raise ValueError('Reflected poses')
    result = {k: np.asarray(arrays[k], dtype=np.uint8 if k == 'rgb' else
              np.bool_ if k == 'non_ambiguous_mask' else np.float32) for k in required}
    if any(not np.isfinite(value).all() for value in result.values()):
        raise ValueError('Compact float32 conversion overflow')
    result['source_frames'] = np.array([s['frame'] for s in samples], dtype=np.int32)
    result['image_ids'] = np.array([s['content_key'] for s in samples])
    result['source_aliases_json'] = np.array([json.dumps(s['source_aliases'], sort_keys=True) for s in samples])
    return result


def read_arrays(path):
    with np.load(path, allow_pickle=False) as archive:
        return {key: archive[key] for key in archive.files}


def align_shared(reference, source, shared):
    if len(shared) < 2:
        return None, dict(accepted=False, reason='Fewer than two exact image anchors')
    try:
        # Corresponding masked pixels only, with a fixed held-out subset in the
        # existing robust fitter. Learned rays/worldpoints are never needed.
        ref = anchor_points(reference, [i for i, _ in shared])
        src = anchor_points(source, [j for _, j in shared])
        masks = []
        for i, j in shared:
            a = reference['non_ambiguous_mask'][i].squeeze()[4:-4:12, 4:-4:12]
            b = source['non_ambiguous_mask'][j].squeeze()[4:-4:12, 4:-4:12]
            masks.append((a & b).reshape(-1))
        valid = np.concatenate(masks)
        alignment, diagnostic = robust_alignment(src[valid], ref[valid])
        cameras = shared_camera_diagnostics(reference, source, shared, alignment)
        # A stationary/single-location trajectory cannot normalize center error.
        # Use robust shared 3D spread as an explicit fallback, not near-zero /1e-9.
        denom = max(cameras['reference_trajectory_diameter'], diagnostic['reference_spread']*.1, 1e-8)
        ids = [i for i, _ in shared]
        js = [j for _, j in shared]
        centers = source['camera_poses'][js, :3, 3]
        transformed = alignment[0]*centers@alignment[1].T+alignment[2]
        errors = np.linalg.norm(transformed-reference['camera_poses'][ids, :3, 3], axis=1)
        cameras.update(center_normalizer=denom, center_relative_median=float(np.median(errors)/denom),
                       center_relative_max=float(errors.max()/denom))
        diagnostic.update(shared_images=len(shared), cameras=cameras,
                          point_alignment_accepted=diagnostic['accepted'])
        diagnostic['accepted'] = bool(diagnostic['accepted'] and cameras['center_relative_median'] <= .1 and
            cameras['center_relative_max'] <= .25 and cameras['rotation_error_degrees_median'] <= 2 and
            cameras['rotation_error_degrees_max'] <= 5)
        return alignment, diagnostic
    except (ValueError, np.linalg.LinAlgError) as exc:
        return None, dict(accepted=False, reason=str(exc))


def sim_matrix(alignment):
    value = np.eye(4)
    value[:3, :3] = alignment[0]*alignment[1]
    value[:3, 3] = alignment[2]
    return value


def export_forest(store, records):
    """Two windows in RAM at most; disk chunks remain the canonical geometry."""
    nodes, edges, index = {}, [], defaultdict(list)
    camera_buffer = io.BytesIO()
    for record in records:
        window = record['window']
        node_id = window['id']
        arrays = read_arrays(record['artifact']['path'])
        candidates = Counter()
        for sample in window['samples']:
            candidates.update(index[(window['group'], sample['content_key'])])
        root, parent, matrix = node_id, None, np.eye(4)
        for other_id, count in candidates.most_common():
            if count < 2:
                continue
            other = nodes[other_id]
            reference = read_arrays(other['artifact']['path'])
            lookup = {s['content_key']: i for i, s in enumerate(other['samples'])}
            shared = [(lookup[s['content_key']], j) for j, s in enumerate(window['samples']) if s['content_key'] in lookup]
            alignment, diagnostic = align_shared(reference, arrays, shared)
            edges.append(dict(source=node_id, target=other_id, **diagnostic))
            del reference
            if diagnostic['accepted']:
                parent, root = other_id, other['root']
                matrix = np.asarray(other['relativeTransform'])@sim_matrix(alignment)
                break
        nodes[node_id] = dict(root=root, parent=parent, relativeTransform=matrix.tolist(),
            kind=window['kind'], joint_semantics=window.get('joint_semantics'),
            clip_ids=window['clip_ids'], group=window['group'], samples=window['samples'], artifact=record['artifact'])
        scale = float(np.cbrt(np.linalg.det(matrix[:3, :3])))
        rotation = matrix[:3, :3]/scale
        poses = arrays['camera_poses'].astype(np.float64)
        poses[:, :3, :3] = rotation@poses[:, :3, :3]
        poses[:, :3, 3] = poses[:, :3, 3]@matrix[:3, :3].T+matrix[:3, 3]
        # Geometry in root coordinates, with RGB/conf/mask referenced from the
        # immutable local NPZ rather than duplicated into every export.
        canonical = store.root/'canonical'/(node_id+'-'+record['artifact']['sha256'][:12]+'-'+fingerprint(matrix.tolist())[:12]+'.npz')
        canonical_arrays = dict(depth_z=arrays['depth_z']*scale, intrinsics=arrays['intrinsics'],
                camera_poses=poses, source_frames=arrays['source_frames'], image_ids=arrays['image_ids'],
                source_aliases_json=arrays['source_aliases_json'])
        if canonical.exists():
            try:
                saved = read_arrays(canonical)
                valid = set(saved) == set(canonical_arrays) and all(
                    np.array_equal(saved[k], v) for k, v in canonical_arrays.items())
                del saved
            except (ValueError, OSError):
                valid = False
        else:
            valid = False
        if not valid:
            store.npz(canonical, canonical_arrays)
        nodes[node_id]['canonical'] = dict(path=str(canonical), sha256=sha(canonical), root=root,
                                         appearance_source=record['artifact']['path'])
        for i, sample in enumerate(window['samples']):
            camera_buffer.write(encoded(dict(window=node_id, component=root, view=i, image_id=sample['content_key'],
                source_id=sample['source_id'], sourceVideoFrame=sample['frame'], clip_ids=window['clip_ids'],
                aliases=sample['source_aliases'],
                intrinsics=arrays['intrinsics'][i].tolist(), camera_to_root=poses[i].tolist())))
            index[(window['group'], sample['content_key'])].append(node_id)
        del arrays
    forest = dict(schema=SCHEMA, nodes=nodes, edges=edges,
        components=len({n['root'] for n in nodes.values()}),
        claim='Disconnected state-separated component forest; NOT one physically aligned full world',
        coordinates='camera-to-root rigid poses; root-scaled Z; regenerate points with inverse K; no learned rays')
    store.json(store.root/'forest.json', forest)
    store.write(store.root/'source-cameras.jsonl', camera_buffer.getvalue())
    return forest


def runner(plan, output, resume=False, max_jobs=None, backend=None):
    """Explicit execution API. Inject identity/load/infer/recover for CPU tests."""
    if max_jobs is not None and max_jobs < 1:
        raise ValueError('max_jobs must be positive')
    backend = backend or GPUBackend()
    output = Path(output).resolve()
    if resume:
        if not output.is_dir():
            raise ValueError('Resume output does not exist')
    else:
        output.mkdir(parents=False, exist_ok=False, mode=0o700)
    lock = open(output/'runner.lock', 'a')
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        # One OS-wide GPU process even if another output directory is selected.
        gpu_lock = open('/tmp/kilo/world-allgame-gpu.lock', 'a')
        try:
            fcntl.flock(gpu_lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return _run_locked(plan, output, resume, max_jobs, backend)
        finally:
            gpu_lock.close()
    finally:
        lock.close()


def _run_locked(plan, output, resume, max_jobs, backend):
    store = Store(output)
    store.guard(16*1024**2)
    identity = backend.identity()
    signature = fingerprint(dict(plan=plan, backend=identity))
    if resume:
        previous = read_json(output/'plan.json')
        if previous['signature'] != signature:
            raise ValueError('Resume rejected: model/settings/plan/input hash fingerprint changed')
    else:
        store.json(output/'plan.json', dict(signature=signature, plan=plan, backend=identity))
    verify_inputs(plan)
    verify_pixels(plan)
    selected_jobs = plan['jobs'][:max_jobs] if max_jobs else plan['jobs']
    ids = {j['source_id'] for j in selected_jobs}
    pending = [w for w in plan['windows'] if set(w['clip_ids']) <= ids]
    completed, failures, records = {}, {}, []
    counts = dict(inference_calls=0, resumed_windows=0, model_loads=0)
    model = None
    try:
        def process(window, depth=0):
            nonlocal model
            key = window['id']
            status_path = output/'windows'/(key+'.json')
            if status_path.exists():
                old = read_json(status_path)
                if old.get('signature') != signature:
                    raise ValueError('Window signature mismatch')
                if old['status'] == 'completed' and Path(old['artifact']['path']).is_file() and sha(old['artifact']['path']) == old['artifact']['sha256']:
                    records.append(old)
                    completed[key] = old
                    counts['resumed_windows'] += 1
                    return True
                if old['status'] == 'split':
                    ok = all([process(child, depth+1) for child in old['children']])
                    if ok:
                        completed[key] = old
                    else:
                        failures[key] = old
                    return ok
            store.guard(32*1024**2)
            attempt = uuid.uuid4().hex
            attempt_dir = output/'attempts'/key/attempt
            attempt_dir.mkdir(parents=True)
            paths = {s['path'] for s in window['samples']}
            paths.update(j['sourcePath'] for j in plan['jobs'] if j['source_id'] in window['clip_ids'])
            report = dict(window=window, signature=signature, status='running', attempt=attempt,
                          started=time.time(), artifact=None)
            store.json(attempt_dir/'report.json', report)
            try:
                verify_inputs(plan, paths)
                if model is None:
                    model, model_report = backend.load()
                    counts['model_loads'] += 1
                    store.json(output/('model-load-'+attempt+'.json'), model_report)
                counts['inference_calls'] += 1
                arrays, metrics = backend.infer(model, [s['path'] for s in window['samples']],
                    size=plan['settings']['size'], precision=plan['settings']['precision'], max_views=4)
                report.update(metrics=metrics, returned_shapes={k: list(v.shape) for k, v in arrays.items()},
                              finite_fields={k: bool(np.isfinite(v).all()) for k, v in arrays.items()},
                              positive_depth_fraction=float(np.mean(arrays['depth_z'] > 0)) if 'depth_z' in arrays else None)
                compact = compact_arrays(arrays, window['samples'])
                del arrays
                verify_inputs(plan, paths)
                report['artifact'] = store.npz(attempt_dir/'predictions.npz', compact)
                del compact
                report.update(status='completed', metrics=metrics, input_hashes_unchanged=True,
                              actual_views=len(window['samples']), elapsed_seconds=time.time()-report['started'])
                store.json(attempt_dir/'report.json', report)
                store.json(status_path, report)
                store.event(dict(window=key, attempt=attempt, status='completed', views=report['actual_views'], metrics=metrics))
                records.append(report)
                completed[key] = report
                return True
            except DiskGuard:
                raise
            except Exception as exc:
                report.update(status='failed', error=f'{type(exc).__name__}: {exc}',
                              elapsed_seconds=time.time()-report['started'])
                store.json(attempt_dir/'report.json', report)
                store.event(dict(window=key, attempt=attempt, status='failed', error=report['error']))
                if model is None:
                    store.json(status_path, report)
                    raise
                # Bounded split only for actual CUDA OOM, never numerical errors
                # or input drift. Leaves cover all views, no CPU fallback.
                oom = 'out of memory' in str(exc).lower() and ('cuda' in str(exc).lower() or 'OutOfMemory' in type(exc).__name__)
                if oom and len(window['samples']) > 1 and depth < 3:
                    exc.__traceback__ = None
                    backend.recover()
                    midpoint = (len(window['samples'])+1)//2
                    children = []
                    for samples in (window['samples'][:midpoint], window['samples'][midpoint:]):
                        child = {**window, 'samples': samples, 'split_parent': key, 'split_reason': report['error']}
                        if window['kind'] == 'joint_cross_clip':
                            child['kind'] = 'split_leaf'
                            child['original_kind'] = 'joint_cross_clip'
                            child['joint_semantics'] = 'Not certified joint after OOM partition; original clip IDs are provenance only'
                        child['id'] = fingerprint(child)[:24]
                        children.append(child)
                    report.update(status='split', children=children)
                    store.json(status_path, report)
                    ok = all([process(child, depth+1) for child in children])
                    if ok:
                        completed[key] = report
                    else:
                        failures[key] = report
                    return ok
                store.json(status_path, report)
                failures[key] = report
                return False

        for number, window in enumerate(pending, 1):
            process(window)
            store.json(output/'status.json', dict(status='running', planned_windows=len(pending),
                completed_windows=sum(w['id'] in completed for w in pending), completed_leaf_windows=len(records),
                failed_windows=len(failures), input_signature=signature))
            if number % 10 == 0:
                print('ALLGAME_PROGRESS', json.dumps(dict(windows=number, planned=len(pending),
                    completed=len(completed), failed=len(failures), **counts)), flush=True)
        verify_inputs(plan)
        if backend.identity() != identity:
            raise ValueError('Backend/model identity changed during execution')
        forest = export_forest(store, records)
        covered = defaultdict(set)
        for record in records:
            for sample in record['window']['samples']:
                covered[sample['source_id']].add(sample['content_key'])
        jobs = []
        for job in plan['jobs']:
            wanted = {s['content_key'] for s in job['samples']}
            done = wanted <= covered[job['source_id']] and bool(wanted) and job['source_id'] in ids
            jobs.append(dict(source_id=job['source_id'], role=job['role'], group=job['group'],
                candidate_engine_list_ids=job['candidate_engine_list_ids'], state_policy=job['state_policy'],
                status='completed' if done else 'blocked_decode' if job['input_status'] != 'ready' else 'pending_or_failed',
                selected_views=len(wanted), persisted_views=len(wanted & covered[job['source_id']]),
                coverage_scope=plan['coverage_scope'],
                geometry_policy=job['geometryPolicy']))
        store.json(output/'jobs.json', jobs)
        result = dict(status='completed' if all(j['status'] == 'completed' for j in jobs) and not failures else 'partial',
            total_jobs=len(jobs), selected_jobs=len(selected_jobs), completed_jobs=sum(j['status'] == 'completed' for j in jobs),
            job_status_counts=dict(Counter(j['status'] for j in jobs)), planned_windows=len(pending),
            completed_leaf_windows=len(records), failed_windows=len(failures),
            joint_cross_clip_windows=sum(r['window']['kind'] == 'joint_cross_clip' for r in records),
            actual_inferred_or_resumed_views=sum(r['actual_views'] for r in records),
            invocation_counts=counts,
            coverage_scope=plan['coverage_scope'], verification_scope=plan['verification_scope'],
            components=forest['components'], source_hashes_unchanged=True, input_signature=signature,
            peak_rss_kib=resource.getrusage(resource.RUSAGE_SELF).ru_maxrss,
            output_bytes=store.bytes, disk_free_bytes=shutil.disk_usage(output).free,
            claim=forest['claim'])
        store.json(output/'status.json', result)
        return result
    except BaseException as exc:
        try:
            store.json(output/'status.json', dict(status='stopped_resumable', error=f'{type(exc).__name__}: {exc}',
                completed_windows=len(completed), failed_windows=len(failures), input_signature=signature))
        except DiskGuard:
            pass
        raise
    finally:
        del model
        gc.collect()


def main():
    parser = argparse.ArgumentParser(description=__doc__, epilog=
        'Verification covers every input in the loaded plan, even with --max-jobs. '
        '--job-ids creates a different, limited plan signature: it cannot resume a full-plan output. '
        'Use separate output directories for isolated smoke and full processing.')
    parser.add_argument('--frames-root', type=Path, required=True)
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--resume', action='store_true')
    parser.add_argument('--max-jobs', type=int, help='Execute first N jobs; still verify ALL loaded-plan inputs. Does not change signature.')
    parser.add_argument('--job-ids', nargs='+', help='Source SHA IDs or engine resource hashes (e.g. 020c1001 04291000 008c0451)')
    parser.add_argument('--overlap-graph', type=Path, help='Verified world_extra_views image graph (with sibling extraction.json)')
    parser.add_argument('--window-size', type=int, default=4)
    parser.add_argument('--size', type=int, default=336)
    parser.add_argument('--execute', action='store_true', help='Explicitly load CUDA model and run. Omit for validation only.')
    args = parser.parse_args()
    if args.max_jobs is not None and args.max_jobs < 1:
        parser.error('--max-jobs must be positive')
    plan = load_plan(args.frames_root, args.window_size, args.size, args.job_ids, args.overlap_graph)
    if not args.execute:
        verify_inputs(plan)
        verify_pixels(plan)
        print(json.dumps(dict(status='validated_no_inference', jobs=len(plan['jobs']), windows=len(plan['windows']),
                              rejected_joint_alias_images=len(plan['rejected_joint_aliases']),
                              window_kind_counts=dict(Counter(w['kind'] for w in plan['windows'])),
                              joint_evidence_counts=dict(Counter(w['overlap_evidence']['kind'] for w in plan['windows']
                                                                 if w['kind'] == 'joint_cross_clip')),
                              coverage_scope=plan['coverage_scope'], verification_scope=plan['verification_scope'],
                              joint_cross_clip_windows=sum(w['kind'] == 'joint_cross_clip' for w in plan['windows']))))
        return 0
    result = runner(plan, args.output, args.resume, args.max_jobs)
    print(json.dumps(result, sort_keys=True))
    return 0 if not result['failed_windows'] else 1


if __name__ == '__main__':
    raise SystemExit(main())

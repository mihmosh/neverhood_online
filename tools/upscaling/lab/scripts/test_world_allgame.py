"""Deterministic CPU-only orchestration tests. Never imports a GPU backend."""
import copy
import hashlib
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

import cv2
import numpy as np

import world_allgame as world


class Backend:
    def __init__(self, fail=None):
        self.calls = []
        self.loads = 0
        self.fail = fail
        self.recoveries = 0

    def identity(self):
        return {'test_scene': 'deterministic-v1', 'checkpoint': 'no-model'}

    def load(self):
        self.loads += 1
        return object(), {'test_only': True, 'checkpoint': 'no-model'}

    def recover(self):
        self.recoveries += 1

    def infer(self, model, paths, **kwargs):
        self.calls.append(list(paths))
        if self.fail == 'oom' and len(paths) > 2:
            raise RuntimeError('CUDA out of memory (synthetic)')
        if self.fail == 'error':
            raise RuntimeError('synthetic backend failure')
        rgb = np.stack([cv2.cvtColor(cv2.imread(str(p)), cv2.COLOR_BGR2RGB) for p in paths])
        n, h, w = rgb.shape[:3]
        yy, xx = np.indices((h, w))
        ids = rgb[:, 0, 0, 0].astype(int)
        K = np.repeat(np.array([[75., 0, 39.5], [0, 75., 31.5], [0, 0, 1.]])[None], n, axis=0)
        poses = np.repeat(np.eye(4)[None], n, axis=0)
        poses[:, 0, 3] = ids*.2
        depth = np.stack([3.+.004*xx+.002*yy+i*.01 for i in ids])[..., None]
        if self.fail == 'negative':
            depth[0, 0, 0, 0] = -1.
        if self.fail == 'nan':
            depth[0, 0, 0, 0] = np.nan
        result = dict(depth_z=depth, intrinsics=K, camera_poses=poses, conf=np.ones((n, h, w)),
                      non_ambiguous_mask=np.ones((n, h, w), bool), rgb=rgb)
        if self.fail == 'missing':
            result['rgb'] = result['rgb'][:-1]
        return result, dict(forward_seconds=.01, cuda_peak_allocated_bytes=0, test_only=True)


class AllgameTests(unittest.TestCase):
    def setUp(self):
        # /tmp is a small tmpfs; production's 12GiB floor is tested explicitly.
        self.disk = patch('world_allgame.shutil.disk_usage', return_value=type('Disk', (), {'free': 100*world.GIB})())
        self.disk.start()
        self.addCleanup(self.disk.stop)
        self.temporary = tempfile.TemporaryDirectory(dir='/tmp/kilo')
        self.root = Path(self.temporary.name)
        self.frames = self.root/'frames'
        self.frames.mkdir()
        self.serial = 0

    def tearDown(self):
        self.temporary.cleanup()

    def dump(self, path, value):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(world.encoded(value))

    def fixture(self, sequences=((0, 1, 2, 3, 4, 5),), roles=None, image_kind='textured', shapes=None):
        videos, queue, cache = [], [], {}
        roles = roles or ['navigation_motion']*len(sequences)
        for index, sequence in enumerate(sequences):
            source = self.frames/f'source-{index}.smk'
            source.write_bytes(f'original-{index}'.encode())
            source_id = world.sha(source)
            samples = []
            video = dict(id=source_id, sourcePath=str(source), expectedSHA256=source_id,
                         resourceHashes=[f'{index:08x}'],
                         role=roles[index], geometryPolicy='separate unverified states', statePolicy='unresolved',
                         navigationReferences=[dict(listId='shared-engine-list', index=index, field='middle')])
            for frame, image_id in enumerate(sequence):
                h, w = (shapes or {}).get(image_id, (64, 80))
                yy, xx = np.indices((h, w))
                if image_kind == 'textured':
                    gray = ((xx*7+yy*13) % 96+image_id).astype(np.uint8)
                elif image_kind == 'nearuniform':
                    gray = (image_id+(xx+yy) % 2).astype(np.uint8)
                else:
                    gray = np.full((h, w), image_id, np.uint8)
                image = np.repeat(gray[..., None], 3, axis=2)
                image[0, 0] = image_id
                path = self.frames/f'image-{image_id}.png'
                self.assertTrue(cv2.imwrite(str(path), image))
                pixels = world.image_identity(path)
                sample = dict(**pixels, path=str(path), png_sha256=world.sha(path), frame=frame,
                              source_id=source_id, sourceClipHashes=[f'{index:08x}'], pts_time=str(frame))
                samples.append(sample)
                entry = cache.setdefault(pixels['content_key'], dict(**pixels, path=str(path),
                    png_sha256=world.sha(path), bytes=path.stat().st_size, aliases=[]))
                entry['aliases'].append(dict(source_id=source_id, frame=frame, role=roles[index],
                                            resourceHashes=[f'{index:08x}'], pts_time=str(frame)))
            report_path = self.frames/'videos'/(source_id+'.json')
            self.dump(report_path, dict(id=source_id, expectedSHA256=source_id, selected=samples, status='decoded',
                frames=[{k: s[k] for k in ('frame', 'pts_time', 'content_key', 'rgb_sha256')} for s in samples]))
            queue.append(dict(source_id=source_id, resourceHashes=[f'{index:08x}'], role=roles[index],
                decode_status='decoded', execution_status='blocked_parent_gpu_acceptance',
                geometry_status='unresolved', candidate_engine_list_ids=['shared-engine-list'],
                state_policy='unresolved', samples=samples, report=str(report_path)))
            videos.append(video)
        catalog_path = self.frames/'catalog.json'
        self.dump(catalog_path, dict(videos=videos))
        self.dump(self.frames/'input-snapshot.json', dict(catalog_path=str(catalog_path),
            catalog_sha256=world.sha(catalog_path), catalog=dict(videos=videos)))
        (self.frames/'ready-queue.jsonl').write_bytes(b''.join(world.encoded(q) for q in queue))
        (self.frames/'image-cache.jsonl').write_bytes(b''.join(world.encoded(q) for q in cache.values()))
        return world.load_plan(self.frames), queue

    def output(self):
        self.serial += 1
        return self.root/f'output-{self.serial}'

    def run_plan(self, plan, **kwargs):
        backend = kwargs.pop('backend', Backend())
        output = kwargs.pop('output', self.output())
        result = world.runner(plan, output, backend=backend, **kwargs)
        return result, output, backend

    def test_window_coverage_and_exact_two_anchors(self):
        for n in range(1, 22):
            samples = [dict(content_key=str(i)) for i in range(n)]
            windows = world.windows(samples)
            self.assertEqual({s['content_key'] for window in windows for s in window}, {str(i) for i in range(n)})
            for a, b in zip(windows, windows[1:]):
                self.assertEqual(a[-2:], b[:2])
                self.assertEqual(len({s['content_key'] for s in a} & {s['content_key'] for s in b}), 2)
            self.assertTrue(all(1 <= len(w) <= 4 for w in windows))

    def test_source_id_dedup_and_singleton(self):
        plan, _ = self.fixture(((2, 2, 2),))
        self.assertEqual(len(plan['windows']), 1)
        self.assertEqual(len(plan['windows'][0]['samples']), 1)
        result, output, backend = self.run_plan(plan)
        self.assertEqual(result['completed_jobs'], 1)
        self.assertEqual(len(backend.calls[0]), 1)
        self.assertEqual(world.read_json(output/'forest.json')['components'], 1)

    def test_model_load_once_compact_canonical_common_coordinates(self):
        plan, _ = self.fixture()
        result, output, backend = self.run_plan(plan)
        self.assertEqual(backend.loads, 1)
        self.assertEqual(len(backend.calls), 2)
        self.assertEqual(result['status'], 'completed')
        forest = world.read_json(output/'forest.json')
        self.assertEqual(forest['components'], 1)
        self.assertTrue(forest['edges'][0]['accepted'])
        for node in forest['nodes'].values():
            arrays = world.read_arrays(node['artifact']['path'])
            self.assertEqual(set(arrays), {'depth_z', 'intrinsics', 'camera_poses', 'conf',
                'non_ambiguous_mask', 'rgb', 'source_frames', 'image_ids', 'source_aliases_json'})
            canonical = world.read_arrays(node['canonical']['path'])
            np.testing.assert_allclose(canonical['camera_poses'], arrays['camera_poses'], atol=1e-6)
            np.testing.assert_allclose(canonical['depth_z'], arrays['depth_z'], atol=1e-6)
        self.assertEqual(len(world.read_jsonl(output/'source-cameras.jsonl')), 8)
        self.assertFalse(list(output.rglob('*.ply')))

    def test_resume_without_model_load_and_hash_drift_rejection(self):
        plan, _ = self.fixture()
        _, output, _ = self.run_plan(plan)
        files = {str(p): world.sha(p) for p in (output/'attempts').rglob('*') if p.is_file()}
        result, _, backend = self.run_plan(plan, output=output, resume=True)
        self.assertEqual(backend.loads, 0)
        self.assertFalse(backend.calls)
        self.assertEqual(result['invocation_counts']['resumed_windows'], 2)
        self.assertEqual(files, {str(p): world.sha(p) for p in (output/'attempts').rglob('*') if p.is_file()})
        sample = plan['jobs'][0]['samples'][0]
        Path(sample['path']).write_bytes(b'changed input')
        with self.assertRaisesRegex(ValueError, 'hash drift'):
            world.runner(plan, output, resume=True, backend=Backend())

    def test_resume_rejects_settings_and_model_drift(self):
        plan, _ = self.fixture()
        _, output, _ = self.run_plan(plan)
        changed = copy.deepcopy(plan)
        changed['settings']['size'] = 224
        with self.assertRaisesRegex(ValueError, 'fingerprint changed'):
            world.runner(changed, output, resume=True, backend=Backend())
        backend = Backend()
        backend.identity = lambda: {'test_scene': 'different-model'}
        with self.assertRaisesRegex(ValueError, 'fingerprint changed'):
            world.runner(plan, output, resume=True, backend=backend)
        self.assertEqual(backend.loads, 0)

    def test_failed_attempt_retry_preserves_prior_artifacts(self):
        plan, _ = self.fixture(((0, 1, 2),))
        result, output, _ = self.run_plan(plan, backend=Backend('error'))
        self.assertEqual(result['completed_jobs'], 0)
        self.assertEqual(result['failed_windows'], 1)
        priors = {str(p): world.sha(p) for p in (output/'attempts').rglob('report.json')}
        result, _, _ = self.run_plan(plan, output=output, resume=True)
        self.assertEqual(result['status'], 'completed')
        for path, digest in priors.items():
            self.assertEqual(world.sha(path), digest)
        self.assertEqual(len(list((output/'attempts').rglob('report.json'))), 2)

    def test_corrupt_or_missing_completed_archive_is_retried(self):
        plan, _ = self.fixture(((0, 1),))
        _, output, _ = self.run_plan(plan)
        artifact = next((output/'attempts').rglob('predictions.npz'))
        artifact.unlink()
        result, _, backend = self.run_plan(plan, output=output, resume=True)
        self.assertEqual(result['status'], 'completed')
        self.assertEqual(len(backend.calls), 1)

    def test_no_fake_completion_on_nonfinite_negative_or_missing_views(self):
        plan, _ = self.fixture(((0, 1, 2, 3),))
        for failure in ('negative', 'nan', 'missing'):
            result, output, _ = self.run_plan(plan, backend=Backend(failure))
            self.assertEqual(result['completed_jobs'], 0)
            self.assertEqual(result['failed_windows'], 1)
            self.assertFalse(list(output.rglob('predictions.npz')))

    def test_oom_splits_bounded_and_resume_covers_all_views(self):
        plan, _ = self.fixture(((0, 1, 2, 3),))
        result, output, backend = self.run_plan(plan, backend=Backend('oom'))
        self.assertEqual(result['completed_jobs'], 1)
        self.assertEqual([len(call) for call in backend.calls], [4, 2, 2])
        self.assertEqual(backend.loads, 1)
        self.assertEqual(backend.recoveries, 1)
        self.assertEqual(result['completed_leaf_windows'], 2)
        result, _, backend = self.run_plan(plan, output=output, resume=True)
        self.assertEqual(result['completed_jobs'], 1)
        self.assertFalse(backend.calls)

    def test_state_separation_and_actual_joint_crossclip_forward(self):
        plan, queue = self.fixture(((0, 1, 2, 3), (2, 3, 4, 5), (2, 3, 6)),
                                   ['navigation_motion', 'navigation_motion', 'unclassified'])
        joint = [w for w in plan['windows'] if w['kind'] == 'joint_cross_clip']
        self.assertEqual(len(joint), 1)
        self.assertTrue(all(len(w['clip_ids']) == 2 and not w['state_join_accepted'] for w in joint))
        self.assertTrue(any(len({s['source_id'] for s in w['samples']}) == 2 for w in joint))
        result, output, backend = self.run_plan(plan)
        self.assertEqual(result['joint_cross_clip_windows'], 1)
        for window in joint:
            self.assertIn([s['path'] for s in window['samples']], backend.calls)
        forest = world.read_json(output/'forest.json')
        self.assertEqual(forest['components'], 4)
        self.assertFalse(forest['edges'])
        self.assertEqual(result['completed_jobs'], 3)
        self.assertEqual(len({j['group'] for j in world.read_json(output/'jobs.json')}), 3)

    def test_oom_partition_does_not_fake_joint_completion(self):
        plan, _ = self.fixture(((0, 1, 2, 3), (2, 3, 4, 5)))
        result, output, _ = self.run_plan(plan, backend=Backend('oom'))
        self.assertEqual(result['completed_jobs'], 2)
        self.assertEqual(result['joint_cross_clip_windows'], 0)
        forest = world.read_json(output/'forest.json')
        self.assertTrue(any(node['joint_semantics'] for node in forest['nodes'].values()))

    def test_max_jobs_smoke_not_mass(self):
        plan, _ = self.fixture(((0, 1), (2, 3), (4, 5), (6, 7)))
        result, _, backend = self.run_plan(plan, max_jobs=3)
        self.assertEqual(result['selected_jobs'], 3)
        self.assertEqual(result['completed_jobs'], 3)
        self.assertEqual(result['total_jobs'], 4)
        self.assertEqual(result['status'], 'partial')
        self.assertEqual(len(backend.calls), 3)

    def test_unrelated_geometry_rejected(self):
        backend = Backend()
        plan, _ = self.fixture(((0, 1),))
        arrays, _ = backend.infer(None, [s['path'] for s in plan['windows'][0]['samples']])
        other = copy.deepcopy(arrays)
        rng = np.random.default_rng(4)
        other['depth_z'] = rng.uniform(.1, 30, other['depth_z'].shape)
        _, report = world.align_shared(arrays, other, [(0, 0), (1, 1)])
        self.assertFalse(report['accepted'])

    def test_stationary_camera_fallback_not_false_error(self):
        plan, _ = self.fixture(((0, 1),))
        arrays, _ = Backend().infer(None, [s['path'] for s in plan['windows'][0]['samples']])
        arrays['camera_poses'][:, 0, 3] = 0
        other = copy.deepcopy(arrays)
        other['camera_poses'][:, 0, 3] = .5
        _, report = world.align_shared(arrays, other, [(0, 0), (1, 1)])
        self.assertTrue(report['accepted'])
        self.assertEqual(report['cameras']['reference_trajectory_diameter'], 0)
        self.assertGreater(report['cameras']['center_normalizer'], .001)

    def test_camera_gate_rejects_point_agreement_with_camera_rotation_drift(self):
        plan, _ = self.fixture(((0, 1),))
        arrays, _ = Backend().infer(None, [s['path'] for s in plan['windows'][0]['samples']])
        other = copy.deepcopy(arrays)
        theta = .3
        other['camera_poses'][1, :3, :3] = [[np.cos(theta), 0, np.sin(theta)], [0, 1, 0],
                                           [-np.sin(theta), 0, np.cos(theta)]]
        _, report = world.align_shared(arrays, other, [(0, 0), (1, 1)])
        self.assertFalse(report['accepted'])

    def test_disk_guard_before_model_load(self):
        plan, _ = self.fixture(((0,),))
        backend = Backend()
        with patch('world_allgame.shutil.disk_usage', return_value=type('Disk', (), {'free': 11*world.GIB})()):
            with self.assertRaises(world.DiskGuard):
                world.runner(plan, self.output(), backend=backend)
        self.assertEqual(backend.loads, 0)

    def test_input_mutation_during_inference_not_completed(self):
        plan, _ = self.fixture(((0, 1),))
        backend = Backend()
        infer = backend.infer
        def mutate(*args, **kwargs):
            arrays, metrics = infer(*args, **kwargs)
            Path(plan['jobs'][0]['sourcePath']).write_bytes(b'changed during infer')
            return arrays, metrics
        backend.infer = mutate
        with self.assertRaisesRegex(ValueError, 'Input hash drift'):
            world.runner(plan, self.output(), backend=backend)

    def test_cli_validation_and_import_never_load_gpu(self):
        self.fixture(((0,),))
        result = subprocess.run([sys.executable, '-B', str(Path(world.__file__)),
            '--frames-root', str(self.frames), '--output', str(self.output())], capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout)['status'], 'validated_no_inference')
        result = subprocess.run([sys.executable, '-B', '-c',
            'import sys; import world_allgame; assert "torch" not in sys.modules; assert "world_gpu" not in sys.modules'],
            cwd=Path(world.__file__).parent, capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_untested_eight_views_and_invalid_size_rejected(self):
        with self.assertRaises(ValueError):
            world.load_plan(self.frames, window_size=8)
        with self.assertRaises(ValueError):
            world.load_plan(self.frames, size=335)

    def test_nontrivial_sim3_exports_actual_common_coordinates(self):
        plan, _ = self.fixture()
        backend = Backend()
        original = backend.infer
        angle = .2
        rotation = np.array([[np.cos(angle), 0, -np.sin(angle)], [0, 1, 0],
                             [np.sin(angle), 0, np.cos(angle)]])
        scale, translation = 1.7, np.array([.8, -.3, 1.2])
        def changed_gauge(*args, **kwargs):
            arrays, metrics = original(*args, **kwargs)
            if arrays['rgb'][0, 0, 0, 0] != 0:
                arrays['depth_z'] *= scale
                arrays['camera_poses'][:, :3, :3] = rotation@arrays['camera_poses'][:, :3, :3]
                centers = arrays['camera_poses'][:, :3, 3]
                arrays['camera_poses'][:, :3, 3] = scale*centers@rotation.T+translation
            return arrays, metrics
        backend.infer = changed_gauge
        _, output, _ = self.run_plan(plan, backend=backend)
        forest = world.read_json(output/'forest.json')
        self.assertEqual(forest['components'], 1)
        self.assertTrue(forest['edges'][0]['accepted'])
        for node in forest['nodes'].values():
            canonical = world.read_arrays(node['canonical']['path'])
            images = world.read_arrays(node['artifact']['path'])['rgb']
            for i, value in enumerate(images[:, 0, 0, 0]):
                np.testing.assert_allclose(canonical['camera_poses'][i, :3, :3], np.eye(3), atol=1e-5)
                np.testing.assert_allclose(canonical['camera_poses'][i, :3, 3], [value*.2, 0, 0], atol=1e-5)
                yy, xx = np.indices((64, 80))
                np.testing.assert_allclose(canonical['depth_z'][i, ..., 0], 3.+.004*xx+.002*yy+value*.01, atol=1e-5)

    def test_smoke_resume_extends_same_full_plan(self):
        plan, _ = self.fixture(((0, 1), (2, 3), (4, 5), (6, 7)))
        _, output, _ = self.run_plan(plan, max_jobs=3)
        result, _, backend = self.run_plan(plan, output=output, resume=True)
        self.assertEqual(result['status'], 'completed')
        self.assertEqual(result['completed_jobs'], 4)
        self.assertEqual(len(backend.calls), 1)
        self.assertEqual(result['invocation_counts']['resumed_windows'], 3)

    def test_model_load_failure_stops_without_repeated_loads(self):
        plan, _ = self.fixture()
        backend = Backend()
        def fail_load():
            backend.loads += 1
            raise RuntimeError('checkpoint load rejected')
        backend.load = fail_load
        output = self.output()
        with self.assertRaisesRegex(RuntimeError, 'checkpoint load rejected'):
            world.runner(plan, output, backend=backend)
        self.assertEqual(backend.loads, 1)
        self.assertFalse(backend.calls)
        self.assertEqual(world.read_json(output/'status.json')['status'], 'stopped_resumable')

    def test_pixel_id_tampering_rejected_before_backend_load(self):
        plan, _ = self.fixture(((0, 1),))
        plan['windows'][0]['samples'][0]['content_key'] = 'false-pixel-id'
        backend = Backend()
        with self.assertRaisesRegex(ValueError, 'Pixel identity mismatch'):
            world.runner(plan, self.output(), backend=backend)
        self.assertEqual(backend.loads, 0)

    def test_process_lock_rejects_concurrent_gpu_orchestrators(self):
        plan, _ = self.fixture(((0,),))
        backend = Backend()
        with open('/tmp/kilo/world-allgame-gpu.lock', 'a') as lock:
            world.fcntl.flock(lock, world.fcntl.LOCK_EX | world.fcntl.LOCK_NB)
            with self.assertRaises(BlockingIOError):
                world.runner(plan, self.output(), backend=backend)
        self.assertEqual(backend.loads, 0)

    def test_verified_graph_joint_schedule_and_bad_evidence_rejection(self):
        plan, queue = self.fixture(((0, 1, 2), (3, 4, 5)))
        clips = []
        for i, job in enumerate(plan['jobs']):
            clips.append(dict(clip=f'{i:08x}', source_smk_sha256=job['expectedSHA256'], frames=[
                dict(frame=s['frame'], path=s['path'], sha256=s['png_sha256'],
                     decoded_frame_rgb_sha256=s['rgb_sha256']) for s in job['samples']]))
        self.dump(self.root/'extraction.json', dict(clips=clips))
        rng = np.random.default_rng(2)
        p = rng.uniform([0, 0], [80, 64], size=(40, 2))
        edge = dict(left='00000000', left_frame=0, left_png_sha256=queue[0]['samples'][0]['png_sha256'],
            right='00000001', right_frame=0, right_png_sha256=queue[1]['samples'][0]['png_sha256'],
            fit_inliers=30, pixels_left=p.tolist(), pixels_right=p.tolist(), H=np.eye(3).tolist(),
            left_feature_ids=list(range(40)), test_left_feature_ids=list(range(0, 40, 4)),
            test_good_hull_image_fraction=[.5, .5])
        graph_path = self.root/'image-overlap-graph.json'
        self.dump(graph_path, dict(edges=[edge]))
        plan = world.load_plan(self.frames, job_ids=['00000000', '00000001'], overlap_graph=graph_path)
        joint = [w for w in plan['windows'] if w['kind'] == 'joint_cross_clip']
        self.assertEqual(len(joint), 1)
        self.assertEqual(joint[0]['overlap_evidence']['kind'], 'verified_frame_overlap_graph')
        _, output, backend = self.run_plan(plan)
        self.assertIn([s['path'] for s in joint[0]['samples']], backend.calls)
        self.assertFalse(world.read_json(output/'forest.json')['edges'])
        edge['pixels_right'] = (p+20).tolist()
        self.dump(graph_path, dict(edges=[edge]))
        with self.assertRaisesRegex(ValueError, 'held-out gate failed'):
            world.load_plan(self.frames, overlap_graph=graph_path)

    def test_black_solid_nearuniform_rejected_but_textured_alias_accepted(self):
        for kind, image_id in [('solid', 0), ('solid', 80), ('nearuniform', 100), ('textured', 2)]:
            plan, _ = self.fixture(((image_id, image_id+1), (image_id, image_id+2)), image_kind=kind)
            joint = [w for w in plan['windows'] if w['kind'] == 'joint_cross_clip']
            if kind == 'textured':
                self.assertEqual(len(joint), 1)
            else:
                self.assertFalse(joint)
                self.assertTrue(plan['rejected_joint_aliases'])
            # Even a rejected overlap remains valid source/image provenance.
            sample = plan['jobs'][0]['samples'][0]
            self.assertEqual(len(sample['source_aliases']), 2)

    def test_textured_non_world_aliases_are_provenance_not_joint_evidence(self):
        plan, _ = self.fixture(((0, 1), (0, 2)), roles=['navigation_motion', 'unclassified'])
        self.assertFalse(any(w['kind'] == 'joint_cross_clip' for w in plan['windows']))
        self.assertTrue(plan['excluded_non_navigation_aliases'])
        self.assertEqual(len(plan['jobs'][0]['samples'][0]['source_aliases']), 2)
        result, _, backend = self.run_plan(plan)
        self.assertEqual(result['completed_jobs'], 2)
        self.assertEqual(len(backend.calls), 2)

    def test_third_clip_cached_shared_frame_materializes_endpoint_provenance(self):
        plan, queue = self.fixture(((10, 11), (20, 21), (30, 31)))
        ordered = sorted(queue, key=lambda q: q['source_id'])
        endpoints, owner = ordered[:2], ordered[2]
        entry_key = owner['samples'][0]['content_key']
        cache = world.read_jsonl(self.frames/'image-cache.jsonl')
        entry = next(e for e in cache if e['content_key'] == entry_key)
        for job in endpoints:
            alias = dict(source_id=job['source_id'], frame=9, pts_time='0.9', role=job['role'],
                         resourceHashes=job['resourceHashes'])
            entry['aliases'].append(alias)
            report = world.read_json(job['report'])
            report['frames'].append(dict(frame=9, pts_time='0.9', content_key=entry_key, rgb_sha256=entry['rgb_sha256']))
            self.dump(Path(job['report']), report)
        (self.frames/'image-cache.jsonl').write_bytes(b''.join(world.encoded(e) for e in cache))
        plan = world.load_plan(self.frames)
        joint = next(w for w in plan['windows'] if w['kind'] == 'joint_cross_clip' and
                     set(w['clip_ids']) == {j['source_id'] for j in endpoints})
        sample = next(s for s in joint['samples'] if s['content_key'] == entry_key)
        self.assertEqual(sample['source_id'], endpoints[0]['source_id'])
        self.assertEqual(sample['frame'], 9)
        self.assertEqual(sample['pts_time'], '0.9')
        self.assertEqual(sample['expectedSHA256'], endpoints[0]['source_id'])
        self.assertNotEqual(sample['source_id'], owner['source_id'])
        self.assertEqual(len(sample['source_aliases']), 3)
        report = world.read_json(endpoints[0]['report'])
        report['frames'][-1]['rgb_sha256'] = 'wrong-decoded-frame'
        self.dump(Path(endpoints[0]['report']), report)
        with self.assertRaisesRegex(ValueError, 'Alias decoded frame identity mismatch'):
            world.load_plan(self.frames)

    def test_repeated_source_frames_preserved_in_every_camera_export(self):
        plan, _ = self.fixture(((2, 2, 2),))
        result, output, _ = self.run_plan(plan)
        cameras = world.read_jsonl(output/'source-cameras.jsonl')
        self.assertEqual(len(cameras), 1)
        self.assertEqual({a['sourceVideoFrame'] for a in cameras[0]['aliases']}, {0, 1, 2})
        self.assertTrue(all(a['expectedSHA256'] == plan['jobs'][0]['source_id'] for a in cameras[0]['aliases']))
        node = next(iter(world.read_json(output/'forest.json')['nodes'].values()))
        for artifact in (node['artifact'], node['canonical']):
            arrays = world.read_arrays(artifact['path'])
            aliases = json.loads(arrays['source_aliases_json'][0])
            self.assertEqual({a['frame'] for a in aliases}, {0, 1, 2})
        self.assertIn('Selected unique image coverage only', result['coverage_scope'])
        self.assertEqual(world.read_json(output/'jobs.json')[0]['selected_views'], 1)

    def test_shared_aliases_bucketed_by_native_shape_before_anchor_selection(self):
        shapes = {0: (64, 80), 1: (48, 80), 2: (64, 80), 3: (48, 80)}
        plan, _ = self.fixture(((0, 1, 2, 3), (0, 1, 2, 3)), shapes=shapes)
        joint = [w for w in plan['windows'] if w['kind'] == 'joint_cross_clip']
        self.assertEqual(len(joint), 2)
        self.assertEqual({tuple(w['overlap_evidence']['native_wh']) for w in joint}, {(80, 64), (80, 48)})
        self.assertTrue(all(len({tuple(s['native_wh']) for s in w['samples']}) == 1 for w in plan['windows']))
        result, _, _ = self.run_plan(plan)
        self.assertEqual(result['completed_jobs'], 2)

    def test_max_jobs_verifies_loaded_plan_and_job_filter_changes_signature(self):
        plan, queue = self.fixture(((0, 1), (2, 3)))
        Path(plan['jobs'][1]['samples'][0]['path']).write_bytes(b'drift outside execution subset')
        backend = Backend()
        with self.assertRaisesRegex(ValueError, 'Input hash drift'):
            world.runner(plan, self.output(), max_jobs=1, backend=backend)
        self.assertEqual(backend.loads, 0)
        plan, queue = self.fixture(((0, 1), (2, 3)))
        _, output, _ = self.run_plan(plan, max_jobs=1)
        limited = world.load_plan(self.frames, job_ids=[queue[0]['source_id']])
        with self.assertRaisesRegex(ValueError, 'fingerprint changed'):
            world.runner(limited, output, resume=True, backend=Backend())

    @unittest.skipUnless((world.ROOT/'data/world-reconstruction/game-frames-20261024T101550Z-ce37b38c/image-cache.jsonl').is_file(),
                         'Actual allgame cache not present')
    def test_actual_full_black_cache_alias_never_schedules_joint(self):
        root = world.ROOT/'data/world-reconstruction/game-frames-20261024T101550Z-ce37b38c'
        cache = world.read_jsonl(root/'image-cache.jsonl')
        black = next(entry for entry in cache if entry['content_key'].startswith('978aa1bc'))
        stats = world.alias_texture(black['path'])
        self.assertEqual(stats['grayscale_std'], 0)
        self.assertFalse(stats['accepted'])
        plan = world.load_plan(root)
        self.assertIn(black['content_key'], plan['rejected_joint_aliases'])
        self.assertFalse(any(black['content_key'] in w.get('overlap_evidence', {}).get('image_ids', [])
                             for w in plan['windows'] if w['kind'] == 'joint_cross_clip'))


if __name__ == '__main__':
    unittest.main()

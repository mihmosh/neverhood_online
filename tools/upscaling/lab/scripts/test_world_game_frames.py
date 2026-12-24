"""Unit controls and independent audit of the completed native frame cache."""
import hashlib
import io
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import cv2
import numpy as np

import world_game_frames as frames

RUN = Path(os.environ.get('WORLD_GAME_FRAMES_RUN', str(frames.ROOT/'data/world-reconstruction/game-frames-20261024T101550Z-ce37b38c')))


class FrameControls(unittest.TestCase):
    def test_identity_includes_dimensions(self):
        a = np.arange(36, dtype=np.uint8).reshape(2, 6, 3)
        b = a.reshape(3, 4, 3)
        self.assertEqual(a.tobytes(), b.tobytes())
        self.assertNotEqual(frames.content_key(a), frames.content_key(b))

    def test_frame_reader_rejects_partial(self):
        self.assertEqual(frames.read_frame(io.BytesIO(b'abcdef'), 6), b'abcdef')
        self.assertIsNone(frames.read_frame(io.BytesIO(b''), 6))
        with self.assertRaisesRegex(ValueError, 'Partial'):
            frames.read_frame(io.BytesIO(b'abc'), 6)

    def test_uniform_sampling_bounded_endpoints(self):
        for role in ['navigation_motion', 'navigation_hold', 'cinematic', 'unclassified_archive_video']:
            for count in [1, 2, 3, 7, 40, 9000]:
                chosen = frames.representative_indices(count, role)
                self.assertIn(0, chosen)
                self.assertIn(count-1, chosen)
                self.assertLessEqual(len(chosen), 8)

    def test_exact_pixel_png_dedup_and_atomic_write(self):
        with tempfile.TemporaryDirectory(dir='/tmp/kilo') as temp:
            store = frames.Store(Path(temp), free_floor=0)
            rgb = np.random.default_rng(7).integers(0, 256, (17, 23, 3), dtype=np.uint8)
            first = store.image(rgb)
            size = store.bytes
            second = store.image(rgb.copy())
            self.assertEqual(first, second)
            self.assertEqual(store.bytes, size)
            loaded = cv2.cvtColor(cv2.imread(first['path']), cv2.COLOR_BGR2RGB)
            np.testing.assert_array_equal(rgb, loaded)
            self.assertEqual(len(list(Path(temp).rglob('*.png'))), 1)
            self.assertFalse(list(Path(temp).rglob('*.tmp-*')))

    def test_budget_prevents_write(self):
        with tempfile.TemporaryDirectory(dir='/tmp/kilo') as temp:
            root = Path(temp)
            store = frames.Store(root, limit=3, free_floor=0)
            with self.assertRaises(frames.DiskGuard):
                store.write(root/'blocked.bin', b'1234')
            self.assertFalse((root/'blocked.bin').exists())
            self.assertTrue(store.stop.is_set())

    def test_free_space_guard_prevents_write(self):
        with tempfile.TemporaryDirectory(dir='/tmp/kilo') as temp:
            root = Path(temp)
            store = frames.Store(root, free_floor=100)
            with patch.object(frames.shutil, 'disk_usage', return_value=type('Usage', (), {'free': 101})()):
                with self.assertRaises(frames.DiskGuard):
                    store.write(root/'blocked.bin', b'12')
            self.assertFalse((root/'blocked.bin').exists())

    def test_resume_skips_completed_decode(self):
        with tempfile.TemporaryDirectory(dir='/tmp/kilo') as temp:
            root = Path(temp)
            (root/'videos').mkdir()
            source = root/'original.smk'
            source.write_bytes(b'immutable-test-source')
            catalog = root/'catalog.json'
            catalog.write_text('{}')
            video = {'id': 'test', 'sourcePath': str(source), 'expectedSHA256': frames.sha(source)}
            (root/'input-snapshot.json').write_text(json.dumps({'catalog_path': str(catalog),
                'catalog_sha256': frames.sha(catalog), 'catalog': {'videos': [video]}}))
            (root/'videos/test.json').write_text(json.dumps({'status': 'decoded', 'selected': []}))
            with patch.object(frames, 'decode_video') as decode, patch.object(frames, 'finalize'):
                frames.run(root)
                decode.assert_not_called()

    def test_missing_source_is_per_video_failure(self):
        with tempfile.TemporaryDirectory(dir='/tmp/kilo') as temp:
            root = Path(temp)
            store = frames.Store(root, free_floor=0)
            v = {'id': 'missing', 'resourceHashes': ['00000001'], 'sourcePath': str(root/'absent.smk'),
                 'expectedSHA256': '0'*64, 'role': 'cinematic', 'geometryPolicy': 'separate',
                 'statePolicy': 'review', 'navigationReferences': [],
                 'header': {'codec': 'SMK2', 'storedWidth': 320, 'storedHeight': 240,
                            'headerFrames': 3, 'flags': 0}}
            report = frames.decode_video(v, store)
            self.assertEqual(report['status'], 'failed')
            self.assertIn('FileNotFoundError', report['error'])
            self.assertFalse(report['source_unchanged'])
            self.assertFalse(store.stop.is_set())


@unittest.skipUnless((RUN/'status.json').exists(), 'Actual completed cache not available')
class ActualCacheAudit(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.snapshot = json.loads((RUN/'input-snapshot.json').read_text())
        cls.videos = cls.snapshot['catalog']['videos']
        cls.reports = [json.loads((RUN/'videos'/(v['id']+'.json')).read_text()) for v in cls.videos]
        cls.cache = [json.loads(line) for line in (RUN/'image-cache.jsonl').read_text().splitlines()]
        cls.queue = [json.loads(line) for line in (RUN/'ready-queue.jsonl').read_text().splitlines()]

    def test_all_sources_and_frame_counts(self):
        self.assertEqual(len(self.reports), 550)
        self.assertEqual(sum(r['actual_frame_count'] for r in self.reports), 55270)
        self.assertEqual(frames.sha(self.snapshot['catalog_path']), self.snapshot['catalog_sha256'])
        for v, r in zip(self.videos, self.reports):
            self.assertEqual(r['status'], 'decoded')
            self.assertEqual(r['actual_frame_count'], len(r['frames']))
            self.assertEqual(r['actual_frame_count'], v['header']['headerFrames'])
            self.assertEqual(r['source_sha256_before'], r['source_sha256_after'])
            self.assertEqual(frames.sha(v['sourcePath']), v['expectedSHA256'])
            self.assertLessEqual(len(r['selected']), 8)
            self.assertTrue(all(f['pts_time'] is not None for f in r['frames']))

    def test_all_cache_png_pixels_and_hashes(self):
        self.assertEqual(len(self.cache), 2691)
        self.assertEqual(len({c['content_key'] for c in self.cache}), len(self.cache))
        for entry in self.cache:
            self.assertEqual(frames.sha(entry['path']), entry['png_sha256'])
            rgb = cv2.cvtColor(cv2.imread(entry['path']), cv2.COLOR_BGR2RGB)
            self.assertEqual(frames.content_key(rgb), entry['content_key'])
            self.assertEqual(hashlib.sha256(rgb.tobytes()).hexdigest(), entry['rgb_sha256'])
            self.assertEqual([rgb.shape[1], rgb.shape[0]], entry['native_wh'])

    def test_every_alias_matches_actual_frame_provenance(self):
        reports = {r['id']: r for r in self.reports}
        total = 0
        for entry in self.cache:
            for alias in entry['aliases']:
                r = reports[alias['source_id']]
                f = r['frames'][alias['frame']]
                self.assertEqual(f['content_key'], entry['content_key'])
                self.assertEqual(f['rgb_sha256'], entry['rgb_sha256'])
                self.assertEqual(f['pts_time'], alias['pts_time'])
                self.assertEqual(r['resourceHashes'], alias['resourceHashes'])
                total += 1
        self.assertEqual(total, 5247)

    def test_queue_preserves_roles_and_gpu_gate(self):
        self.assertEqual(len(self.queue), 550)
        self.assertEqual(sum(q['role'] == 'unclassified_archive_video' for q in self.queue), 40)
        by_id = {r['id']: r for r in self.reports}
        for q in self.queue:
            r = by_id[q['source_id']]
            self.assertEqual(q['execution_status'], 'blocked_parent_gpu_acceptance')
            self.assertEqual(q['samples'], r['selected'])
            self.assertEqual(q['candidate_engine_list_ids'], sorted({x['listId'] for x in r['navigationReferences']}))
            if q['role'] not in {'navigation_motion', 'navigation_hold'}:
                self.assertEqual(q['geometry_status'], 'review_separate_no_geometry_join')

    def test_disk_budget_and_all_unknown_contacts(self):
        total = sum(p.stat().st_size for p in RUN.rglob('*') if p.is_file())
        self.assertLess(total, 2*frames.GIB)
        pages = json.loads((RUN/'contacts.json').read_text())
        unknown = [tile for p in pages if p['role'] == 'unclassified_archive_video' for tile in p['tiles']]
        self.assertEqual(len(unknown), 40)
        self.assertEqual(len({u['source_id'] for u in unknown}), 40)
        self.assertEqual({p['role'] for p in pages}, {v['role'] for v in self.videos})


if __name__ == '__main__':
    cv2.setNumThreads(1)
    suite = unittest.defaultTestLoader.loadTestsFromModule(__import__(__name__))
    result = unittest.TextTestRunner(verbosity=2).run(suite)
    if (RUN/'status.json').exists():
        frames.Store(RUN).json(RUN/'test-results.json', {
            'tests_run': result.testsRun, 'failures': len(result.failures), 'errors': len(result.errors),
            'skipped': len(result.skipped), 'passed': result.wasSuccessful(),
            'test_script_sha256': frames.sha(__file__), 'extraction_script_sha256': frames.sha(frames.__file__),
            'audit_run': str(RUN), 'all_png_pixels_and_hashes_verified': result.wasSuccessful(),
            'all_sources_rehashed': result.wasSuccessful(), 'all_aliases_verified': result.wasSuccessful()})
    raise SystemExit(0 if result.wasSuccessful() else 1)

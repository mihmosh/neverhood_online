import hashlib
import json
import os
from pathlib import Path
import tempfile
import unittest

import cv2
import numpy as np

import world_game_overlap as w


class OverlapTests(unittest.TestCase):
    def setUp(self):
        cv2.setNumThreads(2)
        cv2.ocl.setUseOpenCL(False)

    def record(self, image, key='a'):
        return dict(content_key=key, native_wh=[image.shape[1], image.shape[0]],
                    appearance=w.appearance(image)[0])

    def features(self, image):
        kp, d = cv2.SIFT_create(nfeatures=600, contrastThreshold=.025).detectAndCompute(
            cv2.cvtColor(image, cv2.COLOR_BGR2GRAY), None)
        return np.array([k.pt for k in kp[:600]], np.float32).reshape(-1, 2), d[:600]

    def texture(self):
        rng = np.random.default_rng(42)
        image = np.full((240, 320, 3), 50, np.uint8)
        for _ in range(180):
            x, y = rng.integers([5, 5], [315, 235])
            color = tuple(int(c) for c in rng.integers(0, 256, 3))
            cv2.circle(image, (int(x), int(y)), int(rng.integers(2, 10)), color, -1)
        return image

    def test_uniform_alias_never_joins(self):
        for color in (0, 4, 80, 255):
            im = np.full((240, 320, 3), color, np.uint8)
            r = self.record(im)
            empty = (np.empty((0, 2), np.float32), np.empty((0, 128), np.float32))
            result = w.verify_pair(r, r, empty, empty)
            self.assertEqual(result['rejection'], 'uniform_or_black')

    def test_near_uniform_noise_rejected(self):
        rng = np.random.default_rng(7)
        image = rng.integers(98, 103, (240, 320, 3), dtype=np.uint8)
        self.assertEqual(w.appearance(image)[0]['rejection'], 'near_uniform')

    def test_geometric_translation_deterministic_native_coordinates(self):
        a = self.texture()
        b = cv2.warpAffine(a, np.float32([[1, 0, 12], [0, 1, 7]]), (320, 240))
        fa, fb = self.features(a), self.features(b)
        ra, rb = self.record(a, 'a'), self.record(b, 'b')
        result = w.verify_pair(ra, rb, fa, fb)
        self.assertEqual(result, w.verify_pair(ra, rb, fa, fb))
        self.assertEqual(result['status'], 'accepted_geometric_2d')
        self.assertGreaterEqual(result['models']['H']['inliers'], 20)
        for i in result['models']['H']['inlier_indices']:
            np.testing.assert_allclose(np.array(result['xy_b'][i])-result['xy_a'][i], [12, 7], atol=2)

    def test_nonblank_alias_2d_not_triangulation(self):
        im = self.texture()
        r, f = self.record(im), self.features(im)
        result = w.verify_pair(r, r, f, f)
        self.assertEqual(result['status'], 'accepted_exact_alias_2d')
        self.assertIs(result['triangulatable'], False)

    def test_localized_points_fail_spread(self):
        xy = np.array([[x, y] for x in range(10, 20) for y in range(10, 20)], np.float32)
        self.assertLess(w.spread(xy, [320, 240])['hull_coverage'], w.CONFIG['min_coverage'])

    def test_hash_pixel_and_dimension_validation(self):
        image = self.texture()
        with tempfile.TemporaryDirectory() as d:
            path = Path(d)/'test.png'
            cv2.imwrite(str(path), image)
            rgb = cv2.cvtColor(image, cv2.COLOR_BGR2RGB)
            r = dict(path=str(path), png_sha256=w.sha(path), native_wh=[320, 240],
                     rgb_sha256=hashlib.sha256(rgb.tobytes()).hexdigest(), content_key=w.pixel_key(rgb))
            np.testing.assert_array_equal(w.verified_image(r), image)
            for field in ('png_sha256', 'rgb_sha256', 'content_key'):
                bad = dict(r, **{field: 'bad'})
                with self.assertRaises(ValueError):
                    w.verified_image(bad)
            self.assertNotEqual(w.pixel_key(rgb), w.pixel_key(rgb.reshape(320, 240, 3)))

    def test_role_separation_candidates_determinism_cap(self):
        images, jobs, sigs = {}, [], {}
        for i in range(12):
            key, sid = str(i).zfill(3), 'source'+str(i)
            images[key] = dict(aliases=[dict(source_id=sid, role='navigation_hold')],
                               appearance=dict(rejection=None))
            sigs[key] = np.array([i, i % 3], np.float32)
            jobs.append(dict(source_id=sid, role='navigation_hold', samples=[dict(frame=0, content_key=key)]))
        images['000']['aliases'].append(dict(source_id='cinematic', role='cinematic'))
        cfg = dict(w.CONFIG, max_pairs=9)
        groups = {'list': [j['source_id'] for j in jobs]}
        a = w.candidates(images, jobs, groups, sigs, cfg)
        b = w.candidates(dict(reversed(list(images.items()))), list(reversed(jobs)), groups, sigs, cfg)
        self.assertEqual(a, b)
        self.assertEqual(sum(r['selected'] for r in a), 9)
        self.assertTrue(any(not r['selected'] for r in a))
        self.assertFalse(any(r['a'] == r['b'] for r in a))
        self.assertFalse(w.eligible('cinematic'))
        self.assertFalse(w.eligible('story-recordings'))
        self.assertEqual(len(images['000']['aliases']), 2)

    def test_components_do_not_force_list_or_state_joins(self):
        self.assertEqual(w.components(['a', 'b', 'c', 'd'], [('a', 'b')]),
                         [['a', 'b'], ['c'], ['d']])

    def test_representatives_native_end_mid_end(self):
        self.assertEqual(w.representatives([dict(frame=i, content_key=str(i)) for i in range(8)]),
                         ['0', '3', '7'])


@unittest.skipUnless(os.environ.get('GAME_OVERLAP_OUTPUT'), 'Set GAME_OVERLAP_OUTPUT for full-run audit')
class FullRunAudit(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.output = Path(os.environ['GAME_OVERLAP_OUTPUT'])
        cls.manifest = json.loads((cls.output/'run.json').read_text())
        cls.images = {r['content_key']: r for r in w.lines(cls.output/'images.jsonl')}
        cls.jobs = w.lines(cls.output/'jobs.jsonl')
        cls.pairs = w.lines(cls.output/'candidate-pairs.jsonl')

    def test_all_artifact_and_input_hashes(self):
        hashes = json.loads((self.output/'artifact-hashes.json').read_text())
        for name, digest in hashes.items():
            self.assertEqual(w.sha(self.output/name), digest, name)
        for name, digest in self.manifest['inputs'].items():
            self.assertEqual(w.sha(name), digest, name)

    def test_all_source_roles_aliases_and_components(self):
        self.assertEqual(len(self.jobs), 550)
        nav = {j['source_id'] for j in self.jobs if w.eligible(j['role'])}
        self.assertEqual(len(nav), 432)
        self.assertEqual(sum(j['status'] == 'excluded_world_non_navigation' for j in self.jobs), 118)
        graph = json.loads((self.output/'graph.json').read_text())
        self.assertEqual(sorted(x for c in graph['components'] for x in c), sorted(nav))
        self.assertGreater(len(graph['components']), 1)
        for edge in w.lines(self.output/'source-edges.jsonl'):
            self.assertIn(edge['source_a'], nav)
            self.assertIn(edge['source_b'], nav)
            self.assertEqual(edge['state'], 'unresolved')
            self.assertIs(edge['pose_proven'], False)
        cache = next(Path(p).parent for p in self.manifest['inputs'] if p.endswith('image-cache.jsonl'))
        raw = {r['content_key']: r for r in w.lines(cache/'image-cache.jsonl')}
        represented = set()
        for key, r in self.images.items():
            self.assertEqual(r['aliases'], raw[key]['aliases'])
            represented.update(a['source_id'] for a in r['aliases'] if w.eligible(a['role']))
        self.assertEqual(represented, nav)

    def test_feature_bounds_and_exact_deterministic_candidate_replay(self):
        signatures = {}
        for key, record in self.images.items():
            with np.load(record['feature_path'], allow_pickle=False) as a:
                self.assertLessEqual(len(a['xy']), 600)
                self.assertEqual(a['descriptors'].shape, (len(a['xy']), 128))
                self.assertTrue((a['xy'] >= 0).all())
                self.assertTrue((a['xy'] < record['native_wh']).all())
                signatures[key] = a['appearance']
        group_path = next(p for p in self.manifest['inputs'] if p.endswith('navigation-candidate-groups.json'))
        groups = json.loads(Path(group_path).read_text())['groups']
        # jobs.jsonl intentionally uses the same source IDs/sample keys as the immutable queue.
        replay = w.candidates(self.images, list(reversed(self.jobs)), groups, signatures)
        self.assertEqual(self.pairs, replay)
        self.assertEqual(sum(p['selected'] for p in replay), 15000)

    def test_all_pair_accounting_and_geometric_evidence(self):
        counts = w.Counter()
        pair_ids = {(p['a'], p['b']): p for p in self.pairs}
        seen = set()
        for r in w.lines(self.output/'pair-results.jsonl'):
            key = r['a'], r['b']
            self.assertNotIn(key, seen)
            seen.add(key)
            self.assertIn(key, pair_ids)
            counts[r['status']+':'+str(r['rejection'])] += 1
            if r['status'].startswith('accepted'):
                self.assertFalse(self.images[r['a']]['appearance']['rejection'])
                self.assertFalse(self.images[r['b']]['appearance']['rejection'])
            if r['status'] == 'accepted_geometric_2d':
                self.assertNotEqual(r['a'], r['b'])
                self.assertTrue(r['accepted_models'])
                for name in r['accepted_models']:
                    model = r['models'][name]
                    self.assertGreaterEqual(model['inliers'], 20)
                    self.assertGreaterEqual(model['inlier_ratio'], w.CONFIG['min_inlier_ratio'])
                    for side in ('a', 'b'):
                        self.assertGreaterEqual(model['spread_'+side]['hull_coverage'], w.CONFIG['min_coverage'])
                        self.assertGreaterEqual(model['spread_'+side]['grid_cells'], w.CONFIG['min_grid_cells'])
                    self.assertTrue(all(0 <= i < len(r['matches']) for i in model['inlier_indices']))
            if r['status'] == 'accepted_exact_alias_2d':
                self.assertEqual(r['a'], r['b'])
                self.assertIs(r['triangulatable'], False)
        self.assertEqual(seen, set(pair_ids))
        summary = json.loads((self.output/'summary.json').read_text())
        self.assertEqual(dict(counts), summary['result_counts'])
        self.assertLess(summary['peak_rss_mib'], 1024)

    def test_real_pair_geometric_determinism_replay(self):
        cv2.setNumThreads(2)
        cv2.ocl.setUseOpenCL(False)
        rows = w.lines(self.output/'pair-results.jsonl')
        chosen = [r for r in rows if r['status'].startswith('accepted')][::127][:48]
        chosen += [r for r in rows if r['status'] == 'rejected'][::499][:16]
        for expected in chosen:
            a, b = expected['a'], expected['b']
            arrays = []
            for key in (a, b):
                with np.load(self.images[key]['feature_path'], allow_pickle=False) as f:
                    arrays.append((f['xy'], f['descriptors']))
            result = w.verify_pair(self.images[a], self.images[b], *arrays)
            # JSON normalizes the tuple match indices written by the matcher.
            self.assertEqual(json.loads(json.dumps(result)), {k: expected[k] for k in result})


if __name__ == '__main__':
    unittest.main()

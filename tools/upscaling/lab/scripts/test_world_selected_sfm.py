"""Independent audits of the selected34 native-pixel SfM artifact."""
import itertools
from contextlib import closing
import json
import os
from pathlib import Path
import sqlite3
import unittest

import numpy as np
import pycolmap

from world_selected_sfm import DATA, FINGERPRINT, PROJECT, SELECTED, rgb_digest
from world_sparse import sha256


class SelectedSfMAudit(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        if 'SELECTED_SFM_OUTPUT' not in os.environ:
            raise unittest.SkipTest('Set SELECTED_SFM_OUTPUT to audit an actual selected34 run')
        cls.out = Path(os.environ['SELECTED_SFM_OUTPUT'])
        cls.snapshot = json.loads((cls.out / 'source-snapshot.json').read_text())
        cls.report = json.loads((cls.out / 'report.json').read_text())

    def test_exact_scope_native_coverage_and_hashes(self):
        s = self.snapshot
        self.assertEqual(s['selectedVideos'], SELECTED)
        self.assertEqual(s['scopeFingerprint'], FINGERPRINT)
        self.assertEqual(len(s['observations']), 272)
        for video in SELECTED:
            rows = [r for r in s['observations'] if r['videoId'] == video]
            self.assertGreaterEqual(len(rows), 8)
            self.assertEqual(len({r['frame'] for r in rows}), len(rows))
        observed = []
        keys = []
        for image in s['uniqueImages']:
            digest, shape = rgb_digest(self.out / 'images' / image['file'])
            self.assertEqual(digest, image['rgbSHA256'])
            self.assertEqual(shape, [240, 320, 3])
            keys.append((digest, tuple(shape)))
            for a in image['aliases']:
                self.assertEqual(sha256(Path(a['path'])), a['pngSHA256'])
                self.assertEqual(rgb_digest(Path(a['path']))[0], digest)
                observed.append((a['videoId'], a['frame']))
        self.assertEqual(len(keys), len(set(keys)))
        self.assertCountEqual(observed, [(r['videoId'], r['frame']) for r in s['observations']])

    def test_project_and_all_inputs_unchanged(self):
        self.assertEqual(sha256(PROJECT), self.snapshot['projectSHA256'])
        project = json.loads(PROJECT.read_text())
        self.assertEqual(project['revision'], 1)
        self.assertEqual(project['anchors'], [])
        for path, expected in self.snapshot['inputSHA256'].items():
            self.assertEqual(sha256(Path(path)), expected, path)
        self.assertTrue(self.report['source_inputs_unchanged'])

    def test_proper_poses_and_single_shared_focal(self):
        self.assertTrue(self.report['components'], 'Actual reconstruction required')
        for component in self.report['components']:
            folder = self.out / component['path']
            cameras = json.loads((folder / 'cameras.json').read_text())['cameras']
            Ks = []
            self.assertEqual(len({c['camera_id'] for c in cameras}), 1)
            for c in cameras:
                R, t, K = np.array(c['R']), np.array(c['t']), np.array(c['K'])
                np.testing.assert_allclose(R @ R.T, np.eye(3), atol=1e-8)
                self.assertAlmostEqual(np.linalg.det(R), 1., places=8)
                np.testing.assert_allclose(-R.T @ t, c['center'], atol=1e-8)
                self.assertTrue(np.isfinite(K).all())
                self.assertGreater(K[0, 0], 0)
                np.testing.assert_allclose(K, [[K[0, 0], 0, 160], [0, K[0, 0], 120], [0, 0, 1]])
                self.assertTrue(c['sourcealiases'])
                Ks.append(K)
            for K in Ks[1:]:
                np.testing.assert_array_equal(K, Ks[0])
            rec = pycolmap.Reconstruction(folder / 'model')
            self.assertEqual(len(rec.reg_image_ids()), len(cameras))
            self.assertTrue((folder / 'raw-mapper-model/points3D.bin').is_file())

    def test_every_point_native_reprojection_depth_parallax_and_track(self):
        provenance = {r['file']: r for r in self.snapshot['uniqueImages']}
        for component in self.report['components']:
            folder = self.out / component['path']
            cameras = {c['image']: c for c in json.loads((folder / 'cameras.json').read_text())['cameras']}
            rec = pycolmap.Reconstruction(folder / 'model')
            points = json.loads((folder / 'points.json').read_text())
            self.assertGreater(len(points), 0)
            residuals, angles, cross = [], [], 0
            used_observations = set()
            for point in points:
                X = np.array(point['xyz'])
                np.testing.assert_array_equal(X, rec.points3D[point['id']].xyz)
                obs = point['observations']
                self.assertGreaterEqual(len(obs), 2)
                self.assertEqual(len({o['image'] for o in obs}), len(obs))
                rays, videos = [], set()
                for o in obs:
                    identity = (o['image'], o['keypoint'])
                    self.assertNotIn(identity, used_observations)
                    used_observations.add(identity)
                    c = cameras[o['image']]
                    image = rec.images[c['image_id']]
                    np.testing.assert_array_equal(o['xy'], image.points2D[o['keypoint']].xy)
                    self.assertEqual(image.points2D[o['keypoint']].point3D_id, point['id'])
                    q = np.array(c['R']) @ X + np.array(c['t'])
                    self.assertGreater(q[2], 0)
                    uv = np.array(c['K']) @ q
                    err = float(np.linalg.norm(uv[:2] / uv[2] - o['xy']))
                    self.assertLessEqual(err, 3. + 1e-9)
                    self.assertAlmostEqual(err, o['error_px'], places=7)
                    self.assertAlmostEqual(float(q[2]), o['depth'], places=7)
                    residuals.append(err)
                    ray = X - np.array(c['center'])
                    rays.append(ray / np.linalg.norm(ray))
                    videos.update(a['videoId'] for a in provenance[o['image']]['aliases'])
                angle = max(float(np.degrees(np.arccos(np.clip(a @ b, -1, 1))))
                            for a, b in itertools.combinations(rays, 2))
                self.assertGreaterEqual(angle, 1. - 1e-8)
                self.assertAlmostEqual(angle, point['max_parallax_deg'], places=6)
                angles.append(angle)
                cross += len(videos) > 1
            self.assertEqual(cross, component['cross_video_tracks'])
            self.assertEqual(len(points), component['accepted_points'])
            self.assertAlmostEqual(float(np.median(residuals)), component['reprojection_px']['median'], places=7)
            self.assertAlmostEqual(float(np.median(angles)), component['max_track_parallax_deg']['median'], places=6)

    def test_explicit_video_coverage(self):
        rows = self.report['coverage']
        self.assertEqual([r['videoId'] for r in rows], SELECTED)
        expected = {v: set() for v in SELECTED}
        for component in self.report['components']:
            cameras = json.loads((self.out / component['path'] / 'cameras.json').read_text())['cameras']
            for c in cameras:
                for a in c['sourcealiases']:
                    expected[a['videoId']].add((component['id'], c['image'], a['frame']))
        for row in rows:
            actual = {(c['component'], c['image'], c['frame']) for c in row['registered_cameras']}
            self.assertEqual(actual, expected[row['videoId']])
            self.assertEqual(row['status'], 'registered' if actual else 'unregistered')
            if not actual:
                self.assertTrue(row['reason'])

    def test_native_feature_cycles_recomputable(self):
        graph = json.loads((self.out / 'native-feature-graph.json').read_text())
        edges = {tuple(e['image_ids']): e['matches'] for e in graph['edges']}
        closed, candidates = 0, 0
        for row in graph['feature_cycles']:
            a, b, c = row['images']
            ab, ac, bc = (dict(edges[p]) for p in ((a, b), (a, c), (b, c)))
            paths = [(i, j, bc[j]) for i, j in ab.items() if j in bc]
            n = sum(ac.get(i) == k for i, j, k in paths)
            self.assertEqual(len(paths), row['candidate_paths'])
            self.assertEqual(n, row['closed_feature_cycles'])
            candidates += len(paths)
            closed += n
        self.assertEqual(closed, graph['closed_feature_cycles'])
        self.assertEqual(candidates, graph['candidate_paths'])
        # Read-only sqlite avoids pycolmap bookkeeping writes to archived database.
        with closing(sqlite3.connect(f'file:{self.out / "database.db"}?mode=ro', uri=True)) as db:
            self.assertEqual(db.execute('SELECT COUNT(*) FROM images').fetchone()[0], len(self.snapshot['uniqueImages']))
            self.assertEqual(db.execute('SELECT COUNT(*) FROM cameras').fetchone()[0], 1)


if __name__ == '__main__':
    unittest.main()

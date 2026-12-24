import unittest
import json
import os
import sqlite3
from pathlib import Path
from types import SimpleNamespace
import pycolmap
import numpy as np
from world_sparse import checked_points, split_samples, stats


class SparseTests(unittest.TestCase):
    def test_holdout(self):
        samples = [{'sourceFrame': i} for i in range(27) if i not in (7, 19)]
        train, held = split_samples(samples)
        self.assertEqual([s['sourceFrame'] for s in held], [11, 12, 13, 14, 15])
        self.assertEqual(len(train), 20)
        self.assertFalse(set(s['sourceFrame'] for s in train) & set(range(11, 16)))

    def test_missing_holdout_rejected(self):
        with self.assertRaises(ValueError):
            split_samples([{'sourceFrame': 11}])

    def test_error_statistics(self):
        self.assertEqual(stats([])['median'], None)
        self.assertEqual(stats([1, 2, 3])['median'], 2.)
        self.assertAlmostEqual(stats([3, 4])['rmse'], np.sqrt(12.5))

    def test_geometry_checks(self):
        K = np.array([[200., 0, 160], [0, 200., 120], [0, 0, 1]])
        poses = [pycolmap.Rigid3d(), pycolmap.Rigid3d(pycolmap.Rotation3d(), np.array([-1., 0, 0]))]
        points = {}
        images = {}
        xyzs = [[0., 0, 5], [0., 0, -5], [0., 0, 1000], [0., 0, 5]]
        for i, pose in enumerate(poses):
            observations = []
            for j, xyz in enumerate(xyzs):
                q = K @ (pose * np.array(xyz))
                xy = q[:2]/q[2]
                if j == 3:
                    xy = xy + 10
                observations.append(SimpleNamespace(xy=xy))
            images[i] = SimpleNamespace(cam_from_world=lambda p=pose: p,
                                         camera_id=0, points2D=observations,
                                         projection_center=lambda p=pose: -p.rotation.matrix().T @ p.translation,
                                         name=str(i))
        for j, xyz in enumerate(xyzs):
            points[j] = SimpleNamespace(xyz=np.array(xyz), color=np.array([1, 2, 3]),
                track=SimpleNamespace(elements=[SimpleNamespace(image_id=i, point2D_idx=j) for i in range(2)]))
        rec = SimpleNamespace(points3D=points, images=images,
                              cameras={0: SimpleNamespace(calibration_matrix=lambda: K)})
        accepted, metrics = checked_points(rec)
        self.assertEqual(len(accepted), 1)
        self.assertEqual(metrics['rejected'], {'cheirality': 1, 'error': 1, 'parallax': 1})
        self.assertLess(metrics['reprojection_px']['max'], 1e-10)

    @unittest.skipUnless(os.environ.get('WORLD_SPARSE_RUN'), 'Set WORLD_SPARSE_RUN to audit artifacts')
    def test_completed_artifacts(self):
        root = Path(os.environ['WORLD_SPARSE_RUN'])
        report = json.loads((root/'report.json').read_text())
        self.assertTrue(report['post_run_inputs_unchanged'])
        self.assertEqual(len(report['verified_inputs']), 28)
        for row in report['runs']:
            self.assertEqual(row['status'], 'completed')
            folder = root/f"focal-{row['focal_px']}"
            points = json.loads((folder/'points.json').read_text())
            cams = json.loads((folder/'cameras.json').read_text())['cameras']
            held = json.loads((folder/'heldout.json').read_text())
            byid = {p['id']: np.array(p['xyz']) for p in points}
            byname = {c['image']: c for c in cams}
            self.assertEqual(len(cams), 25)
            self.assertEqual(len(held), 5)
            with sqlite3.connect((root/'train.db').resolve().as_uri()+'?mode=ro&immutable=1', uri=True) as db:
                names = {row[0] for row in db.execute('SELECT name FROM images')}
            self.assertTrue(names.isdisjoint(h['file'] for h in held))
            for c in cams:
                self.assertEqual(c['K'][0][0], row['focal_px'])
                self.assertAlmostEqual(np.linalg.det(c['R']), 1.)
            for p in points:
                self.assertGreaterEqual(p['max_parallax_deg'], 1.)
                for o in p['observations']:
                    self.assertIn(o['image'], names)
                    self.assertGreater(o['depth'], 0.)
                    self.assertLessEqual(o['error_px'], 3.)
            for h in held:
                c = byname[h['file']]
                fit, test = set(), set()
                errs = []
                for o in h['correspondences']:
                    (fit if o['split'] == 'fit' else test).add(o['point_id'])
                    q = np.array(c['K']) @ (np.array(c['R']) @ byid[o['point_id']] + c['t'])
                    e = np.linalg.norm(q[:2]/q[2]-o['xy'])
                    self.assertAlmostEqual(e, o['error_px'], places=6)
                    if o['split'] == 'test':
                        errs.append(e)
                self.assertFalse(fit & test)
                self.assertEqual(len(errs), h['test_count'])
                self.assertAlmostEqual(stats(errs)['rmse'], h['test_reprojection_px']['rmse'])
            self.assertTrue((folder/'points.ply').stat().st_size > 1000)
            self.assertNotIn('src="https:', (folder/'viewer.html').read_text())


if __name__ == '__main__':
    unittest.main()

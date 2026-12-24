"""Independently audit exported sparse geometry with WORLD_SPARSE_RUN."""
import itertools
import json
import math
import os
from pathlib import Path
import unittest

import numpy as np


class ExportedGeometryAudit(unittest.TestCase):
    @unittest.skipUnless(os.environ.get('WORLD_SPARSE_RUN'), 'Set WORLD_SPARSE_RUN')
    def test_recompute_training_geometry_and_ply(self):
        root = Path(os.environ['WORLD_SPARSE_RUN'])
        folders = sorted(root.glob('focal-*'))
        self.assertTrue(folders)
        for folder in folders:
            with self.subTest(focal=folder.name):
                points = json.loads((folder / 'points.json').read_text())
                cameras = json.loads((folder / 'cameras.json').read_text())['cameras']
                by_name = {c['image']: c for c in cameras}
                self.assertTrue(points)
                for point in points:
                    xyz = np.asarray(point['xyz'], dtype=float)
                    rays = []
                    self.assertTrue(np.isfinite(xyz).all())
                    for observation in point['observations']:
                        camera = by_name[observation['image']]
                        R = np.asarray(camera['R'])
                        t = np.asarray(camera['t'])
                        K = np.asarray(camera['K'])
                        center = -R.T @ t
                        np.testing.assert_allclose(center, camera['center'], atol=1e-8)
                        np.testing.assert_allclose(R.T @ R, np.eye(3), atol=1e-8)
                        self.assertAlmostEqual(float(np.linalg.det(R)), 1., places=7)
                        local = R @ xyz + t
                        self.assertGreater(local[2], 0.)
                        self.assertAlmostEqual(float(local[2]), observation['depth'], places=7)
                        projected = K @ local
                        error = np.linalg.norm(projected[:2] / projected[2] - observation['xy'])
                        self.assertAlmostEqual(float(error), observation['error_px'], places=7)
                        self.assertLessEqual(error, 3. + 1e-8)
                        ray = xyz - center
                        rays.append(ray / np.linalg.norm(ray))
                    self.assertGreaterEqual(len(rays), 2)
                    angle = max(math.degrees(math.acos(float(np.clip(a @ b, -1., 1.))))
                                for a, b in itertools.combinations(rays, 2))
                    self.assertGreaterEqual(angle, 1. - 1e-8)
                    self.assertAlmostEqual(angle, point['max_parallax_deg'], places=6)

                lines = (folder / 'points.ply').read_text().splitlines()
                self.assertIn('format ascii 1.0', lines)
                self.assertIn(f'element vertex {len(points)}', lines)
                vertices = lines[lines.index('end_header') + 1:]
                self.assertEqual(len(vertices), len(points))
                for line, point in zip(vertices, points):
                    values = [float(value) for value in line.split()]
                    self.assertEqual(len(values), 6)
                    np.testing.assert_allclose(values[:3], point['xyz'], rtol=0., atol=1e-10)
                    self.assertEqual(values[3:], point['rgb'])
                    self.assertTrue(all(0 <= c <= 255 and c == int(c) for c in values[3:]))


if __name__ == '__main__':
    unittest.main()

import json
import os
from pathlib import Path
import unittest

import numpy as np

from world_mvs import consistent, grid_mesh, sha256, synthetic_control, train_cameras


class SurfaceTests(unittest.TestCase):
    @unittest.skipUnless(os.environ.get('MVS_RUN'), 'Set MVS_RUN to audit a completed output')
    def test_completed_artifact(self):
        output = Path(os.environ['MVS_RUN'])
        report = json.loads((output / 'report.json').read_text())
        self.assertEqual(report['status'], 'partial_surface_internal_checks_only')
        for row in report['inputs']:
            self.assertEqual(sha256(row['path']), row['sha256'])
            if 'sourceFrame' in row:
                self.assertFalse(11 <= row['sourceFrame'] <= 15)
        for row in report['artifacts']:
            self.assertEqual(sha256(output / row['file']), row['sha256'])
        total_vertices, total_faces = 0, 0
        for view in report['views']:
            with np.load(output / (view['image'][:-4] + '-depth.npz')) as data:
                valid = data['supported']
                self.assertTrue(np.all(data['other_view_count'][valid] >= 2))
                self.assertTrue(np.all(data['photometric_valid'][valid]))
                self.assertTrue(np.isnan(data['supported_depth'][~valid]).all())
                self.assertEqual(int(valid.sum()), view['supported_pixels'])
                camera = {key: data[key] for key in ('K', 'R', 't')}
                vertices, _, faces = grid_mesh(camera, data['depth'], valid,
                                              np.zeros((*valid.shape, 3), np.uint8))
                self.assertTrue(np.isfinite(vertices).all())
                self.assertEqual(len(vertices), view['vertices'])
                self.assertEqual(len(faces), view['triangles'])
                total_vertices += len(vertices)
                total_faces += len(faces)
        obj = (output / 'surface.obj').read_text().splitlines()
        self.assertEqual(sum(line.startswith('v ') for line in obj), total_vertices)
        self.assertEqual(sum(line.startswith('f ') for line in obj), total_faces)
        for line in obj:
            if line.startswith('f '):
                face = list(map(int, line.split()[1:]))
                self.assertEqual(len(set(face)), 3)
                self.assertTrue(all(1 <= i <= total_vertices for i in face))
        self.assertEqual(total_vertices, report['vertices'])
        self.assertEqual(total_faces, report['triangles'])

    def test_known_plane_and_textureless_negative(self):
        report = synthetic_control()
        self.assertTrue(report['passed'], report)

    def test_manifest_not_filename_controls_holdout(self):
        cameras = [dict(image='frame-001.png', role='train'), dict(image='frame-014.png', role='train')]
        manifest = dict(samples=[dict(file='frame-001.png', sourceFrame=11), dict(file='frame-014.png', sourceFrame=22)])
        self.assertEqual([c['image'] for c in train_cameras(cameras, manifest)], ['frame-014.png'])

    def test_holes_and_depth_steps_do_not_create_faces(self):
        camera = dict(K=np.diag([100., 100., 1.]), R=np.eye(3), t=np.zeros(3))
        depth = np.ones((4, 4), np.float32)
        rgb = np.zeros((4, 4, 3), np.uint8)
        valid = np.ones((4, 4), bool)
        self.assertEqual(len(grid_mesh(camera, depth, valid, rgb)[2]), 18)
        valid[:] = False
        self.assertEqual(len(grid_mesh(camera, depth, valid, rgb)[2]), 0)
        valid[:] = True
        depth[:, 2:] = 2
        self.assertEqual(len(grid_mesh(camera, depth, valid, rgb)[2]), 12)

    def test_inconsistent_or_zero_baseline_rejected(self):
        camera = dict(K=np.diag([20., 20., 1.]), R=np.eye(3), t=np.zeros(3))
        result = dict(depth=np.full((32, 32), 4., np.float32), photometric_valid=np.ones((32, 32), bool))
        mask, _, _, _ = consistent(camera, [camera, camera], result, [result, result])
        self.assertFalse(mask.any())
        source = dict(camera, t=np.array([-.4, 0, 0]))
        other = dict(result, depth=np.full((32, 32), 10., np.float32))
        mask, _, _, _ = consistent(camera, [source, source], result, [other, other])
        self.assertFalse(mask.any())
        mask, counts, _, _ = consistent(camera, [source], result, [result])
        self.assertGreater(int(counts.sum()), 0)
        self.assertFalse(mask.any())


if __name__ == '__main__':
    unittest.main()

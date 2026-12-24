import base64
import json
from pathlib import Path
import tempfile
import unittest

import numpy as np

from world_flight_viewer import export_viewer, overview_camera, update_index


class FlightExportTests(unittest.TestCase):
    def test_overview_faces_broad_plane_and_fits_geometry_without_mutation(self):
        x, z = np.meshgrid(np.linspace(-5, 5, 20), np.linspace(-2, 2, 12))
        points = np.column_stack((x.ravel(), np.zeros(x.size), z.ravel()))
        original = points.copy()
        K = np.array([[190., 0, 160], [0, 190., 120], [0, 0, 1]])
        pose = overview_camera(points, np.median(points, axis=0), np.eye(4), K, [320, 240])
        local = (points-pose[:3, 3])@pose[:3, :3]
        projected = local@K.T
        pixels = projected[:, :2]/projected[:, 2:]
        np.testing.assert_allclose(pose[:3, :3].T@pose[:3, :3], np.eye(3), atol=1e-10)
        self.assertAlmostEqual(np.linalg.det(pose[:3, :3]), 1.)
        self.assertTrue((local[:, 2] > 0).all())
        self.assertTrue(((pixels >= 0)&(pixels < [320, 240])).all())
        self.assertAlmostEqual(abs(pose[1, 2]), 1.)
        np.testing.assert_array_equal(points, original)

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.output = Path(self.temp.name)
        # Nonidentity rotation and large world offset catch accidental reference-axis exports.
        self.pose = np.array([[0., 0., 1., 1e9], [0., 1., 0., -2e9],
                              [-1., 0., 0., 3e9], [0., 0., 0., 1.]])
        self.vertices = np.array([[1e9+5, -2e9-1, 3e9+1],
                                  [1e9+5, -2e9+1, 3e9+1],
                                  [1e9+5, -2e9, 3e9-1]])
        self.K = [[372.17791748046875, .25, 117.67064666748047],
                  [0, 494.1195068359375, 83.69895935058594], [0, 0, 1]]
        self.sample = dict(sourceFrame=1000, sourceClipHash='2028a041', sourceVideoFrame=0)
        self.cameras = dict(processed_wh=[224, 168], cameras=[
            dict(sample=self.sample, cam2world=self.pose.tolist(), intrinsics=self.K)])
        np.savez(self.output/'mesh.npz', vertices=self.vertices,
                 colors=np.array([[255, 128, 3]]*3, np.uint8), faces=np.array([[0, 1, 2]]))
        (self.output/'cameras.json').write_text(json.dumps(self.cameras))

    def payload(self):
        text = (self.output/'viewer.html').read_text()
        return json.loads(text.split('const data=', 1)[1].split(';\n', 1)[0])

    def test_world_rebase_preserves_camera_projection_and_exact_pose(self):
        export_viewer(self.output)
        data = self.payload()
        self.assertEqual(data['cameras'][0]['cam2world'], self.pose.tolist())
        self.assertEqual(data['cameras'][0]['intrinsics'], self.K)
        relative = np.frombuffer(base64.b64decode(data['vertices']), dtype='<f4').reshape(-1, 3)
        np.testing.assert_array_equal(relative+data['center'], self.vertices)
        # CPU world-to-camera equals the GPU-centered formula, including translation.
        expected = (self.vertices-self.pose[:3, 3]) @ self.pose[:3, :3]
        gpu = (relative-(self.pose[:3, 3]-data['center'])) @ self.pose[:3, :3]
        np.testing.assert_array_equal(gpu, expected)
        self.assertNotIn('viewer-orbit.html', (self.output/'viewer.html').read_text())

    def test_original_viewer_preserved_once_and_index_warning_untouched(self):
        (self.output/'viewer.html').write_text('original orbit bytes')
        (self.output/'index.html').write_text('<p>PARTIAL / INCOHERENT</p><h2>Actual 3D Mesh</h2><a>Open interactive surface viewer</a>')
        export_viewer(self.output)
        export_viewer(self.output)
        self.assertEqual((self.output/'viewer-orbit.html').read_text(), 'original orbit bytes')
        update_index(self.output)
        update_index(self.output)
        index = (self.output/'index.html').read_text()
        self.assertIn('PARTIAL / INCOHERENT', index)
        self.assertEqual(index.count('data-flight-controls'), 1)

    def test_raw_run_fallback(self):
        (self.output/'cameras.json').unlink()
        (self.output/'run.json').write_text(json.dumps(dict(samples=[self.sample], resolution=dict(processed_wh=[224, 168]))))
        np.savez(self.output/'predictions.npz', camera_poses=self.pose[None], intrinsics=np.array(self.K)[None])
        export_viewer(self.output)
        self.assertEqual(self.payload()['cameras'], [dict(label='2028a041 / 0 / logical 1000',
            frame=1000, cam2world=self.pose.tolist(), intrinsics=self.K, image_wh=[224, 168])])

    def test_ray_projection_mismatch_is_preserved_for_viewer_warning(self):
        fit = dict(count=37632, median_px=4.81, p90_px=9.38)
        self.cameras['cameras'][0]['pinholeFit'] = fit
        (self.output/'cameras.json').write_text(json.dumps(self.cameras))
        export_viewer(self.output)
        self.assertEqual(self.payload()['cameras'][0]['pinholeFit'], fit)
        self.assertIn('id="camera-model"', (self.output/'viewer.html').read_text())

    def test_invalid_inputs_rejected_before_replacing_viewer(self):
        (self.output/'viewer.html').write_text('keep me')
        with self.assertRaisesRegex(ValueError, 'absent'):
            export_viewer(self.output, initial_frame=999)
        bad = self.cameras.copy()
        bad['cameras'][0]['cam2world'][0][0] = 5
        (self.output/'cameras.json').write_text(json.dumps(bad))
        with self.assertRaisesRegex(ValueError, 'cam2world'):
            export_viewer(self.output)
        self.assertEqual((self.output/'viewer.html').read_text(), 'keep me')


if __name__ == '__main__':
    unittest.main()

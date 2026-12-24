"""Camera input, common-gauge and derived-ray tests; never load new weights."""
import json
import os
from pathlib import Path
import tempfile
import unittest

import numpy as np
from PIL import Image

import world_selected_conditioned as conditioned


class SelectedConditionedTests(unittest.TestCase):
    def test_three_supported_training_frames_prefer_original_bank(self):
        rows = [dict(videoId='v', frame=i, image=str(i)) for i in range(15)]
        original = {('v', i) for i in range(0, 15, 2)}
        chosen = conditioned.choose_three(rows, original)
        self.assertEqual([r['frame'] for r in chosen], [0, 6, 14])
        chosen = conditioned.choose_three(rows[:4], {('v', 0), ('v', 2)})
        self.assertEqual(len(chosen), 3)
        self.assertTrue({0, 2} <= {r['frame'] for r in chosen})
        with self.assertRaises(ValueError):
            conditioned.choose_three(rows[:2], original)

    def test_official_K_half_pixel_preprocess_equals_image_loader(self):
        import torch
        import sys
        sys.path.insert(0, str(conditioned.world_gpu.baseline.SOURCE))
        from mapanything.utils.image import load_images
        with tempfile.TemporaryDirectory(dir='/tmp/kilo') as directory:
            path = Path(directory) / 'native.png'
            rng = np.random.default_rng(42)
            Image.fromarray(rng.integers(0, 256, (240, 320, 3), np.uint8)).save(path)
            K = np.array([[[300., 0., 160.], [0., 300., 120.], [0., 0., 1.]]])
            poses = np.eye(4)[None]
            views = conditioned.prepare_views([path], K, poses, 168)
            reference = load_images([str(path)], resize_mode='longest_side', size=168,
                norm_type='dinov2', patch_size=14)
            self.assertEqual(tuple(views[0]['img'].shape), (1, 3, 126, 168))
            torch.testing.assert_close(views[0]['img'], reference[0]['img'], rtol=0, atol=0)
            np.testing.assert_allclose(views[0]['intrinsics'][0],
                [[157.5, 0, 83.7625], [0, 157.5, 62.7625], [0, 0, 1]], atol=1e-5)
            np.testing.assert_array_equal(views[0]['camera_poses'][0], poses[0])
            self.assertFalse(views[0]['is_metric_scale'].item())

    def test_ONE_positive_sim3_recovers_all_centers_without_per_view_fits(self):
        rng = np.random.default_rng(2)
        x = rng.normal(size=(20, 3))
        R = np.array([[0., -1., 0.], [1., 0., 0.], [0., 0., 1.]])
        y = 2.3 * x @ R.T + [5., 7., 3.]
        s, rotation, translation = conditioned.global_positive_sim3(x, y)
        self.assertAlmostEqual(s, 2.3)
        np.testing.assert_allclose(rotation, R, atol=1e-12)
        np.testing.assert_allclose(translation, [5., 7., 3.], atol=1e-12)
        np.testing.assert_allclose(s * x @ rotation.T + translation, y, atol=1e-12)
        with self.assertRaises(ValueError):
            conditioned.global_positive_sim3(np.zeros((5, 3)), y[:5])

    def test_camera_fixed_depth_uses_exact_prior_rays_and_ONE_scale(self):
        K = np.tile([[12., 0., 2.], [0., 15., 1.], [0., 0., 1.]], (2, 1, 1))
        poses = np.tile(np.eye(4), (2, 1, 1))
        poses[1, :3, :3] = [[0., 0., 1.], [0., 1., 0.], [-1., 0., 0.]]
        poses[1, :3, 3] = [5., 2., 3.]
        depth = np.full((2, 3, 5, 1), 4.)
        original = depth.copy()
        world, local, z = conditioned.camera_fixed_geometry(depth, K, poses, 2.)
        np.testing.assert_array_equal(depth, original)
        np.testing.assert_allclose(z, 8.)
        yy, xx = np.indices((3, 5))
        for i in range(2):
            recovered = (world[i] - poses[i, :3, 3]) @ poses[i, :3, :3]
            np.testing.assert_allclose(recovered, local[i], atol=1e-6)
            projected = recovered @ K[i].T
            np.testing.assert_allclose(projected[..., :2] / projected[..., 2:], np.stack([xx, yy], -1), atol=1e-6)

    @unittest.skipUnless(os.getenv('SELECTED_CONDITIONED_ARTIFACT'), 'set SELECTED_CONDITIONED_ARTIFACT for actual artifact audit')
    def test_actual_102_alias_coverage_no_blind_leak_raw_immutable_and_rays(self):
        root = Path(os.environ['SELECTED_CONDITIONED_ARTIFACT'])
        manifest = json.loads((root / 'manifest.json').read_text())
        self.assertEqual(manifest['observationCount'], 102)
        self.assertEqual(len(manifest['selectedVideos']), 34)
        for video in manifest['selectedVideos']:
            self.assertEqual(sum(a['videoId'] == video for a in manifest['observations']), 3)
        excluded_ids = {(r['videoId'], r['frame']) for r in manifest['excluded']}
        excluded_rgb = {r['rgbSHA256'] for r in manifest['excluded']}
        for a in manifest['observations']:
            self.assertNotIn((a['videoId'], a['frame']), excluded_ids)
            self.assertNotIn(a['rgbSHA256'], excluded_rgb)
        for sample in manifest['inputs']:
            path = root / sample['file']
            self.assertEqual(conditioned.auto.sha(path), sample['aliases'][0]['pngSHA256'])
        for p, h in json.loads((root / 'source-artifact-sha256.json').read_text()).items():
            self.assertEqual(conditioned.auto.sha(Path(p)), h, p)
        run = json.loads((root / 'run.json').read_text())
        self.assertTrue(run['source_artifact_unchanged'])
        folder = root / run['primary_artifact']
        for name in ('raw', 'camera-fixed'):
            exported = folder / name
            cameras = json.loads((exported / 'cameras.json').read_text())['cameras']
            for camera in cameras:
                sample = camera['sample']
                self.assertEqual(conditioned.auto.sha(exported / sample['file']), sample['aliases'][0]['pngSHA256'])
        audit = json.loads((folder / 'geometry-audit.json').read_text())
        self.assertTrue(audit['raw_archive_unchanged'])
        self.assertEqual(conditioned.auto.sha(folder / 'predictions.npz'), audit['raw_prediction_sha256'])
        with np.load(folder / 'predictions.npz') as raw:
            self.assertEqual(raw['pts3d'].shape[0], len(manifest['inputs']))
            for key in ('pts3d', 'camera_poses', 'depth_z', 'intrinsics', 'ray_directions'):
                whole = raw[key]
                for i in range(len(manifest['inputs'])):
                    np.testing.assert_array_equal(whole[i:i + 1], raw[f'view_{i:03d}__{key}'])
            with np.load(folder / 'input-geometry.npz') as priors:
                self.assertFalse(priors['is_metric_scale'].any())
                expected, local, z = conditioned.camera_fixed_geometry(raw['depth_z'], priors['intrinsics'],
                    priors['camera_poses'], audit['output_world_to_prior']['scale'])
            with np.load(folder / 'camera-fixed/geometry.npz') as derived:
                np.testing.assert_allclose(derived['pts3d'], expected, atol=1e-5)
                np.testing.assert_allclose(derived['depth_z'], z, atol=1e-5)
        self.assertLess(audit['camera_fixed_ray_projection_error_pixels']['max'], 1e-3)
        self.assertFalse(audit['hard_input_geometry_enforced'])
        forward = json.loads((folder / 'forward.json').read_text())
        self.assertTrue(all(forward['captured_hints']['rays_mask']))
        self.assertTrue(all(forward['captured_hints']['poses_mask']))
        self.assertLessEqual(forward['forward_seconds'], 300)


if __name__ == '__main__':
    unittest.main()

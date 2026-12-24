import unittest
import os
from pathlib import Path

import numpy as np

from world_hybrid_prior import (apply_model, bilinear, calibrate, camera_pose, is_test,
                                resize_matrix, unproject, digest, read_json, pooled_quality)


class HybridPriorTests(unittest.TestCase):
    def test_exact_pixel_center_resize(self):
        resize = resize_matrix([320, 240], [336, 252])
        np.testing.assert_allclose(resize @ [0, 0, 1], [.025, .025, 1])
        k = resize @ np.array([[200, 0, 160], [0, 200, 120], [0, 0, 1]])
        np.testing.assert_allclose(k, [[210, 0, 168.025], [0, 210, 126.025], [0, 0, 1]])

    def test_camera_unprojection(self):
        rotation = np.array([[0, 0, 1], [0, 1, 0], [-1, 0, 0.]])
        camera = {'R': rotation.tolist(), 't': [1, 2, 3]}
        world = unproject(np.ones((2, 3))*4, np.eye(3), camera_pose(camera))
        local = world @ rotation.T + camera['t']
        np.testing.assert_allclose(local[..., 2], 4)
        np.testing.assert_allclose(local[1, 2], [8, 4, 4])

    def test_scale_and_deterministic_disjoint_split(self):
        raw = np.linspace(1, 5, 90)
        test = np.array([is_test(i) for i in range(len(raw))])
        models, selected = calibrate(raw, raw*3, test, raw.reshape(9, 10))
        self.assertEqual(selected, 0)
        self.assertAlmostEqual(models[0]['scale'], 3)
        self.assertLess(models[0]['test']['median_abs_relative'], 1e-12)
        self.assertFalse(set(np.flatnonzero(test)) & set(np.flatnonzero(~test)))

    def test_inverse_fit_and_full_image_positive(self):
        full = np.linspace(.5, 10, 200).reshape(10, 20)
        raw = np.linspace(1, 6, 90)
        target = 1/(.7/raw + .12)
        test = np.array([is_test(i) for i in range(len(raw))])
        models, selected = calibrate(raw, target, test, full)
        self.assertEqual(selected, 1)
        result = apply_model(full, models[1])
        self.assertTrue(np.isfinite(result).all() and (result > 0).all())
        self.assertLess(models[1]['test']['median_abs_relative'], 1e-6)

    def test_no_culling_or_filling(self):
        raw = np.arange(1, 91, dtype=float)
        test = np.arange(90) % 3 == 0
        with self.assertRaises(ValueError):
            calibrate(raw, raw, test, np.array([[np.nan]]))
        with self.assertRaises(ValueError):
            calibrate(raw, raw, test, np.array([[0.]]))

    def test_bilinear_sampling(self):
        self.assertEqual(bilinear(np.array([[1., 2.], [3., 4.]]), [.5, .5]), 2.5)
        with self.assertRaises(ValueError):
            bilinear(np.ones((2, 2)), [-1, 0])


@unittest.skipUnless(os.environ.get('HYBRID_PRIOR_ARTIFACT'), 'Set HYBRID_PRIOR_ARTIFACT for computed artifact audit')
class HybridArtifactTests(unittest.TestCase):
    def test_computed_artifact(self):
        run = Path(os.environ['HYBRID_PRIOR_ARTIFACT'])
        metadata = read_json(run/'run.json')
        report = read_json(run/'calibration.json')
        evaluation = read_json(run/'heldout-evaluation.json')
        self.assertEqual(metadata['status'], 'completed')
        self.assertEqual(metadata['source_kind'], 'MapAnything-depth+SfM-cameras')
        self.assertEqual(evaluation['input_run_sha256'], digest(run/'run.json'))
        self.assertTrue(evaluation['reuse_not_new_independent_test'])
        for name, expected in metadata['artifacts'].items():
            self.assertEqual(expected['sha256'], digest(run/name))
        for name, expected in metadata['source_hashes'].items():
            self.assertEqual(expected, digest(name))
        self.assertEqual(report['pooled_sparse_quality'], pooled_quality(report['frames']))
        sfm = Path(metadata['source_sfm'])
        cameras = {c['image']: c for c in read_json(sfm/'cameras.json')['cameras']}
        resize = resize_matrix(metadata['resolution']['native_wh'], metadata['resolution']['processed_wh'])
        fit_points, test_points = set(), set()
        with np.load(run/'predictions.npz', allow_pickle=False) as data, np.load(
                Path(metadata['source_prior'])/'predictions.npz', allow_pickle=False) as native:
            self.assertEqual(data['depth_z'].shape, (20, 252, 336, 1))
            np.testing.assert_array_equal(data['raw_depth_z'], native['depth_z'])
            np.testing.assert_array_equal(data['rgb'], native['rgb'])
            self.assertTrue(np.isfinite(data['depth_z']).all() and (data['depth_z'] > 0).all())
            self.assertEqual(data['source_frames'].tolist(), [s['sourceFrame'] for s in metadata['samples']])
            self.assertFalse(set(data['source_frames'].tolist()) & set(range(11, 16)))
            for i, row in enumerate(report['frames']):
                camera = cameras[row['sample']['file']]
                np.testing.assert_array_equal(data['camera_poses'][i], camera_pose(camera))
                np.testing.assert_array_equal(data['intrinsics'][i], resize @ camera['K'])
                model = next(m for m in row['models'] if m['method'] == row['selected_method'])
                depth = data['depth_z'][i, ..., 0]
                np.testing.assert_allclose(depth, apply_model(data['raw_depth_z'][i, ..., 0].astype(float), model), rtol=1e-7)
                np.testing.assert_allclose(data['pts3d'][i], unproject(depth, data['intrinsics'][i],
                                           data['camera_poses'][i]), rtol=1e-6, atol=2e-6)
                for observation in row['correspondences']:
                    (test_points if observation['split'] == 'test' else fit_points).add(observation['point_id'])
                    self.assertEqual(observation['split'] == 'test', is_test(observation['point_id']))
        self.assertFalse(fit_points & test_points)
        self.assertEqual(len(evaluation['frames']), 5)
        source_heldout = {r['file']: r for r in read_json(sfm/'heldout.json')}
        for frame in evaluation['frames']:
            camera = cameras[frame['sample']['file']]
            self.assertEqual(camera['role'], 'heldout_localization_only')
            self.assertEqual(frame['world_to_camera_rotation'], camera['R'])
            self.assertEqual(frame['world_to_camera_translation'], camera['t'])
            self.assertFalse(set(frame['fit_ids']) & set(frame['test_ids']))
            self.assertEqual(frame['correspondences'], source_heldout[frame['sample']['file']]['correspondences'])
            local = np.asarray(frame['points3d']) @ np.asarray(camera['R']).T + camera['t']
            projected = local @ np.asarray(evaluation['intrinsics']).T
            uv = projected[:, :2] / projected[:, 2:]
            observed = np.asarray(frame['observations_processed'])
            error = np.linalg.norm((uv-observed)/np.diag(resize)[:2], axis=1)
            np.testing.assert_allclose(error, [r['error_px'] for r in frame['correspondences']], rtol=1e-6, atol=1e-7)


if __name__ == '__main__':
    unittest.main()

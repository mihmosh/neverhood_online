import unittest

import cv2
import numpy as np

from world_selected_sfm_holdout import locate, multiview_matches, spatial_split


class FrozenGeometryTests(unittest.TestCase):
    def setUp(self):
        rng = np.random.default_rng(21)
        self.X = rng.uniform([-2., -1.5, 4.], [2., 1.5, 8.], (400, 3))
        self.K = np.array([[190., 0, 160], [0, 190., 120], [0, 0, 1]])
        self.uv = cv2.projectPoints(self.X, np.array([.1, -.05, .02]), np.array([.2, .1, .4]), self.K, None)[0].reshape(-1, 2)
        self.uv += rng.normal(0, .03, self.uv.shape)

    def test_known_scene_localized_without_modifying_frozen_geometry(self):
        original = self.X.copy()
        result = locate(self.X, self.uv, self.K)
        self.assertTrue(result['accepted'])
        self.assertLess(result['testNativePx']['p90'], .15)
        self.assertFalse(set(result['fitIndices']) & set(result['testIndices']))
        self.assertTrue(set(result['fitInlierIndices']) <= set(result['fitIndices']))
        np.testing.assert_array_equal(self.X, original)

    def test_wrong_test_landmarks_cannot_be_hidden_by_fit(self):
        X = self.X.copy()
        fit = spatial_split(self.uv)
        X[~fit] += [4., 0., 0.]
        result = locate(X, self.uv, self.K)
        self.assertEqual(result['status'], 'localized')
        self.assertFalse(result['accepted'])
        self.assertGreater(result['testNativePx']['median'], 50)
        self.assertLess(result['fitNativePx']['median'], .1)
        self.assertEqual(len(result['errors']), len(X))

    def test_same_native_cell_never_crosses_fit_test_boundary(self):
        xy = np.array([[40.1, 32.1], [40.1, 32.1], [47.9, 39.9], [96.1, 72.1]])
        split = spatial_split(xy)
        self.assertEqual(split[0], split[1])
        self.assertEqual(split[0], split[2])

    def test_insufficient_evidence_not_certified(self):
        result = locate(self.X[:5], self.uv[:5], self.K)
        self.assertFalse(result['accepted'])
        self.assertEqual(result['status'], 'insufficient_correspondences')

    def test_single_view_false_landmark_cannot_beat_multiview_identity(self):
        xy = np.array([[10., 20.], [10., 20.], [40., 60.]])
        matches, support = multiview_matches([(1., 0, 99, 'bad-image'),
            (4., 0, 10, 'image-a'), (5., 1, 10, 'image-b'), (2., 2, 20, 'only-one-image')], xy)
        self.assertEqual(matches, [(0, 10)])
        self.assertEqual(support, [['image-a', 'image-b']])


if __name__ == '__main__':
    unittest.main()

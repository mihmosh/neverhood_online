import unittest

import numpy as np

from world_selected_ray_bound import bind_range


class RangeBindingTests(unittest.TestCase):
    def test_range_not_z_is_preserved_and_world_uses_c2w(self):
        K = np.array([[[2., 0, 1], [0, 2, 1], [0, 0, 1]]])
        pose = np.eye(4)[None]
        pose[0, :3, :3] = [[0, 0, 1], [0, 1, 0], [-1, 0, 0]]
        pose[0, :3, 3] = [3, 4, 5]
        ranges = np.full((1, 3, 3, 1), 10.)
        world, local, z = bind_range(ranges, K, pose, .5)
        np.testing.assert_allclose(np.linalg.norm(local, axis=-1), 5, rtol=1e-6)
        self.assertLess(z[0, 0, 0, 0], 5)
        self.assertEqual(z[0, 1, 1, 0], 5)
        np.testing.assert_allclose(world, local@pose[0, :3, :3].T+pose[0, :3, 3], atol=1e-6)
        q = local@K[0].T
        yy, xx = np.indices((3, 3))
        np.testing.assert_allclose(q[0, ..., :2]/q[0, ..., 2:], np.stack((xx, yy), -1), atol=1e-6)

    def test_invalid_ranges_are_not_exportable(self):
        ranges = np.array([[[0., -1., np.nan, np.inf, 2.]]])
        world, local, z = bind_range(ranges, np.eye(3)[None], np.eye(4)[None], 1)
        self.assertTrue(np.isnan(world[0, 0, :4]).all())
        self.assertTrue(np.isnan(local[0, 0, :4]).all())
        self.assertTrue(np.isnan(z[0, 0, :4]).all())
        self.assertTrue(np.isfinite(world[0, 0, 4]).all())

    def test_rejects_bad_scale_and_mismatched_cameras(self):
        for scale in (0, -1, np.nan, np.inf):
            with self.assertRaises(ValueError):
                bind_range(np.ones((1, 2, 2)), np.eye(3)[None], np.eye(4)[None], scale)
        with self.assertRaises(ValueError):
            bind_range(np.ones((2, 2, 2)), np.eye(3)[None], np.eye(4)[None], 1)


if __name__ == '__main__':
    unittest.main()

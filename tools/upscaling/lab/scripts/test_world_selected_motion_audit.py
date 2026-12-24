import unittest

import numpy as np

from world_selected_motion_audit import native_intrinsics, transfer


class MotionAuditTests(unittest.TestCase):
    def test_native_intrinsics_inverts_half_pixel_resize(self):
        K = np.array([[270., 0, 159.5], [0, 270., 119.5], [0, 0, 1]])
        resize = np.array([[.7, 0, -.15], [0, .7, -.15], [0, 0, 1.]])
        camera = dict(image_wh=[224, 168], sample=dict(native_wh=[320, 240]),
                      intrinsics=resize @ K)
        np.testing.assert_allclose(native_intrinsics(camera), K)

    def test_rotation_homography_matches_camera_rays(self):
        angle = .2
        R = np.array([[np.cos(angle), 0, np.sin(angle)],
                      [0, 1, 0], [-np.sin(angle), 0, np.cos(angle)]])
        K = np.array([[270., 0, 159.5], [0, 270., 119.5], [0, 0, 1.]])
        pixels = np.array([[40., 30.], [160., 120.], [280., 210.]])
        rays = np.linalg.solve(K, np.column_stack((pixels, np.ones(3))).T).T
        expected = rays @ R.T @ K.T
        np.testing.assert_allclose(transfer(K @ R @ np.linalg.inv(K), pixels),
                                   expected[:, :2]/expected[:, 2:])


if __name__ == '__main__':
    unittest.main()

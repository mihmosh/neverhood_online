import unittest

import numpy as np

from world_render_check import native_intrinsics, orbit_camera, render, source_cameras


class RenderTests(unittest.TestCase):
    def test_source_cameras_use_reference_coordinates(self):
        poses=np.repeat(np.eye(4)[None],2,axis=0)
        poses[0,:3,3]=[1.,2.,3.]
        poses[1,:3,:3]=[[0.,0.,1.],[0.,1.,0.],[-1.,0.,0.]]
        poses[1,:3,3]=[4.,5.,6.]
        samples=[dict(sourceFrame=16),dict(sourceFrame=100000,sourceClipHash='04291000',sourceVideoFrame=29)]
        views=source_cameras(poses,np.repeat(np.eye(3)[None],2,axis=0),samples,0,(320,240))
        self.assertEqual(views[0]['label'],'04291000 / frame 29')
        point=np.array([.1,.2,4.])
        world=poses[0,:3,:3]@point+poses[0,:3,3]
        expected=poses[1,:3,:3].T@(world-poses[1,:3,3])
        np.testing.assert_allclose(np.array(views[0]['R'])@point+views[0]['t'],expected)

    def test_orbit_preserves_pivot_projection_and_zero_is_identity(self):
        camera = dict(R=np.eye(3), t=np.array([.1,.2,.3]), K=np.eye(3))
        pivot = np.array([1.,2.,5.])
        for degrees in (0,15,-15):
            result = orbit_camera(camera, pivot, degrees)
            np.testing.assert_allclose(result['R']@pivot+result['t'], pivot+camera['t'])
            np.testing.assert_allclose(result['R'].T@result['R'], np.eye(3), atol=1e-14)
        zero = orbit_camera(camera,pivot,0)
        np.testing.assert_allclose(zero['R'],camera['R'])
        np.testing.assert_allclose(zero['t'],camera['t'])

    def test_complete_projected_surface_has_complete_coverage(self):
        vertices = np.array([[0.,0.,2.],[14.,0.,2.],[0.,14.,2.],[14.,14.,2.]])
        camera = dict(R=np.eye(3), t=np.zeros(3), K=np.eye(3))
        image, mask = render(vertices, np.full((4,3),127), np.array([[0,2,1],[1,2,3]]), camera, (8,8))
        self.assertTrue(mask.all())
        np.testing.assert_array_equal(image, np.full((8,8,3),127))

    def test_resize_intrinsics_preserve_pixel_centers(self):
        K = np.array([[140.,0,111.5],[0,140.,83.5],[0,0,1.]])
        actual = native_intrinsics(K, (224,168), (320,240))
        np.testing.assert_allclose(actual, [[200.,0,159.5],[0,200.,119.5],[0,0,1.]])

    def test_front_surface_wins_independent_of_face_order(self):
        near = np.array([[1., 1., 1.], [5., 1., 1.], [1., 5., 1.]])
        vertices = np.vstack((near, near*2))
        colors = np.array([[255, 0, 0]]*3+[[0, 0, 255]]*3)
        camera = dict(R=np.eye(3), t=np.zeros(3), K=np.eye(3))
        for faces in (np.array([[0,1,2],[3,4,5]]), np.array([[3,4,5],[0,1,2]])):
            image, mask = render(vertices, colors, faces, camera, (8,8))
            self.assertTrue(mask[2,2])
            np.testing.assert_array_equal(image[2,2], [255,0,0])
            self.assertFalse(mask[7,7])

    def test_behind_camera_is_not_rendered(self):
        camera = dict(R=np.eye(3), t=np.zeros(3), K=np.eye(3))
        _, mask = render(np.array([[1.,1.,-1.],[2.,1.,-1.],[1.,2.,-1.]]),
                         np.full((3,3), 255), np.array([[0,1,2]]), camera, (8,8))
        self.assertFalse(mask.any())


if __name__ == '__main__':
    unittest.main()

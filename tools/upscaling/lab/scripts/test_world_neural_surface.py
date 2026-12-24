"""Synthetic projection, fusion, discontinuity and triangle-coverage tests."""
import unittest
import json
import os
from pathlib import Path

import numpy as np

from world_neural_surface import boundary_faces, digest, fuse_reference, grid_faces, open_extra_mask, project, rasterize, triangle_quality, unproject, weighted_median
from world_render_check import read_surface, source_cameras


class NeuralSurfaceTests(unittest.TestCase):
    def setUp(self):
        self.shape = (12, 16)
        self.k = np.array([[30., 0, 7.5], [0, 30., 5.5], [0, 0, 1.]])
        self.pose = np.eye(4)

    def test_projection_with_rotated_translated_camera(self):
        pose = self.pose.copy()
        pose[:3, :3] = [[0, 0, 1], [0, 1, 0], [-1, 0, 0]]
        pose[:3, 3] = [2, 3, 4]
        depth = np.linspace(2, 4, 192).reshape(self.shape)
        uv, z = project(unproject(depth, self.k, pose), self.k, pose)
        yy, xx = np.indices(self.shape)
        np.testing.assert_allclose(uv, np.stack((xx, yy), -1), atol=1e-12)
        np.testing.assert_allclose(z, depth)

    def test_plane_full_triangle_raster_coverage(self):
        depth = np.full(self.shape, 3.)
        vertices = unproject(depth, self.k, self.pose).reshape(-1, 3)
        colors = np.full((len(vertices), 3), 150, np.uint8)
        image, z, measured = rasterize(vertices, colors, grid_faces(depth), self.k, self.pose,
                                         self.shape, np.ones(len(vertices), bool))
        self.assertTrue(np.isfinite(z).all())
        self.assertTrue(measured.all())
        np.testing.assert_allclose(z, 3)
        np.testing.assert_array_equal(image, 150)

    def test_discontinuity_step_not_bridged_but_pixel_centers_retained(self):
        depth = np.full(self.shape, 3.)
        depth[:, 8:] = 6
        faces = grid_faces(depth)
        self.assertTrue((np.ptp(depth.ravel()[faces], axis=1) == 0).all())
        vertices = unproject(depth, self.k, self.pose).reshape(-1, 3)
        _, z, _ = rasterize(vertices, np.ones((192, 3)), faces, self.k, self.pose, self.shape)
        self.assertTrue(np.isfinite(z).all())
        np.testing.assert_allclose(z, depth)

    def test_float32_cameras_do_not_open_numerical_boundary_cracks(self):
        k = self.k.astype(np.float32)
        k[0, 0] = 30.12345
        pose = self.pose.astype(np.float32)
        angle = .13
        pose[:3, :3] = [[np.cos(angle), 0, np.sin(angle)], [0, 1, 0],
                         [-np.sin(angle), 0, np.cos(angle)]]
        pose[:3, 3] = [.31, -.29, .13]
        depth = np.linspace(2, 2.1, 192).reshape(self.shape)
        vertices = unproject(depth, k, pose).reshape(-1, 3)
        _, z, _ = rasterize(vertices, np.ones((192, 3)), grid_faces(depth), k, pose, self.shape)
        self.assertTrue(np.isfinite(z).all())

    def test_occlusion_rejects_source_without_erasing_reference(self):
        depths = np.full((3, *self.shape), 3.)
        depths[1, :, :8] = 1.5
        depths[2, :, :8] = 7.
        fused, support, _ = fuse_reference(depths, np.repeat(self.k[None], 3, 0),
                                          np.repeat(self.pose[None], 3, 0), 0)
        np.testing.assert_allclose(fused, 3)
        np.testing.assert_array_equal(support[:, :8], 0)
        np.testing.assert_array_equal(support[:, 8:], 2)

    def test_weighted_median_not_average_of_outliers(self):
        values = np.array([[3., 3.], [3.01, 2.99], [100., 100.]])
        np.testing.assert_allclose(weighted_median(values, np.array([[2., 2.], [1., 1.], [0., 0.]])), 3)

    def test_zbuffer_nearest_layer_independent_of_face_order(self):
        depths = [np.full(self.shape, d) for d in (6., 3.)]
        vertices = np.vstack([unproject(d, self.k, self.pose).reshape(-1, 3) for d in depths])
        faces = np.vstack((grid_faces(depths[0]), grid_faces(depths[1]) + 192))
        colors = np.vstack((np.full((192, 3), 10), np.full((192, 3), 200)))
        image, z, _ = rasterize(vertices, colors, faces, self.k, self.pose, self.shape)
        np.testing.assert_allclose(z, 3)
        np.testing.assert_array_equal(image, 200)

    def test_boundary_hard_step_never_bridged_or_wholesale_eroded(self):
        depth = np.full(self.shape, 3.)
        depth[:, 8:] = 6
        faces, trim, report = boundary_faces(depth, self.k, confidence=np.ones(self.shape),
                                             support=np.zeros(self.shape))
        self.assertFalse(trim.any())
        self.assertTrue((np.ptp(depth.ravel()[faces], axis=1) == 0).all())
        self.assertEqual(len(np.unique(faces)), depth.size)
        self.assertEqual(sum(report['removed_triangles_sequential'].values()), 0)

    def test_boundary_slanted_plane_preserved(self):
        yy, xx = np.indices(self.shape)
        depth = 3 / (1 + .7*(xx-self.k[0, 2])/self.k[0, 0] + .2*(yy-self.k[1, 2])/self.k[1, 1])
        faces, _, report = boundary_faces(depth, self.k)
        self.assertEqual(len(faces), 2*(self.shape[0]-1)*(self.shape[1]-1))
        self.assertEqual(sum(report['removed_triangles_sequential'].values()), 0)

    def test_boundary_grazing_plane_not_a_curtain(self):
        k = self.k.copy()
        k[0, 0] = k[1, 1] = 300
        _, xx = np.indices(self.shape)
        depth = 3 / (1 + 10*(xx-k[0, 2])/k[0, 0])
        self.assertGreater(len(grid_faces(depth)), 0)
        faces, _, report = boundary_faces(depth, k)
        self.assertEqual(len(faces), 0)
        self.assertGreater(report['removed_triangles_sequential']['stretched_edge'], 0)

    def test_boundary_one_pixel_silhouette_ramp_removed(self):
        k = self.k.copy()
        k[0, 0] = k[1, 1] = 300
        depth = np.full(self.shape, 3.)
        depth[:, 8] = 3.2
        depth[:, 9:] = 6
        before = grid_faces(depth)
        self.assertTrue((np.ptp(depth.ravel()[before], axis=1) > 0).any())
        faces, _, report = boundary_faces(depth, k)
        self.assertFalse(np.isin(np.arange(depth.size).reshape(self.shape)[:, 8], faces).any())
        self.assertGreater(report['removed_triangles_sequential']['stretched_edge'], 0)
        self.assertTrue((np.ptp(depth.ravel()[faces], axis=1) == 0).all())

    def test_boundary_isolated_spike_trimmed_only_locally(self):
        k = self.k.copy()
        k[0, 0] = k[1, 1] = 300
        depth = np.full(self.shape, 3.)
        depth[6, 8] = 3.15
        faces, trim, report = boundary_faces(depth, k, confidence=np.ones(self.shape), support=np.zeros(self.shape))
        self.assertTrue(trim[6, 8])
        self.assertEqual(trim.sum(), 1)
        self.assertNotIn(6*16+8, faces)
        self.assertGreater(len(np.unique(faces))/depth.size, .98)
        self.assertEqual(report['ambiguous_pixels_trimmed'], 1)

    def test_boundary_thin_low_confidence_rim_trimmed_even_if_multiview_agrees(self):
        k = self.k.copy()
        k[0, 0] = k[1, 1] = 300
        depth = np.full(self.shape, 3.)
        depth[:, 8] = 3.05
        depth[:, 9:] = 6
        faces, trim, report = boundary_faces(depth, k, confidence=np.ones(self.shape),
                                             support=np.full(self.shape, 10))
        self.assertTrue(trim[:, 8].all())
        self.assertEqual(int(trim.sum()), self.shape[0])
        self.assertGreaterEqual(report['thin_fringe_pixels_trimmed'], self.shape[0])
        self.assertFalse(np.isin(np.arange(depth.size).reshape(self.shape)[:, 8], faces).any())

    def test_boundary_separate_small_real_patch_preserved(self):
        depth = np.full(self.shape, 6.)
        depth[4:7, 6:9] = 3
        faces, _, _ = boundary_faces(depth, self.k)
        foreground = (depth.ravel()[faces] == 3).all(1)
        self.assertEqual(int(foreground.sum()), 8)

    def test_boundary_weak_dangling_strip_not_saved_by_connection_to_large_patch(self):
        depth = np.full(self.shape, 6.)
        depth[3:9, 3:8] = 3
        depth[5:7, 8:13] = 3
        confidence = np.full(self.shape, 4.)
        confidence[5:7, 8:13] = 1
        faces, _, report = boundary_faces(depth, self.k, confidence=confidence)
        used = np.zeros(self.shape, bool)
        used.ravel()[faces] = True
        self.assertTrue(used[4:8, 4:7].all())
        self.assertFalse(used[5:7, 9:13].any())
        self.assertGreater(report['removed_triangles_sequential']['weak_boundary_spur'], 0)

    def test_extra_mask_opening_removes_long_ribbons_not_broad_regions_or_unknown_holes(self):
        mask = np.zeros((40, 80), bool)
        mask[4:30, 4:30] = True
        mask[12:14, 30:76] = True
        mask[8:14, 8:14] = False
        opened = open_extra_mask(mask)
        self.assertFalse((opened & ~mask).any())
        self.assertFalse(opened[12:14, 34:76].any())
        self.assertTrue(opened[18:28, 6:28].all())
        self.assertFalse(opened[8:14, 8:14].any())

    def test_three_clip_camera_selector_uses_one_reference_coordinate_frame(self):
        poses = np.repeat(np.eye(4)[None], 3, axis=0)
        poses[0, :3, 3] = [1, 2, 3]
        poses[1, :3, 3] = [-1, 0, 1]
        poses[2, :3, :3] = [[0, 0, 1], [0, 1, 0], [-1, 0, 0]]
        poses[2, :3, 3] = [2, 1, 0]
        samples = [{'sourceFrame': 16}, {'sourceFrame': 100000, 'sourceClipHash': '04291000', 'sourceVideoFrame': 29},
                   {'sourceFrame': 100002, 'sourceClipHash': '008c0451', 'sourceVideoFrame': 24}]
        views = source_cameras(poses, np.repeat(self.k[None], 3, axis=0), samples, 0, self.shape[::-1])
        self.assertEqual([v['label'] for v in views], ['04291000 / frame 29', '008c0451 / frame 24'])
        points = np.array([[.1, .2, 3], [1, -1, 4]])
        world = points @ poses[0, :3, :3].T + poses[0, :3, 3]
        for index, view in enumerate(views, 1):
            local = points @ np.asarray(view['R']).T + view['t']
            inverse = np.linalg.inv(poses[index])
            np.testing.assert_allclose(local, world @ inverse[:3, :3].T + inverse[:3, 3], atol=1e-12)

    @unittest.skipUnless(os.environ.get('NEURAL_SURFACE_ARTIFACT'), 'Set NEURAL_SURFACE_ARTIFACT for real-output audit')
    def test_actual_artifact(self):
        output = Path(os.environ['NEURAL_SURFACE_ARTIFACT'])
        report = json.loads((output / 'report.json').read_text())
        for name, artifact in report['artifacts'].items():
            self.assertEqual(digest(output / name), artifact['sha256'], name)
        vertices, colors, faces = read_surface(output / 'surface.ply')
        self.assertEqual(len(vertices), report['vertices'])
        self.assertEqual(len(faces), report['triangles'])
        self.assertTrue(np.isfinite(vertices).all())
        self.assertTrue((faces >= 0).all() and (faces < len(vertices)).all())
        with np.load(output / 'mesh.npz') as mesh:
            np.testing.assert_array_equal(mesh['vertices'], vertices)
            np.testing.assert_array_equal(mesh['colors'], colors)
            np.testing.assert_array_equal(mesh['faces'], faces)
        camera_export = json.loads((output / 'cameras.json').read_text())
        self.assertEqual(len(camera_export['viewer_relative_cameras']), len(report['frames'])-1)
        self.assertEqual(sum(row['mesh_triangles'] for row in report['clip_coverage']), len(faces))
        self.assertEqual(sum(row['views'] for row in report['clip_coverage']), len(report['frames']))
        with np.load(output / 'diagnostics.npz') as arrays:
            ref = report['reference']['prediction_index']
            support = arrays['reference_support_count']
            origins = arrays['vertex_source_prediction_index']
            self.assertFalse(set(arrays['source_frames'].tolist()) & set(range(11, 16)))
            _, z, _ = rasterize(vertices, colors, faces, arrays['intrinsics'][ref],
                                  arrays['camera_poses'][ref], support.shape)
            self.assertEqual(float(np.isfinite(z).mean()), report['frames'][ref]['raster_coverage'])
            self.assertGreater(report['frames'][ref]['raster_coverage'], .98)
            self.assertEqual((origins == ref).sum(), report['reference_mesh_vertices'])
            self.assertEqual(len(np.unique(faces)), len(vertices), 'Trimmed samples must not linger as point-mode spikes')
            self.assertAlmostEqual(float((support > 0).mean()), report['reference_multiview_consistent_fraction'])
            for i in np.unique(origins):
                local_uv, local_depth = project(vertices, arrays['intrinsics'][i], arrays['camera_poses'][i])
                # Reconstruct exact local XYZ from continuous projected coordinates, not rounded source pixels.
                rays = np.column_stack((local_uv, np.ones(len(vertices)))) @ np.linalg.inv(arrays['intrinsics'][i].astype(float)).T
                local_vertices = rays * local_depth[:, None]
                own_faces = faces[(origins[faces] == i).all(1)]
                stretch, aspect, incidence = triangle_quality(local_vertices[own_faces], local_uv[own_faces], arrays['intrinsics'][i])
                limits = report['boundary_filter']['reference']['thresholds']
                self.assertLessEqual(float(stretch.max()), limits['max_edge_pixel_footprints'] + 1e-8)
                self.assertLessEqual(float(aspect.max()), limits['max_edge_over_altitude'] + 1e-8)
                self.assertGreaterEqual(float(incidence.min()), limits['min_normal_view_cosine'] - 1e-8)
                if i == ref:
                    continue
                uv, depth = project(vertices[origins == i], arrays['intrinsics'][ref], arrays['camera_poses'][ref])
                h, w = support.shape
                outside = (uv[:, 0] < -.999) | (uv[:, 0] > w-.001) | (uv[:, 1] < -.999) | (uv[:, 1] > h-.001)
                sy = np.clip(np.rint(uv[:, 1]).astype(int), 0, h-1)
                sx = np.clip(np.rint(uv[:, 0]).astype(int), 0, w-1)
                behind = depth > arrays['reference_depth'][sy, sx] * (1 + report['thresholds']['relative_depth_agreement'] - 1e-9)
                self.assertTrue((outside | behind).all(), 'Extensions must be outside reference FOV or reveal its occluded background')


if __name__ == '__main__':
    unittest.main()

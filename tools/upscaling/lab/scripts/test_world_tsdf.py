"""Actual Open3D plane/occluder extraction controls, not mocked integration."""
import unittest
import json
import os
from pathlib import Path
import resource
import sys
import time

import numpy as np

from world_tsdf import best_view_colors, carve_free_space, clean_depth, digest, fuse, geometry_hash, geometry_stats, rasterize, sample_support_depth
from world_render_check import read_surface


class TSDFTests(unittest.TestCase):
    def setUp(self):
        self.shape = (80, 100)
        self.K = np.array([[100., 0, 49.5], [0, 100., 39.5], [0, 0, 1.]])
        self.voxel = .025

    def integrate(self, depth, pose=None):
        if pose is None:
            pose = np.eye(4)
        colors = np.full((*depth.shape, 3), [80, 150, 220], np.uint8)
        return fuse(depth[None], colors[None], self.K[None], pose[None], self.voxel, 5.)

    def test_clean_depth_only_removes_discontinuity_pair(self):
        depth = np.ones(self.shape, np.float32)*2
        depth[:, 50:] = 4
        cleaned = clean_depth(depth)
        self.assertEqual(np.count_nonzero(cleaned == 0), 2*self.shape[0])
        np.testing.assert_array_equal(cleaned[:, :49], 2)
        np.testing.assert_array_equal(cleaned[:, 51:], 4)

    def test_inverse_depth_support_matches_independently_unprojected_planes(self):
        K = self.K.copy()
        K[0, 0] = K[1, 1] = 200
        y, x = np.mgrid[:self.shape[0], :self.shape[1]]
        # Ray-plane intersection n dot X = distance, independently of the sampler.
        for normal, distance in ((np.array([-.4, .2, 1.]), 2.), (np.array([-3., .1, 1.]), 10.)):
            rays = np.stack(((x-K[0, 2])/K[0, 0], (y-K[1, 2])/K[1, 1], np.ones_like(x)), -1)
            depth = (distance/(rays @ normal)).astype(np.float32)
            uv = np.stack((x[10:-10, 10:-10].ravel()+.49, y[10:-10, 10:-10].ravel()+.37), 1)
            unit_z_rays = np.column_stack(((uv[:, 0]-K[0, 2])/K[0, 0], (uv[:, 1]-K[1, 2])/K[1, 1], np.ones(len(uv))))
            z = distance/(unit_z_rays @ normal)
            vertices = unit_z_rays*z[:, None]
            np.testing.assert_allclose(vertices @ normal, distance, atol=1e-12)
            sampled, valid = sample_support_depth(clean_depth(depth), uv, z, 'bilinear-inverse')
            self.assertTrue(valid.all())
            np.testing.assert_allclose(sampled, z, rtol=1e-6)
            self.assertTrue((np.abs(sampled-z) <= 1.5*self.voxel).all())
            if distance == 10:
                nearest, near_valid = sample_support_depth(clean_depth(depth), uv, z)
                self.assertGreater((np.abs(nearest-z)[near_valid] > 1.5*self.voxel).mean(), .75)

    def test_inverse_depth_support_does_not_bridge_occluder_or_unknown(self):
        depth = np.full(self.shape, 2., np.float32)
        depth[:, 50:] = 4
        uv = np.array([[49.5, 35.5], [40.5, 35.5], [-.1, 35.5], [99., 35.5]])
        z = np.array([8/3, 2, 2, 4])
        sampled, valid = sample_support_depth(depth, uv, z, 'bilinear-inverse')
        np.testing.assert_array_equal(valid, [False, True, False, False])
        self.assertEqual(sampled[0], 0)
        for invalid in (0., np.nan, np.inf):
            depth[35, 40] = invalid
            _, valid = sample_support_depth(depth, uv, z, 'bilinear-inverse')
            self.assertFalse(valid[1])
        # Exactly zero-weight invalid corners remain disallowed by documented policy.
        _, valid = sample_support_depth(depth, np.array([[40., 35.]]), np.array([2.]), 'bilinear-inverse')
        self.assertFalse(valid[0])

    def test_inverse_depth_extraction_only_selects_raw_faces(self):
        h, w = self.shape
        y, x = np.mgrid[:h, :w]
        depth = (4/(1-1.5*(x-self.K[0, 2])/self.K[0, 0])).astype(np.float32)
        image = np.full((h, w, 3), [80, 150, 220], np.uint8)
        evidence = {}
        vertices, _, faces, report = fuse(depth[None], image[None], self.K[None], np.eye(4)[None],
            self.voxel, float(depth.max()*1.01), support_sampling='bilinear-inverse', diagnostics=evidence)
        used = evidence['retained_raw_vertex_index']
        np.testing.assert_array_equal(vertices, evidence['raw_vertices'][used])
        np.testing.assert_array_equal(used[faces], evidence['raw_faces'][evidence['selected_face_mask']])
        self.assertGreater(report['nearest_lost_but_selected_retained_triangles'], 0)
        self.assertLess(geometry_stats(vertices, np.zeros(vertices.shape, np.uint8), faces, self.voxel)['max_edge_in_voxels'], 1.75)

    def test_inverse_depth_extraction_occluder_no_curtain_or_unknown_fill(self):
        depth = np.full(self.shape, 4., np.float32)
        depth[20:60, 30:70] = 2
        depth[:, :10] = 0
        image = np.full((*self.shape, 3), [80, 150, 220], np.uint8)
        vertices, colors, faces, _ = fuse(depth[None], image[None], self.K[None], np.eye(4)[None],
            self.voxel, 5., support_sampling='bilinear-inverse')
        self.assertTrue((np.minimum(np.abs(vertices[:, 2]-2), np.abs(vertices[:, 2]-4)) < self.voxel).all())
        self.assertLess(np.ptp(vertices[faces, 2], axis=1).max(), 2*self.voxel)
        uv = vertices @ self.K.T
        uv = uv[:, :2]/uv[:, 2:]
        self.assertTrue((uv[:, 0] >= 10).all())
        background = vertices[:, 2] > 3
        hidden = background & (uv[:, 0] > 34) & (uv[:, 0] < 65) & (uv[:, 1] > 24) & (uv[:, 1] < 55)
        self.assertFalse(hidden.any())
        self.assertLess(geometry_stats(vertices, colors, faces, self.voxel)['max_edge_in_voxels'], 1.75)

    def test_known_plane_has_no_backplane_or_long_edges(self):
        vertices, colors, faces, _ = self.integrate(np.full(self.shape, 2., np.float32))
        self.assertGreater(len(faces), 1000)
        self.assertLess(np.abs(vertices[:, 2]-2).max(), self.voxel)
        self.assertLess(geometry_stats(vertices, colors, faces, self.voxel)['max_edge_in_voxels'], 1.75)
        image, z, _ = rasterize(vertices, colors, faces, self.K, np.eye(4), self.shape)
        self.assertGreater(np.isfinite(z[3:-3, 3:-3]).mean(), .99)
        np.testing.assert_allclose(np.median(image[np.isfinite(z)], axis=0), [80, 150, 220], atol=1)

    def test_occluder_no_shadow_curtain_no_invented_hidden_background(self):
        depth = np.full(self.shape, 4., np.float32)
        depth[20:60, 30:70] = 2
        vertices, colors, faces, _ = self.integrate(depth)
        # Both observed surfaces survive, but nothing bridges their two-unit gap.
        self.assertTrue((np.minimum(np.abs(vertices[:, 2]-2), np.abs(vertices[:, 2]-4)) < self.voxel).all())
        self.assertLess(np.ptp(vertices[faces, 2], axis=1).max(), 2*self.voxel)
        self.assertLess(geometry_stats(vertices, colors, faces, self.voxel)['max_edge_in_voxels'], 1.75)
        background = vertices[vertices[:, 2] > 3]
        uv = background @ self.K.T
        uv = uv[:, :2]/uv[:, 2:]
        hidden = (uv[:, 0] > 34) & (uv[:, 0] < 65) & (uv[:, 1] > 24) & (uv[:, 1] < 55)
        self.assertFalse(hidden.any(), 'Unobserved backplane invented behind the occluder')

    def test_unknown_pixels_and_pose_inverse(self):
        depth = np.zeros(self.shape, np.float32)
        depth[15:65, 20:80] = 2
        pose = np.eye(4)
        pose[:3, :3] = [[0, 0, 1], [0, 1, 0], [-1, 0, 0]]
        pose[:3, 3] = [3, -.2, 1]
        vertices, colors, faces, _ = self.integrate(depth, pose)
        local = (vertices-pose[:3, 3]) @ pose[:3, :3]
        self.assertLess(np.abs(local[:, 2]-2).max(), self.voxel)
        self.assertLess(np.abs(local[:, 0]).max(), .65)
        _, z, _ = rasterize(vertices, colors, faces, self.K, pose, self.shape)
        self.assertFalse(np.isfinite(z[:10]).any())
        self.assertFalse(np.isfinite(z[:, :15]).any())
        self.assertGreater(np.isfinite(z[20:60, 25:75]).mean(), .99)

    def test_best_view_rejects_hidden_occluder_rgb_and_preserves_geometry(self):
        vertices = np.array([[0., 0., 4.], [.02, 0., 4.], [0., .02, 4.]])
        faces = np.array([[0, 1, 2]], np.int32)
        average = np.full((3, 3), 120, np.uint8)
        depths = np.stack([np.full(self.shape, z, np.float32) for z in (2, 4)])
        rgb = np.empty((2, *self.shape, 3), np.uint8)
        rgb[0], rgb[1] = [255, 0, 0], [0, 255, 0]
        before = geometry_hash(vertices, faces)
        colors, provenance = best_view_colors(vertices, faces, average, depths, rgb,
            np.repeat(self.K[None], 2, 0), np.repeat(np.eye(4)[None], 2, 0), self.voxel)
        np.testing.assert_array_equal(colors, np.tile([0, 255, 0], (3, 1)))
        np.testing.assert_array_equal(provenance['chosen_prediction_index'], 1)
        np.testing.assert_array_equal(provenance['valid_view_count'], 1)
        self.assertEqual(before, geometry_hash(vertices, faces))
        np.testing.assert_array_equal(average, 120)
        colors, provenance = best_view_colors(vertices, faces, average, depths[:1], rgb[:1],
            self.K[None], np.eye(4)[None], self.voxel)
        np.testing.assert_array_equal(colors, average)
        np.testing.assert_array_equal(provenance['chosen_prediction_index'], -1)
        np.testing.assert_array_equal(provenance['valid_view_count'], 0)

    def test_best_view_bilinear_and_invalid_boundary_fallback(self):
        vertices = np.array([[0., 0., 2.], [.005, 0., 2.], [0., .005, 2.]])
        faces = np.array([[0, 1, 2]], np.int32)
        average = np.full((3, 3), 19, np.uint8)
        depth = np.full(self.shape, 2., np.float32)
        rgb = np.zeros((*self.shape, 3), np.uint8)
        rgb[:, 50:] = 200
        colors, provenance = best_view_colors(vertices, faces, average, depth[None], rgb[None],
            self.K[None], np.eye(4)[None], self.voxel)
        np.testing.assert_array_equal(colors[:, 0], [100, 150, 100])
        self.assertEqual(colors.dtype, np.uint8)
        self.assertTrue(((colors >= 0) & (colors <= 255)).all())
        depth[:, 50:] = 4
        colors, provenance = best_view_colors(vertices, faces, average, depth[None], rgb[None],
            self.K[None], np.eye(4)[None], self.voxel)
        np.testing.assert_array_equal(colors, average)
        np.testing.assert_array_equal(provenance['valid_view_count'], 0)
        depth[:] = 0
        colors, provenance = best_view_colors(vertices, faces, average, depth[None], rgb[None],
            self.K[None], np.eye(4)[None], self.voxel)
        np.testing.assert_array_equal(colors, average)

    def carve(self, depths, vertices=None, clips=None):
        if vertices is None:
            vertices = np.array([[-.1, -.1, 2.], [.1, -.1, 2.], [0, .1, 2.]])
        faces = np.arange(len(vertices)).reshape(-1, 3).astype(np.int32)
        colors = np.full(vertices.shape, 100, np.uint8)
        n = len(depths)
        samples = [dict(sourceFrame=i, sourceClipHash=clips[i] if clips else str(i)) for i in range(n)]
        return carve_free_space(vertices, colors, faces, np.asarray(depths), np.repeat(self.K[None], n, 0),
                                np.repeat(np.eye(4)[None], n, 0), samples, self.voxel)

    def test_carve_plane_with_three_percent_depth_noise_stays(self):
        depths = [np.full(self.shape, z, np.float32) for z in (1.94, 2., 2.06, 2.03)]
        vertices, _, faces, evidence, report = self.carve(depths)
        self.assertEqual(len(faces), 1)
        self.assertFalse(evidence['rejected'].any())
        np.testing.assert_array_equal(evidence['support_view_count'], 4)
        np.testing.assert_array_equal(vertices, evidence['input_vertices'])

    def test_carve_occluded_unknown_never_counts_as_free(self):
        vertices = np.array([[-.1, -.1, 4.], [.1, -.1, 4.], [0, .1, 4.]])
        depths = np.full((4, *self.shape), 2., np.float32)
        result, _, faces, evidence, _ = self.carve(depths, vertices)
        np.testing.assert_array_equal(result, vertices)
        np.testing.assert_array_equal(evidence['free_view_count'], 0)
        np.testing.assert_array_equal(evidence['occluded_view_count'], 4)
        self.assertEqual(len(faces), 1)

    def test_carve_false_foreground_layer_removed_without_moving_background(self):
        vertices = np.array([[-.1, -.1, 2.], [.1, -.1, 2.], [0, .1, 2.],
                             [-.1, -.1, 4.], [.1, -.1, 4.], [0, .1, 4.]])
        depths = [np.full(self.shape, z, np.float32) for z in (2., 4., 4., 4.)]
        result, _, faces, evidence, report = self.carve(depths, vertices)
        np.testing.assert_array_equal(result, vertices[3:])
        np.testing.assert_array_equal(faces, [[0, 1, 2]])
        np.testing.assert_array_equal(evidence['rejected'], [True]*3+[False]*3)
        self.assertEqual(report['removed_triangles'], 1)

    def test_carve_single_view_stays_and_duplicates_do_not_dominate(self):
        depths = np.full((5, *self.shape), np.nan, np.float32)
        depths[0] = 2
        depths[1] = np.inf
        _, _, faces, evidence, _ = self.carve(depths)
        self.assertEqual(len(faces), 1)
        np.testing.assert_array_equal(evidence['support_view_count'], 1)
        np.testing.assert_array_equal(evidence['unknown_view_count'], 4)
        depths[:] = 4
        depths[0] = 2
        _, _, faces, evidence, _ = self.carve(depths, clips=['supported']+['duplicate']*4)
        self.assertEqual(len(faces), 1)
        np.testing.assert_array_equal(evidence['free_view_count'], 4)
        np.testing.assert_array_equal(evidence['free_clip_count'], 1)

    @unittest.skipUnless(os.environ.get('TSDF_ARTIFACT_DIR'), 'Set TSDF_ARTIFACT_DIR for executed-run audit')
    def test_executed_artifacts_world_coordinates_and_limits(self):
        output = Path(os.environ['TSDF_ARTIFACT_DIR'])
        sweep = json.loads((output / 'sweep.json').read_text())
        self.assertEqual(sweep['status'], 'completed')
        self.assertTrue(sweep['inputs_unchanged'])
        self.assertLess(sweep['peak_rss_mib'], 2048)
        self.assertEqual(len(sweep['candidates']), len(sweep['predeclared_voxel_factors']))
        for candidate in sweep['candidates']:
            path = Path(candidate['path'])
            report = json.loads((path / 'report.json').read_text())
            self.assertGreaterEqual(report['reference']['raster_coverage'], .95)
            self.assertLess(report['geometry']['max_edge_in_voxels'], 1.75)
            self.assertEqual(len(report['frames']), report['settings']['source_views'])
            self.assertEqual({r['yaw_degrees'] for r in report['synthetic_orbit']}, {-35, -15, 15, 35})
            self.assertFalse({r['sourceFrame'] for r in report['frames']} & set(range(11, 16)))
            with np.load(path / 'mesh.npz', allow_pickle=False) as archive:
                self.assertEqual(set(archive.files), {'vertices', 'colors', 'faces'})
                vertices, colors, faces = [archive[key] for key in ('vertices', 'colors', 'faces')]
            self.assertTrue(np.isfinite(vertices).all())
            self.assertEqual(faces.min(), 0)
            self.assertEqual(faces.max(), len(vertices)-1)
            self.assertEqual(len(np.unique(faces)), len(vertices))
            ply_vertices, ply_colors, ply_faces = read_surface(path / 'surface.ply')
            np.testing.assert_allclose(ply_vertices, vertices, rtol=0, atol=1e-12)
            np.testing.assert_array_equal(ply_colors, colors)
            np.testing.assert_array_equal(ply_faces, faces)
            if report['settings'].get('support_sampling') == 'bilinear-inverse' and not report['settings'].get('carve_free_space'):
                with np.load(path / 'support-provenance.npz', allow_pickle=False) as archive:
                    used = archive['retained_raw_vertex_index']
                    np.testing.assert_array_equal(vertices, archive['raw_vertices'][used])
                    np.testing.assert_array_equal(used[faces], archive['raw_faces'][archive['selected_face_mask']])
                    if report.get('patch_comparison'):
                        baseline = Path(report['patch_comparison']['path'])
                        if not baseline.is_absolute():
                            baseline = Path(__file__).resolve().parents[1] / baseline
                        previous_report = json.loads((baseline / 'report.json').read_text()) if (baseline / 'report.json').exists() else {}
                        settings = previous_report.get('settings', {})
                        if (previous_report.get('input_run') == report['input_run']
                                and settings.get('voxel_length') == report['settings']['voxel_length']
                                and settings.get('support_sampling', 'nearest') == 'nearest'
                                and not settings.get('carve_free_space')):
                            with np.load(baseline / 'mesh.npz', allow_pickle=False) as previous:
                                nearest_faces = archive['raw_faces'][archive['nearest_face_mask']]
                                nearest_used, remap = np.unique(nearest_faces, return_inverse=True)
                                np.testing.assert_array_equal(previous['vertices'], archive['raw_vertices'][nearest_used])
                                np.testing.assert_array_equal(previous['faces'], remap.reshape(-1, 3))
            if report['settings'].get('carve_free_space'):
                with np.load(path / 'carving-provenance.npz', allow_pickle=False) as archive:
                    used = archive['retained_input_index']
                    rejected = archive['rejected']
                    np.testing.assert_array_equal(vertices, archive['input_vertices'][used])
                    self.assertFalse(rejected[used].any())
                    original_faces = archive['input_faces']
                    keep = ~rejected[original_faces].any(1)
                    np.testing.assert_array_equal(used[faces], original_faces[keep])
                    self.assertTrue((archive['free_view_count'][rejected] >= 3).all())
                    self.assertTrue((archive['free_clip_count'][rejected] >= 3).all())
                    self.assertTrue((archive['free_clip_fraction'][rejected] >= .25).all())
                    counts = sum(archive[key+'_view_count'] for key in ('support', 'free', 'occluded', 'unknown'))
                    np.testing.assert_array_equal(counts, report['settings']['source_views'])
                if report['carving']['removed_triangle_fraction'] >= .20:
                    self.assertFalse(report['carving']['geometry_safety_gate_passed'])
            if report['settings'].get('color_mode') == 'best-view':
                with np.load(path / 'average/mesh.npz', allow_pickle=False) as archive:
                    np.testing.assert_array_equal(archive['vertices'], vertices)
                    np.testing.assert_array_equal(archive['faces'], faces)
                    average = archive['colors']
                color_report = report['color']
                self.assertEqual(geometry_hash(vertices, faces), color_report['average_geometry_sha256'])
                with np.load(path / 'color-provenance.npz', allow_pickle=False) as archive:
                    chosen = archive['chosen_prediction_index']
                    counts = archive['valid_view_count']
                    fallback = chosen < 0
                    self.assertTrue((chosen < report['settings']['source_views']).all())
                    self.assertTrue((counts <= report['settings']['source_views']).all())
                    self.assertTrue((archive['chosen_max_z_error'][~fallback] <= 1.5*report['settings']['voxel_length']+1e-7).all())
                    np.testing.assert_array_equal(colors[fallback], average[fallback])


if __name__ == '__main__':
    started = time.monotonic()
    program = unittest.main(exit=False)
    if os.environ.get('TSDF_ARTIFACT_DIR'):
        output = Path(os.environ['TSDF_ARTIFACT_DIR'])
        result = program.result
        report = dict(passed=result.wasSuccessful(), tests_run=result.testsRun,
                      failures=[dict(test=str(test), traceback=trace) for test, trace in result.failures],
                      errors=[dict(test=str(test), traceback=trace) for test, trace in result.errors],
                      skipped=[dict(test=str(test), reason=reason) for test, reason in result.skipped],
                      script_sha256=digest(__file__), fusion_script_sha256=digest(Path(__file__).with_name('world_tsdf.py')),
                      elapsed_seconds=time.monotonic()-started,
                      peak_rss_mib=resource.getrusage(resource.RUSAGE_SELF).ru_maxrss/1024)
        (output / 'test-results.json').write_text(json.dumps(report, indent=2)+'\n')
    sys.exit(not program.result.wasSuccessful())

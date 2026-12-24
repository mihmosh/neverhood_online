"""Synthetic and saved-artifact audits of fixed-geometry validated/fused MVS."""
import hashlib
import json
import os
from pathlib import Path
import unittest

import cv2
import numpy as np

from world_mvs import consistent, sweep
from world_selected_dense import PARAMS, SOURCE, edge_mask, fusion, half_K, sweep_reference
from world_selected_sfm import SELECTED
from world_sparse import sha256


class DenseSynthetic(unittest.TestCase):
    @staticmethod
    def plane_cameras():
        h, w, focal, depth = 60, 80, 70., 4.
        rng = np.random.default_rng(82)
        texture = cv2.GaussianBlur(rng.random((140, 180), dtype=np.float32), (3, 3), .6)
        yy, xx = np.indices((h, w), dtype=np.float32)
        cameras = []
        for center in (-.5, -.25, 0, .25, .5):
            gray = cv2.remap(texture, xx + 40 + focal * center / depth, yy + 30, cv2.INTER_LINEAR)
            cameras.append({'K': np.array([[focal, 0, w / 2], [0, focal, h / 2], [0, 0, 1.]]),
                            'R': np.eye(3), 't': np.array([-center, 0., 0.]), 'gray': gray})
        return cameras

    def test_half_pixel_K(self):
        K = np.array([[190., 0, 160], [0, 190., 120], [0, 0, 1.]])
        rays = np.array([[.1, .2, 1.], [-.3, .1, 1.]])
        native = rays @ K.T
        processed = rays @ half_K(K).T
        np.testing.assert_allclose(processed[:, :2], (native[:, :2] + .5) * .5 - .5)

    def test_textured_plane_and_no_texture_negative(self):
        cameras = self.plane_cameras()
        h, w = cameras[0]['gray'].shape
        depth = 4.
        results = [sweep(c, [s for s in cameras if s is not c], (2.5, 7.), PARAMS) for c in cameras]
        for result in results:
            result['photometric_valid'] = edge_mask(result)
        mask, _, _, _ = consistent(cameras[2], cameras[:2] + cameras[3:], results[2], results[:2] + results[3:], PARAMS)
        self.assertGreater(int(mask.sum()), 300)
        relative = np.abs(results[2]['depth'][mask] - depth) / depth
        self.assertLess(float(np.median(relative)), .03)
        flat = [{**c, 'gray': np.full((h, w), .5, np.float32)} for c in cameras]
        negative = sweep(flat[2], flat[:2] + flat[3:], (2.5, 7.), PARAMS)
        self.assertFalse(negative['photometric_valid'].any())

    def test_three_camera_surface_is_not_removed_by_occluded_fourth_view(self):
        cameras = self.plane_cameras()
        ref = cameras[2]
        sources = [cameras[0], cameras[1], {**cameras[4], 'gray': np.zeros_like(ref['gray'])}]
        original = sweep(ref, sources, (2.5, 7.), dict(PARAMS, photometric_sources=3))
        corrected = sweep(ref, sources, (2.5, 7.), dict(PARAMS, photometric_sources=2))
        self.assertFalse(original['photometric_valid'].any())
        self.assertGreater(int(corrected['photometric_valid'].sum()), 300)
        self.assertLess(float(np.median(np.abs(corrected['depth'][corrected['photometric_valid']]-4.)/4.)), .03)
        insufficient = sweep(ref, sources[:1], (2.5, 7.), dict(PARAMS, photometric_sources=2))
        self.assertFalse(insufficient['photometric_valid'].any())
        repeated = sweep(ref, [sources[0], sources[0]], (2.5, 7.), dict(PARAMS, photometric_sources=2))
        self.assertFalse(repeated['photometric_valid'].any())

    def test_foreground_outside_sparse_depth_quantile_expands_search_not_geometry(self):
        cameras = self.plane_cameras()
        result, interval, evidence = sweep_reference(cameras[2], cameras[:2]+cameras[3:], (4.2, 7.), PARAMS)
        self.assertTrue(evidence['expanded'])
        self.assertLess(interval[0], 4.)
        self.assertGreater(int(result['photometric_valid'].sum()), 300)
        self.assertLess(float(np.median(np.abs(result['depth'][result['photometric_valid']]-4.)/4.)), .03)
        _, original, stopped = sweep_reference(cameras[2], cameras[:2]+cameras[3:], (4.2, 7.), PARAMS, allow_expansion=False)
        self.assertEqual(original, [4.2, 7.])
        self.assertIn('unresolved', stopped)

    def test_textureless_region_does_not_trigger_depth_range_guess(self):
        cameras = [{**c, 'gray': np.full_like(c['gray'], .5)} for c in self.plane_cameras()]
        result, interval, evidence = sweep_reference(cameras[2], cameras[:2]+cameras[3:], (4.2, 7.), PARAMS)
        self.assertFalse(evidence['expanded'])
        self.assertFalse(result['photometric_valid'].any())

    def test_cycle_wrong_depth_zero_baseline_and_single_other_rejected(self):
        c = {'K': np.array([[30., 0, 16], [0, 30., 16], [0, 0, 1.]]), 'R': np.eye(3), 't': np.zeros(3)}
        result = {'depth': np.full((32, 32), 4., np.float32), 'photometric_valid': np.ones((32, 32), bool)}
        mask, _, _, _ = consistent(c, [c, c], result, [result, result], PARAMS)
        self.assertFalse(mask.any())
        source = {**c, 't': np.array([-.5, 0, 0])}
        wrong = {**result, 'depth': np.full((32, 32), 8., np.float32)}
        self.assertFalse(consistent(c, [source, source], result, [wrong, wrong], PARAMS)[0].any())
        self.assertFalse(consistent(c, [source], result, [result], PARAMS)[0].any())
        self.assertFalse(consistent(c, [source, source], result, [result, result], PARAMS)[0].any())

    def test_one_voxel_medoid_is_real_unscaled_sample(self):
        vertices = np.array([[.10, .10, .10], [.11, .10, .10], [1.1, .1, .1]])
        colors = np.array([[10, 20, 30], [30, 20, 10], [1, 2, 3]], np.uint8)
        result = fusion(vertices, colors, np.array([0, 1, 2]), np.array([[1, 2], [2, 3], [4, 5]]),
                        np.array([3, 3, 3], np.uint8), np.zeros(3), .5)
        self.assertEqual(len(result['vertices']), 2)
        np.testing.assert_array_equal(result['vertices'], vertices[result['primary_sample_indices']])
        self.assertEqual(int(result['raw_sample_counts'].sum()), 3)
        self.assertEqual(len(np.unique(result['voxel_keys'], axis=0)), 2)


class DenseArtifact(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        if 'SELECTED_DENSE_OUTPUT' not in os.environ:
            raise unittest.SkipTest('Set SELECTED_DENSE_OUTPUT for actual fused cloud')
        cls.out = Path(os.environ['SELECTED_DENSE_OUTPUT'])
        cls.report = json.loads((cls.out / 'report.json').read_text())
        cls.source = Path(cls.report['source'])
        cls.component = cls.source/cls.report.get('source_component', 'component-000')
        cls.manifest = json.loads((cls.out / 'manifest.json').read_text())
        cls.cameras = json.loads((cls.out / 'cameras.json').read_text())['cameras']
        cls.neighbors = json.loads((cls.out / 'neighbors.json').read_text())['neighbors']

    def test_native_training_whitelist_frozen_pose_K_and_hashes(self):
        snapshot = json.loads((self.source/'source-snapshot.json').read_text())
        native = {r['file']: r for r in snapshot['uniqueImages']}
        cameras = {c['image']: c for c in json.loads((self.component/'cameras.json').read_text())['cameras']}
        self.assertEqual(len(self.manifest['inputs']), len(cameras))
        self.assertEqual(self.manifest['selectedVideos'], SELECTED)
        represented = set()
        for inp, camera in zip(self.manifest['inputs'], self.cameras):
            self.assertIn(inp['image'], native)
            self.assertNotIn('heldout', inp['path'])
            self.assertEqual(sha256(Path(inp['path'])), inp['pngSHA256'])
            image = cv2.imread(inp['path'])
            rgb = cv2.cvtColor(image, cv2.COLOR_BGR2RGB)
            self.assertEqual(hashlib.sha256(rgb.tobytes()).hexdigest(), native[inp['image']]['rgbSHA256'])
            src = cameras[inp['image']]
            for key in ('K', 'R', 't', 'center'):
                np.testing.assert_array_equal(camera[key], src[key])
            np.testing.assert_array_equal(camera['processed_K'], half_K(src['K']))
            np.testing.assert_array_equal(camera['cam2world'], np.r_[np.c_[np.array(src['R']).T, src['center']], [[0, 0, 0, 1]]])
            represented.update(inp['videoIds'])
        self.assertEqual(represented, set(SELECTED))
        self.assertTrue(self.report['source_inputs_unchanged'])
        for path, digest in json.loads((self.out / 'source-input-sha256.json').read_text()).items():
            self.assertEqual(sha256(Path(path)), digest, path)

    def test_all_views_and_explicit_video_coverage(self):
        self.assertEqual(len(self.report['views']), len(self.cameras))
        self.assertEqual([c['videoId'] for c in self.report['coverage']], SELECTED)
        self.assertLessEqual(self.report['elapsed_seconds'], 240.)
        self.assertEqual(sum(v['status'] != 'not_swept' for v in self.report['views']), self.report['swept_views'])
        for v in self.report['views']:
            self.assertLessEqual(len(v['neighbors']), 4)
            if v['status'] == 'not_swept':
                self.assertTrue(v['reason'])

    def test_depth_ranges_and_voxel_scale_are_from_same_global_sparse_units(self):
        points = json.loads((self.component/'points.json').read_text())
        depths = {c['image']: [] for c in self.cameras}
        for p in points:
            for ob in p['observations']:
                depths[ob['image']].append(ob['depth'])
        for row in self.report['views']:
            support = depths[row['image']]
            if row['depth_interval'] is not None:
                lo, hi = np.percentile(support, [5, 95])
                initial = [lo * .9, hi * 1.1]
                if 'depth_search' in row:
                    np.testing.assert_array_equal(row['depth_search']['initial_interval'], initial)
                    np.testing.assert_array_equal(row['depth_interval'], row['depth_search'].get('actual_interval', initial))
                    self.assertGreaterEqual(row['depth_search']['planes'], self.report['params']['planes'])
                    self.assertLessEqual(row['depth_search']['planes'], self.report['params']['expanded_plane_cap'])
                else:
                    np.testing.assert_array_equal(row['depth_interval'], initial)
        expected = np.median([z for values in depths.values() for z in values]) / self.cameras[0]['processed_K'][0][0] * .75
        self.assertEqual(expected, self.report['voxel_size'])

    def test_one_voxel_one_actual_validated_world_sample_with_support(self):
        with np.load(self.out / 'cloud.npz', allow_pickle=False) as cloud, np.load(self.out / 'validated-samples.npz', allow_pickle=False) as raw:
            primary = cloud['primary_sample_indices']
            np.testing.assert_array_equal(cloud['vertices'], raw['vertices'][primary])
            np.testing.assert_array_equal(cloud['colors'], raw['colors'][primary])
            np.testing.assert_array_equal(cloud['point_inputs'], raw['reference_indices'][primary])
            np.testing.assert_array_equal(cloud['primary_support_bits'], raw['support_bits'][primary])
            np.testing.assert_array_equal(cloud['primary_pixels'], raw['pixels'][primary])
            np.testing.assert_array_equal(cloud['voxel_keys'], np.floor(cloud['vertices'] / cloud['voxel_size']).astype(np.int64))
            self.assertEqual(len(np.unique(cloud['voxel_keys'], axis=0)), len(primary))
            self.assertEqual(len(primary), self.report['fused_points'])
            self.assertGreater(len(primary), 0)
            offsets, indices = cloud['support_offsets'], cloud['support_image_indices']
            for i, ref in enumerate(cloud['point_inputs']):
                support = indices[offsets[i]:offsets[i + 1]]
                self.assertGreaterEqual(len(set(support)), 3)
                self.assertEqual(support[0], ref)
            for ref in np.unique(cloud['point_inputs']):
                mask = cloud['point_inputs'] == ref
                pixels = cloud['primary_pixels'][mask]
                camera = self.cameras[ref]
                q = cloud['vertices'][mask] @ np.array(camera['R']).T + np.array(camera['t'])
                self.assertTrue((q[:, 2] > 0).all())
                uv = q @ np.array(camera['processed_K']).T
                np.testing.assert_allclose(uv[:, :2] / uv[:, 2, None], pixels, atol=1e-5)
                with np.load(self.out / 'depths' / f'{ref:03d}-raw.npz') as depth:
                    np.testing.assert_allclose(q[:, 2], depth['depth'][pixels[:, 1], pixels[:, 0]], atol=1e-10)
            self.assertFalse(cloud['faces'].size)
            raw_offsets = cloud['raw_sample_offsets']
            raw_indices = cloud['raw_sample_indices']
            np.testing.assert_array_equal(np.diff(raw_offsets), cloud['raw_sample_counts'])
            group_voxels = np.repeat(cloud['voxel_keys'], np.diff(raw_offsets), axis=0)
            np.testing.assert_array_equal(group_voxels, np.floor(raw['vertices'][raw_indices] / cloud['voxel_size']).astype(np.int64))

    def test_binary_ply_is_same_single_fused_cloud(self):
        header, payload = (self.out / 'scene.ply').read_bytes().split(b'end_header\n', 1)
        self.assertIn(b'format binary_little_endian 1.0', header)
        dtype = np.dtype([('x', '<f4'), ('y', '<f4'), ('z', '<f4'), ('red', 'u1'), ('green', 'u1'), ('blue', 'u1')])
        data = np.frombuffer(payload, dtype=dtype)
        with np.load(self.out / 'cloud.npz') as cloud:
            self.assertEqual(len(data), len(cloud['vertices']))
            np.testing.assert_array_equal(np.c_[data['x'], data['y'], data['z']], cloud['vertices'].astype(np.float32))
            np.testing.assert_array_equal(np.c_[data['red'], data['green'], data['blue']], cloud['colors'])

    def test_all_accepted_depth_cycles_recomputed(self):
        raw, accepted = {}, {}
        for view in self.report['views']:
            i = view['index']
            if view['status'] != 'not_swept':
                with np.load(self.out / 'depths' / f'{i:03d}-raw.npz') as f:
                    raw[i] = {key: f[key] for key in f.files}
                with np.load(self.out / 'depths' / f'{i:03d}-validated.npz') as f:
                    accepted[i] = {key: f[key] for key in f.files}
        for i, result in raw.items():
            yy, xx = np.where(accepted[i]['supported'])
            self.assertEqual(len(xx), self.report['views'][i]['supported_pixels'])
            if not len(xx):
                continue
            self.assertTrue(result['photometric_valid'][yy, xx].all())
            self.assertTrue((result['cost'][yy, xx] < .25).all())
            self.assertTrue((result['uniqueness'][yy, xx] > .025).all())
            self.assertTrue((result['texture'][yy, xx] > .025).all())
            self.assertTrue((accepted[i]['other_view_count'][yy, xx] >= 2).all())
            rays = np.c_[xx, yy, np.ones(len(xx))] @ np.linalg.inv(result['K']).T
            world = (rays * result['depth'][yy, xx, None] - result['t']) @ result['R']
            for k, j in enumerate(self.neighbors[i]):
                support = (accepted[i]['support_bits'][yy, xx] & (1 << k)) != 0
                if not support.any():
                    continue
                other = raw[j]
                X = world[support]
                q = X @ other['R'].T + other['t']
                uv = q @ other['K'].T
                uv = (uv[:, :2] / uv[:, 2, None]).astype(np.float32)
                pixels = np.rint(uv).astype(int)
                sd = other['depth'][pixels[:, 1], pixels[:, 0]]
                self.assertTrue(other['photometric_valid'][pixels[:, 1], pixels[:, 0]].all())
                self.assertTrue((q[:, 2] > 0).all())
                self.assertTrue((np.abs(sd - q[:, 2]) / q[:, 2] < .0300001).all())
                rays_back = np.c_[pixels, np.ones(len(pixels))] @ np.linalg.inv(other['K']).T
                back = (rays_back * sd[:, None] - other['t']) @ other['R']
                qb = back @ result['R'].T + result['t']
                ub = qb @ result['K'].T
                back_uv = (ub[:, :2] / ub[:, 2, None]).astype(np.float32)
                cycle = np.linalg.norm(back_uv - np.c_[xx[support], yy[support]], axis=1)
                self.assertTrue((cycle < 1.000001).all(), f'view{i} neighbor{j} maximumcycle{cycle.max()} count{(cycle >= 1.000001).sum()}')
                a = X - (-result['R'].T @ result['t'])
                b = X - (-other['R'].T @ other['t'])
                cosine = np.sum(a * b, axis=1) / (np.linalg.norm(a, axis=1) * np.linalg.norm(b, axis=1))
                angle = np.degrees(np.arccos(np.clip(cosine, -1, 1)))
                self.assertTrue((angle >= .999999).all())


if __name__ == '__main__':
    unittest.main()

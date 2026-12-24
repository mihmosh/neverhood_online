import json
import os
from pathlib import Path
from types import SimpleNamespace
import unittest

import numpy as np
from scipy.spatial.transform import Rotation

from world_selected_pose_refine import (canonical_features, digest, native_identity, rigid_fit,
                                        rigid_ransac, solve_poses, split_tracks,
                                        track_holdout, transform, sample_local, verify_native_matches)


class PoseRefineTests(unittest.TestCase):
    def setUp(self):
        self.rng = np.random.default_rng(44)
        self.points = self.rng.normal(size=(90, 3)) + [0, 0, 5]

    def pose(self, angle, translation):
        p = np.eye(4)
        p[:3, :3] = Rotation.from_euler('y', angle, degrees=True).as_matrix()
        p[:3, 3] = translation
        return p

    def edge(self, i, j, a, b):
        return dict(i=i, j=j, a=a, b=b, depth=np.full(len(a), 5.),
                    relative=rigid_fit(b, a), fit_median=1e-8)

    def test_large_wrong_pose_recovery_and_gauge(self):
        true = np.stack([np.eye(4), self.pose(80, [3, 0, 2]), self.pose(-110, [-2, 1, 3])])
        local = [transform(np.linalg.inv(p), self.points) for p in true]
        wrong = np.stack([true[0], self.pose(-80, [10, 5, -9]), self.pose(50, [-12, 2, 5])])
        edges = [self.edge(0, 1, local[0], local[1]), self.edge(1, 2, local[1], local[2])]
        actual, components, _ = solve_poses(wrong, edges)
        np.testing.assert_allclose(actual, true, atol=1e-7)
        self.assertEqual(components, [[0, 1, 2]])
        np.testing.assert_array_equal(actual[0], wrong[0])

    def test_local_shape_exact_and_no_scale(self):
        local = self.points.astype(np.float32)
        original = local.copy()
        fingerprint = digest(local)
        pose = rigid_fit(local, transform(self.pose(130, [6, 2, 1]), local))
        world = transform(pose, local)
        np.testing.assert_array_equal(local, original)
        self.assertEqual(digest(local), fingerprint)
        np.testing.assert_allclose(np.linalg.norm(world[1:]-world[:-1], axis=1),
                                   np.linalg.norm(local[1:].astype(float)-local[:-1], axis=1), atol=1e-6)
        self.assertAlmostEqual(np.linalg.det(pose[:3, :3]), 1.)

    def test_bad_matches_ransac(self):
        b = self.points.copy()
        target = transform(self.pose(60, [2, 3, -1]), b)
        target[:25] += self.rng.normal(size=(25, 3))*20
        fit, good, _ = rigid_ransac(target, b, np.full(len(b), 5.))
        self.assertLessEqual(good[:25].sum(), 1)
        self.assertGreaterEqual(good[25:].sum(), 64)
        np.testing.assert_allclose(transform(fit, b[25:]), target[25:], atol=1e-8)

    def test_shape_scale_mismatch_not_absorbed(self):
        fit, good, error = rigid_ransac(self.points*1.8, self.points, np.full(len(self.points), 5.))
        self.assertTrue(fit is None or good.mean() < .55 or np.median(error) > .025)

    def test_hard_identity_and_separate_gauges(self):
        initial = np.stack([np.eye(4), self.pose(45, [2, 0, 1]), self.pose(-70, [8, 0, 0])])
        actual, components, _ = solve_poses(initial, [], [(0, 1)])
        np.testing.assert_array_equal(actual[0], actual[1])
        np.testing.assert_array_equal(actual[2], initial[2])
        self.assertEqual(components, [[0, 1], [2]])

    def test_native_identity_rejects_flat_and_shifted(self):
        image = self.rng.integers(1, 255, size=(240, 320, 3), dtype=np.uint8)
        self.assertTrue(native_identity(image, image.copy())[0])
        self.assertFalse(native_identity(image, np.roll(image, 1, axis=1))[0])
        self.assertFalse(native_identity(np.zeros_like(image), np.zeros_like(image))[0])

    def test_global_feature_id_split_and_conflicts(self):
        features = [(np.column_stack([np.arange(30), np.arange(30)]), None)]*3
        matches = {(0, 1): np.array([[i, i] for i in range(30)]),
                   (1, 2): np.array([[i, i] for i in range(30)])}
        ids, filtered, conflicts = split_tracks(matches, features)
        self.assertFalse(conflicts)
        for i in range(30):
            self.assertEqual(ids[0][i], ids[2][i])
            self.assertEqual(track_holdout(ids[0][i]), track_holdout(ids[2][i]))
        self.assertTrue(any(track_holdout(t) for t in ids[0]))
        self.assertTrue(any(not track_holdout(t) for t in ids[0]))
        matches[0, 2] = np.array([[0, 1]])
        ids, filtered, conflicts = split_tracks(matches, features)
        self.assertEqual(conflicts, [[0, 2, 0, 1]])
        self.assertEqual(len(filtered[0, 2]), 0)
        self.assertNotEqual(ids[0][0], ids[2][1])
        for view_ids in ids:
            self.assertEqual(len(np.unique(view_ids)), len(view_ids))

    def test_native_xy_orientation_aliases_cannot_leak_ids(self):
        kp = [SimpleNamespace(pt=xy, response=response, angle=angle, size=3., octave=0)
              for xy, response, angle in [((10., 20.), 1., 90.), ((10., 20.), 2., 60.),
                                          ((10., 20.), 2., 30.), ((40., 50.), 1., 0.)]]
        desc = np.arange(4*128, dtype=np.float32).reshape(4, 128)
        xy, canonical, indices = canonical_features(kp, desc)
        np.testing.assert_array_equal(indices, [2, 3])
        np.testing.assert_array_equal(canonical, desc[[2, 3]])
        np.testing.assert_array_equal(xy, [[10., 20.], [40., 50.]])
        with self.assertRaisesRegex(ValueError, 'Canonical native XY'):
            split_tracks({}, [(np.array([k.pt for k in kp]), desc)])
        ids, _, _ = split_tracks({(0, 1): np.array([[0, 0], [1, 1]])}, [(xy, canonical)]*2)
        np.testing.assert_array_equal(ids[0], ids[1])

    def test_native_geometry_rejects_false_links_before_union(self):
        import cv2
        cv2.setRNGSeed(2300)
        cloud = self.rng.uniform([-2.5, -1.7, 4.], [2.5, 1.7, 8.], (150, 3))
        second = transform(self.pose(12, [.7, .1, .05]), cloud)
        project = lambda p: p[:, :2]/p[:, 2:]*150+[160, 120]
        a, b = project(cloud), project(second)
        b[:30] = self.rng.uniform([5, 5], [315, 235], (30, 2))
        good, evidence = verify_native_matches(a, b, (320, 240), (320, 240))
        self.assertTrue(evidence['accepted'])
        self.assertGreater(good[30:].sum(), 110)
        self.assertLess(good[:30].sum(), 8)
        features = [(a, None), (b, None)]
        pairs = np.column_stack([np.flatnonzero(good)]*2)
        ids, _, _ = split_tracks({(0, 1): pairs}, features)
        for k in np.flatnonzero(~good):
            self.assertNotEqual(ids[0][k], ids[1][k])
        narrow = np.column_stack([np.arange(40), np.ones(40)])
        self.assertFalse(verify_native_matches(narrow, narrow, (320, 240), (320, 240))[1]['accepted'])

    def test_depth_discontinuity_footprint_rejection(self):
        field = np.zeros((4, 4, 3), dtype=np.float32)
        field[..., 2] = 2.
        field[:, 2:, 2] = 4.
        xy = np.array([[.5, 1.5], [1.5, 1.5], [2.5, 1.5]])
        _, valid = sample_local(field, xy, (4, 4))
        np.testing.assert_array_equal(valid, [True, False, True])
        field[:, 2:, 2] = 2.08
        self.assertTrue(sample_local(field, xy[1:2], (4, 4))[1][0])
        field[1, 1, 2] = np.nan
        self.assertFalse(sample_local(field, xy[1:2], (4, 4))[1][0])
        field[1, 1, 2] = -1
        self.assertFalse(sample_local(field, xy[1:2], (4, 4))[1][0])

    def test_heldout_values_do_not_enter_pose_solve(self):
        true = self.pose(75, [2, 0, 1])
        local = transform(np.linalg.inv(true), self.points)
        train = np.array([not track_holdout(i) for i in range(len(local))])
        edge = self.edge(0, 1, self.points[train], local[train])
        initial = np.stack([np.eye(4), np.eye(4)])
        before, _, _ = solve_poses(initial, [edge])
        local[~train] += 1000
        after, _, _ = solve_poses(initial, [edge])
        np.testing.assert_array_equal(before, after)

    @unittest.skipUnless(os.environ.get('POSE_REFINE_ARTIFACT'), 'Set POSE_REFINE_ARTIFACT for persisted output audit')
    def test_persisted_artifact_local_shapes_gauges_and_holdouts(self):
        output = Path(os.environ['POSE_REFINE_ARTIFACT'])
        report = json.loads((output/'report.json').read_text())
        poses = json.loads((output/'poses.json').read_text())
        old, new = np.array(poses['before']), np.array(poses['after'])
        indices = []
        local_fields = ('pts3d_cam', 'ray_directions', 'depth_along_ray', 'depth_z')
        with np.load(Path(report['source'])/'predictions.npz') as archive:
            source = {field: archive[field] for field in local_fields}
        source_manifest = json.loads((Path(report['source'])/'manifest.json').read_text())
        for component in report['components']:
            directory = output/Path(component['path']).name
            members = component['originalInputs']
            indices.extend(members)
            data = np.load(directory/'predictions.npz')
            for field in local_fields:
                np.testing.assert_array_equal(data[field], source[field][members])
                self.assertEqual(data[field].dtype, source[field].dtype)
            np.testing.assert_array_equal(data['camera_poses'], new[members])
            np.testing.assert_array_equal(new[members[0]], old[members[0]])
            expected = np.stack([transform(new[i], source['pts3d_cam'][i]) for i in members]).astype(np.float32)
            np.testing.assert_array_equal(data['pts3d'], expected)
            np.testing.assert_allclose(np.linalg.det(data['camera_poses'][:, :3, :3]), 1., atol=1e-6)
            cloud = np.load(directory/'cloud.npz')
            valid = np.isfinite(expected).all(-1) & np.any(data['rgb'] != 0, axis=-1)
            np.testing.assert_array_equal(cloud['vertices'], expected[valid])
            cameras = json.loads((directory/'cameras.json').read_text())
            manifest = json.loads((directory/'manifest.json').read_text())
            self.assertIn('corrected rigid SE3', manifest['geometryConstruction'])
            self.assertEqual(len(cameras['cameras']), len(members))
            self.assertTrue(all('nonpinhole_selfprojection_pixels' in c for c in cameras['cameras']))
        self.assertEqual(sorted(indices), list(range(102)))
        split = report['validation']['featureTrackSplit']
        self.assertFalse(set(split['trainingIDs']) & set(split['holdoutIDs']))
        constraints = np.load(output/'constraints.npz')
        feature_cache = np.load(output/'features.npz')
        track_cache = np.load(output/'feature-tracks.npz')
        for i in range(102):
            xy = feature_cache[f'xy_{i}']
            self.assertEqual(len(xy), len(np.unique(np.round(xy, 4), axis=0)))
            ids = track_cache[f'track_ids_{i}']
            self.assertEqual(len(ids), len(np.unique(ids)))
        native_matches = np.load(output/'native-matches.npz')
        track_matches = np.load(output/'track-matches.npz')
        for name in track_matches.files:
            i, j = map(int, name.split('_'))
            pairs = track_matches[name]
            self.assertTrue(set(map(tuple, pairs)) <= set(map(tuple, native_matches[name])))
            np.testing.assert_array_equal(track_cache[f'track_ids_{i}'][pairs[:, 0]],
                                          track_cache[f'track_ids_{j}'][pairs[:, 1]])
        before_errors, after_errors = [], []
        used_train, used_test = set(), set()
        for name in constraints.files:
            if not name.endswith('__test_a'):
                continue
            prefix = name.split('__')[0]+'__'
            i, j = int(constraints[prefix+'i']), int(constraints[prefix+'j'])
            a, b, d = [constraints[prefix+'test_'+k] for k in ('a', 'b', 'depth')]
            for split_name in ('train', 'test'):
                for side, index in (('a', i), ('b', j)):
                    xy = constraints[prefix+split_name+'_xy_'+side]
                    wh = source_manifest['inputs'][index]['native_wh']
                    sampled, valid = sample_local(source['pts3d_cam'][index], xy, wh)
                    self.assertTrue(valid.all())
                    np.testing.assert_array_equal(sampled, constraints[prefix+split_name+'_'+side])
            used_train.update(constraints[prefix+'train_ids'].tolist())
            used_test.update(constraints[prefix+'test_ids'].tolist())
            before_errors.extend(np.linalg.norm(transform(old[i], a)-transform(old[j], b), axis=1)/d)
            after_errors.extend(np.linalg.norm(transform(new[i], a)-transform(new[j], b), axis=1)/d)
        self.assertFalse(used_train & used_test)
        self.assertEqual(used_train, set(split['trainingIDs']))
        self.assertEqual(used_test, set(split['holdoutIDs']))
        for values, field in ((before_errors, 'test_before'), (after_errors, 'test_after')):
            measured = report['validation']['pooled'][field]
            self.assertEqual(len(values), measured['count'])
            self.assertAlmostEqual(float(np.median(values)), measured['median'], places=12)
            self.assertAlmostEqual(float(np.percentile(values, 90)), measured['p90'], places=12)
        for i, j in ((88, 94), (43, 76)):
            np.testing.assert_array_equal(new[i], new[j])
        self.assertLess(report['totalSeconds'], 180)
        self.assertTrue(report['sourceFilesUnchanged'])


if __name__ == '__main__':
    unittest.main()

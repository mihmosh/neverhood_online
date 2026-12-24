import json
import os
from pathlib import Path
import unittest
from unittest.mock import patch
import numpy as np
import world_selected_stitch as stitch


class StitchTests(unittest.TestCase):
    def test_actual_sift_orientation_duplicates_canonicalized_before_matching(self):
        import cv2
        cv2.setNumThreads(2)
        image = np.random.default_rng(2300).integers(0, 256, (240, 320), dtype=np.uint8)
        keypoints, descriptors = cv2.SIFT_create(nfeatures=700).detectAndCompute(image, None)
        original_ids = stitch.canonical_feature_ids([k.pt for k in keypoints])
        self.assertGreater(len(original_ids), len(set(original_ids)))
        old_split = (np.arange(len(keypoints))*83492791) % 5 == 0
        spatial_split = stitch.spatial_heldout('actual-sift-image', [k.pt for k in keypoints])
        self.assertTrue(any(len(set(old_split[original_ids == identity])) > 1 for identity in set(original_ids)))
        for identity in set(original_ids):
            self.assertEqual(len(set(spatial_split[original_ids == identity])), 1)
        keys, desc, ids = stitch.canonical_features(keypoints, descriptors)
        self.assertEqual(len(ids), len(set(original_ids)))
        self.assertEqual(ids.dtype, np.int64)
        self.assertGreater(int(ids.max()), np.iinfo(np.int32).max)
        np.testing.assert_array_equal(ids, stitch.canonical_feature_ids([k.pt for k in keys]))
        order = np.arange(len(keypoints))[::-1]
        _, reordered, reordered_ids = stitch.canonical_features([keypoints[i] for i in order], descriptors[order])
        np.testing.assert_array_equal(ids, reordered_ids)
        np.testing.assert_array_equal(desc, reordered)
        # Ratio matching sees unique pixels, not the competing orientations at a pixel.
        pairs = cv2.BFMatcher(cv2.NORM_L2).knnMatch(desc, desc, k=2)
        matches = [m for m, n in pairs if m.distance < stitch.CRITERIA['ratio']*n.distance]
        self.assertEqual(len(matches), len(ids))
        self.assertTrue(all(m.queryIdx == m.trainIdx for m in matches))

    def test_shared_spatial_split_ignores_descriptor_and_input_order(self):
        xy = np.array([[x+.25, 122.25] for x in range(0, 80, 4)], dtype=np.float32)
        heldout = stitch.spatial_heldout('same-rgb-sha256', xy)
        self.assertTrue(heldout.any())
        self.assertTrue((~heldout).any())
        # Different subpixel detections/orientations within the same cell share the split.
        np.testing.assert_array_equal(heldout, stitch.spatial_heldout('same-rgb-sha256', xy+[1., .5]))
        np.testing.assert_array_equal(heldout[::-1], stitch.spatial_heldout('same-rgb-sha256', xy[::-1]))
        # Canonical float32 pixels must not split differently at a cell boundary.
        near_boundary = [[3.99999999, 4.]]
        np.testing.assert_array_equal(stitch.canonical_feature_ids(near_boundary), stitch.canonical_feature_ids([[4., 4.]]))
        np.testing.assert_array_equal(stitch.spatial_heldout('same-rgb-sha256', near_boundary),
                                      stitch.spatial_heldout('same-rgb-sha256', [[4., 4.]]))
        # One image appears on opposite sides of multiple edges and through an RGB alias.
        a = np.concatenate([heldout, stitch.spatial_heldout('other-rgb', xy)])
        b = np.concatenate([stitch.spatial_heldout('third-rgb', xy), heldout])
        fit = ~(a | b)
        self.assertFalse(a[fit].any())
        self.assertFalse(b[fit].any())
        train_cells, test_cells = set(), set()
        for flags in (heldout, stitch.spatial_heldout('same-rgb-sha256', xy)):
            for point, flag in zip(xy, flags):
                (test_cells if flag else train_cells).add(tuple(np.floor(point/4).astype(int)))
        self.assertFalse(train_cells & test_cells)

    def test_depth_discontinuity_is_rejected_without_interpolated_anchor(self):
        depth = np.array([[1., 1., 4., 4.], [1., 1., 4., 4.]])
        points = np.repeat(depth[..., None], 3, axis=2)
        xy = [[.25, .5], [1.5, .5], [2.5, .5], [-1., .5], [float('nan'), .5]]
        sampled, z, valid = stitch.sample_native_surface(points, depth[..., None], xy, [4, 2])
        np.testing.assert_array_equal(valid, [True, False, True, False, False])
        np.testing.assert_array_equal(sampled[valid], [[1., 1., 1.], [4., 4., 4.]])
        np.testing.assert_array_equal(z[valid], [1., 4.])
        self.assertTrue(np.isnan(sampled[~valid]).all())
        self.assertTrue(np.isnan(z[~valid]).all())
        smooth = np.array([[1., 1.05], [1., 1.05]])
        _, _, valid = stitch.sample_native_surface(np.repeat(smooth[..., None], 3, 2), smooth, [[.5, .5]], [2, 2])
        self.assertTrue(valid[0])
        for bad in (0., -1., np.nan):
            depth[0, 0] = bad
            _, _, valid = stitch.sample_native_surface(points, depth, [[.25, .5]], [4, 2])
            self.assertFalse(valid[0])

    def test_every_gate_has_explicit_reason_and_unchanged_boundary(self):
        metrics = dict(fit_median=.03, fit_p90=.10, heldout_median=.03, heldout_p90=.10,
                       heldoutCrossReprojectionNative=dict(median=8., p90=24., positive_fraction=.95),
                       sameCaptureCameraChecks=[dict(pairID=7, centre_distance_over_scene_extent=.15, rotation_degrees=8.)])
        self.assertEqual(stitch.gate_failures(metrics), [])
        metrics.update(fit_median=.031, fit_p90=.11, heldout_median=.031, heldout_p90=.11)
        metrics['heldoutCrossReprojectionNative'].update(median=8.1, p90=24.1, positive_fraction=.94)
        metrics['sameCaptureCameraChecks'][0].update(centre_distance_over_scene_extent=.16, rotation_degrees=8.1)
        failures = stitch.gate_failures(metrics)
        self.assertEqual(len(failures), 9)
        self.assertTrue(any('same_capture_pair_7_rotation_degrees' in f for f in failures))
        self.assertTrue(any('heldout_cross_reprojection_native_median' in f for f in failures))
        metrics['fit_median'] = np.nan
        self.assertTrue(any('fit_median=nan' in f for f in stitch.gate_failures(metrics)))

    def test_historical_stitching_evidence_cannot_be_overwritten(self):
        with patch.object(Path, 'exists', return_value=True):
            with self.assertRaisesRegex(ValueError, 'historical'):
                stitch.automatic_edges(Path('/unused'), {})

    def test_positive_rigid_sim3_and_rank(self):
        rng = np.random.default_rng(23)
        source = rng.normal(size=(100, 3))
        M = np.eye(4)
        angle = .4
        M[:3, :3] = 1.7*np.array([[np.cos(angle), -np.sin(angle), 0], [np.sin(angle), np.cos(angle), 0], [0, 0, 1]])
        M[:3, 3] = [.3, -.2, 1.]
        fit = stitch.fit_sim3(source, stitch.transform(M, source))
        np.testing.assert_allclose(fit, M, atol=1e-12)
        self.assertGreater(stitch.scale_of(fit), 0)
        self.assertAlmostEqual(np.linalg.det(fit[:3, :3]/stitch.scale_of(fit)), 1.)
        line = np.array([[i, 0, 0] for i in range(10)])
        with self.assertRaises(ValueError):
            stitch.fit_sim3(line, line)
        plane = source.copy(); plane[:, 2] = 0
        np.testing.assert_allclose(stitch.transform(stitch.fit_sim3(plane, stitch.transform(M, plane)), plane),
                                   stitch.transform(M, plane), atol=1e-12)

    def test_robust_fit_excludes_outliers(self):
        rng = np.random.default_rng(12)
        b = rng.normal(size=(100, 3))
        M = np.eye(4); M[:3, :3] *= 1.4; M[:3, 3] = [.2, .5, -.1]
        a = stitch.transform(M, b)
        a[:20] += rng.normal(size=(20, 3))*3
        fit, error = stitch.robust_sim3(a, b, np.full(100, 4.), np.full(100, 3.))
        np.testing.assert_allclose(fit, M, atol=1e-10)
        self.assertGreater(np.median(error[:20]), .1)
        self.assertLess(np.median(error[20:]), 1e-10)

    def test_state_is_not_unverified_capture(self):
        edges = [dict(videoId='a', **{'from': 's0', 'to': 's1'}),
                 dict(videoId='b', **{'from': 's1', 'to': 's2'}),
                 dict(videoId='excluded', **{'from': 's0', 'to': 's1'})]
        states = stitch.endpoint_states(edges, {'a', 'b'})
        self.assertEqual(states[('a', 7)] & states[('b', 0)], {'s1'})
        self.assertNotIn(('excluded', 0), states)
        self.assertTrue(stitch.same_capture(.02, 1., 80))
        self.assertFalse(stitch.same_capture(.2, 1., 80))
        self.assertFalse(stitch.same_capture(.02, 80., 80))
        self.assertFalse(stitch.same_capture(.02, 1., 3))

    def test_shared_xyz_loop_refinement_fixed_gauge(self):
        rng = np.random.default_rng(2300)
        world = rng.normal(size=(50, 3)) + [0, 0, 5]
        true = {v: np.eye(4) for v in ('a', 'b', 'c')}
        true['b'][:3, :3] *= 1.3; true['b'][:3, 3] = [.4, -.2, .1]
        true['c'][:3, :3] *= .8; true['c'][:3, 3] = [-.3, .3, .2]
        tracks = [[dict(videoId=v, point=stitch.transform(np.linalg.inv(true[v]), X), depth=5.)
                   for v in true] for X in world]
        initial = {v: t.copy() for v, t in true.items()}
        initial['b'][:3, 3] += [.1, -.1, .15]
        initial['c'][:3, 3] += [-.2, .05, -.1]
        refined, shared, history = stitch.refine_tracks(list(true), initial, 'a', tracks, iterations=40)
        np.testing.assert_array_equal(refined['a'], np.eye(4))
        self.assertEqual(shared.shape, (50, 3))
        self.assertLess(history[-1]['median_relative_residual'], history[0]['median_relative_residual']/100)
        np.testing.assert_allclose(shared, world, atol=1e-5)
        for v in true:
            np.testing.assert_allclose(refined[v], true[v], atol=1e-5)
        edges = [dict(videos=['a', 'b']), dict(videos=['b', 'c'])]
        self.assertEqual(stitch.components(['a', 'b', 'c', 'd'], edges), [['a', 'b', 'c'], ['d']])
        with self.assertRaises(ValueError):
            stitch.initial_transforms(['a', 'd'], [])

    def test_heldout_does_not_enter_shared_tracks(self):
        table = dict(aInput=np.array([0, 0]), bInput=np.array([1, 1]),
                     aFeature=np.array([10, 11]), bFeature=np.array([20, 21]),
                     aPoint=np.array([[1., 2, 3], [4., 5, 6]]), bPoint=np.array([[1., 2, 3], [4., 5, 6]]),
                     aDepth=np.array([3., 6]), bDepth=np.array([3., 6]),
                     nativeXYA=np.array([[20., 30], [40., 50]]), nativeXYB=np.array([[20., 30], [40., 50]]))
        inputs = [dict(videoId='a'), dict(videoId='b')]
        edges = [dict(videos=['a', 'b'], accepted=True, fitInlierRows=[0], heldoutRows=[1])]
        tracks = stitch.make_tracks(['a', 'b'], edges, table, inputs)
        self.assertEqual(len(tracks), 1)
        self.assertEqual({o['featureId'] for o in tracks[0]}, {int(stitch.canonical_feature_ids([[20., 30.]])[0])})
        table.update(aHeldout=np.array([True, False]), bHeldout=np.array([False, False]))
        self.assertEqual(stitch.make_tracks(['a', 'b'], edges, table, inputs), [])

    def test_conflicting_track_unions_rejected_and_duplicate_pixels_collapsed(self):
        # Two valid A-B tracks must not merge through a cross-link to a second A pixel.
        # Last row replays the same pixels with different historical SIFT orientation IDs.
        table = dict(aInput=np.array([0, 0, 0, 0]), bInput=np.array([1, 1, 1, 1]),
                     aFeature=np.array([10, 11, 10, 999]), bFeature=np.array([20, 21, 21, 998]),
                     nativeXYA=np.array([[17.63752365, 121.48912811], [19.54903412, 122.90713501],
                                         [17.63752365, 121.48912811], [17.63752365, 121.48912811]]),
                     nativeXYB=np.array([[25., 121.], [30., 122.], [30., 122.], [25., 121.]]),
                     aPoint=np.ones((4, 3)), bPoint=np.ones((4, 3)), aDepth=np.ones(4), bDepth=np.ones(4))
        edges = [dict(videos=['a', 'b'], accepted=True, fitInlierRows=[0, 1, 2, 3])]
        tracks = stitch.make_tracks(['a', 'b'], edges, table, [dict(videoId='a'), dict(videoId='b')])
        self.assertEqual(len(tracks), 2)
        self.assertEqual([len(t) for t in tracks], [2, 2])
        signatures = set()
        for track in tracks:
            self.assertEqual(len({o['inputIndex'] for o in track}), len(track))
            signature = tuple(sorted((o['inputIndex'], o['featureId']) for o in track))
            self.assertNotIn(signature, signatures)
            signatures.add(signature)
            self.assertTrue(all(len(o['linkedObservationKeys']) == 1 for o in track))

    @unittest.skipUnless(os.environ.get('SELECTED_STITCH_ARTIFACT'), 'opt-in artifact audit; unversioned evidence is historical, not leakage-free')
    def test_actual_artifact_integrity(self):
        from PIL import Image
        output = Path(os.environ['SELECTED_STITCH_ARTIFACT'])
        manifest = json.loads((output / 'manifest.json').read_text())
        report = json.loads((output / 'run.json').read_text())
        current_evidence = report.get('evidenceHandling', {}).get('version') == stitch.EVIDENCE_VERSION
        self.assertEqual(report['successfulVideos'], 34)
        self.assertEqual(report['observations'], 272)
        self.assertEqual(stitch.shared.sha(stitch.shared.PROJECT), manifest['projectSHA256'])
        registry = {v['id']: v for v in json.loads(stitch.shared.GRAPH.read_text())['videos']}
        for video in manifest['selectedVideos']:
            self.assertEqual(stitch.shared.sha(registry[video]['sourcePath']), registry[video]['sourceSHA256'])
        represented = []
        edges = json.loads((output / 'automatic-edges.json').read_text())
        with np.load(output / 'automatic-observations.npz') as observations:
            for edge in edges:
                fit = np.array(edge['fitRows'], dtype=int)
                self.assertFalse(observations['aHeldout'][fit].any())
                self.assertFalse(observations['bHeldout'][fit].any())
                self.assertFalse(set(edge['fitRows']) & set(edge['heldoutRows']))
        with np.load(output / 'automatic-observations.npz') as observations:
            table = {k: observations[k] for k in observations.files}
        recorded_holdout = {}
        for side in ('a', 'b'):
            for i, feature, heldout in zip(table[side+'Input'], table[side+'Feature'], table[side+'Heldout']):
                recorded_holdout[(int(i), int(feature))] = bool(heldout)
        if current_evidence:
            inputs = json.loads((output / 'automatic-inputs.json').read_text())
            for side in ('a', 'b'):
                np.testing.assert_array_equal(table[side+'Feature'],
                    stitch.canonical_feature_ids(table['nativeXY'+side.upper()]))
                for i in np.unique(table[side+'Input']):
                    rows = table[side+'Input'] == i
                    np.testing.assert_array_equal(table[side+'Heldout'][rows],
                        stitch.spatial_heldout(inputs[i]['aliases'][0]['rgbSHA256'], table['nativeXY'+side.upper()][rows]))
        for component in report['components']:
            folder = Path(component['output'])
            cm = json.loads((folder / 'manifest.json').read_text())
            transforms = json.loads((folder / 'transforms.json').read_text())
            cameras = json.loads((folder / 'cameras.json').read_text())['cameras']
            self.assertEqual(cameras[0]['sample']['sourceFrame'], 1000)
            self.assertEqual(len({c['sample']['sourceFrame'] for c in cameras}), len(cameras))
            expected_points, expected_colors, expected_indices = [], [], []
            raw_points, raw_depths = {}, {}
            for video in cm['selectedVideos']:
                represented.append(video)
                clip = output / 'clips' / video
                local = json.loads((clip / 'manifest.json').read_text())
                run = json.loads((clip / 'run.json').read_text())
                self.assertTrue(all(run['finite_arrays'].values()))
                self.assertEqual(run['positive_depth_fraction'], 1.)
                self.assertEqual(len(local['inputs']), 8)
                self.assertEqual([s['sourceVideoFrame'] for s in local['inputs']], stitch.uniform_frames(registry[video]['frameCount']))
                M = np.array(transforms[video]['matrix'])
                self.assertGreater(stitch.scale_of(M), 0)
                start = len(expected_indices)*8
                with np.load(clip / 'predictions.npz') as raw, np.load(clip / 'cloud.npz') as cloud:
                    raw_points[video] = raw['pts3d']
                    raw_depths[video] = raw['depth_z']
                    valid = np.isfinite(raw['pts3d']).all(-1) & np.any(raw['rgb'] != 0, axis=-1)
                    np.testing.assert_array_equal(cloud['vertices'], raw['pts3d'][valid])
                    np.testing.assert_array_equal(cloud['colors'], raw['rgb'][valid])
                    expected_points.append(stitch.transform(M, cloud['vertices']).astype(np.float32))
                    expected_colors.append(cloud['colors'])
                    expected_indices.append(cloud['input_indices']+np.uint32(start))
                    for slot, sample in enumerate(local['inputs']):
                        path = clip / sample['file']
                        self.assertEqual(stitch.shared.sha(path), sample['aliases'][0]['pngSHA256'])
                        with Image.open(path) as image:
                            digest = stitch.shared.hashlib.sha256(np.asarray(image.convert('RGB')).tobytes()).hexdigest()
                        self.assertEqual(digest, sample['aliases'][0]['rgbSHA256'])
                        camera = cameras[start+slot]
                        np.testing.assert_array_equal(camera['intrinsics'], raw['intrinsics'][slot])
                        pose = np.array(camera['cam2world'])
                        np.testing.assert_allclose(pose[:3, 3], stitch.transform(M, raw['camera_poses'][slot, :3, 3]), atol=1e-7)
                        np.testing.assert_allclose(pose[:3, :3], M[:3, :3]/stitch.scale_of(M) @ raw['camera_poses'][slot, :3, :3], atol=1e-7)
            with np.load(folder / 'cloud.npz') as cloud:
                np.testing.assert_array_equal(cloud['vertices'], np.concatenate(expected_points))
                np.testing.assert_array_equal(cloud['colors'], np.concatenate(expected_colors))
                np.testing.assert_array_equal(cloud['input_indices'], np.concatenate(expected_indices))
            anchor_data = json.loads((folder / 'automatic-anchors.json').read_text())['anchors']
            self.assertEqual(len({a['id'] for a in anchor_data}), len(anchor_data))
            for anchor in anchor_data:
                if current_evidence:
                    self.assertEqual(len({o['inputIndex'] for o in anchor['observations']}), len(anchor['observations']))
                X = np.array(anchor['worldXYZ'])
                for obs in anchor['observations']:
                    if current_evidence:
                        sample = inputs[obs['inputIndex']]
                        self.assertFalse(stitch.spatial_heldout(sample['aliases'][0]['rgbSHA256'], [obs['nativeXY']])[0])
                    else:
                        # Historical descriptor splits can be audited as recorded, not certified spatially independent.
                        self.assertFalse(recorded_holdout[(obs['inputIndex'], obs['featureId'])])
                    video = obs['videoId']
                    samples = json.loads((output / 'clips' / video / 'manifest.json').read_text())['inputs']
                    slot = next(i for i, s in enumerate(samples) if s['sourceVideoFrame'] == obs['sourceVideoFrame'])
                    if current_evidence:
                        sampled, _, valid = stitch.sample_native_surface(raw_points[video][slot], raw_depths[video][slot], [obs['nativeXY']], [320, 240])
                    else:
                        sampled, valid = stitch.shared.bilinear_native(raw_points[video][slot], [obs['nativeXY']], [320, 240])
                    self.assertTrue(valid[0])
                    np.testing.assert_allclose(sampled[0], obs['localRawPoint'], atol=1e-6, rtol=1e-6)
                    M = np.array(transforms[video]['matrix'])
                    p = stitch.transform(M, obs['localRawPoint'])
                    np.testing.assert_array_equal(p, obs['transformedPoint'])
                    expected = np.linalg.norm(p-X)/(stitch.scale_of(M)*obs['depth'])
                    self.assertAlmostEqual(float(expected), obs['relativeResidual'], places=12)
            for edge in edges:
                if not edge['accepted'] or not set(edge['videos']).issubset(cm['selectedVideos']):
                    continue
                a, b = edge['videos']
                M = np.linalg.inv(np.array(transforms[a]['matrix'])) @ np.array(transforms[b]['matrix'])
                rows = np.array(edge['heldoutRows'], dtype=int)
                errors = stitch.relative_errors(M, *(table[k][rows] for k in ('aPoint', 'bPoint', 'aDepth', 'bDepth')))
                np.testing.assert_allclose(errors, edge['global']['heldoutErrors'], atol=1e-12)
                self.assertLessEqual(np.median(errors), .03)
                self.assertLessEqual(np.percentile(errors, 90), .10)
        self.assertEqual(sorted(represented), sorted(manifest['selectedVideos']))
        self.assertEqual(len(represented), 34)

    def test_eight_uniform_frames(self):
        self.assertEqual(stitch.uniform_frames(20), [0, 3, 5, 8, 11, 14, 16, 19])
        self.assertEqual(stitch.uniform_frames(40), [0, 6, 11, 17, 22, 28, 33, 39])
        for n in (20, 25, 40, 100):
            f = stitch.uniform_frames(n)
            self.assertEqual(len(set(f)), 8)
            self.assertEqual([f[0], f[-1]], [0, n-1])
        with self.assertRaises(ValueError):
            stitch.uniform_frames(19)


if __name__ == '__main__':
    unittest.main()

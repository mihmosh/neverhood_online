import os
from pathlib import Path
import unittest

import numpy as np

from world_hybrid_prior import apply_model, bilinear, camera_pose, digest, read_json, resize_matrix, unproject
from world_neighborhood_prior import calibrate_nested, landmark_split, plan_sources, quality


class PriorTests(unittest.TestCase):
    def test_global_split_stable(self):
        splits = [landmark_split(i) for i in range(1000)]
        self.assertEqual(set(splits), {'inner_fit', 'inner_select', 'outer_test'})
        self.assertEqual(splits, [landmark_split(i) for i in range(1000)])
        self.assertTrue(150 < splits.count('outer_test') < 250)

    def test_outer_targets_cannot_change_model_or_selection(self):
        raw = np.linspace(1., 5., 200)
        target = 1/(.4/raw+.05)
        splits = np.array([landmark_split(i) for i in range(len(raw))])
        a, chosen_a = calibrate_nested(raw, target, splits, raw.reshape(10, 20))
        changed = target.copy()
        changed[splits == 'outer_test'] *= 1000
        b, chosen_b = calibrate_nested(raw, changed, splits, raw.reshape(10, 20))
        self.assertEqual(chosen_a, chosen_b)
        for ma, mb in zip(a, b):
            for key in ('scale', 'a', 'b', 'minimum_denominator', 'inner_fit', 'inner_select'):
                self.assertEqual(ma.get(key), mb.get(key))
            full = apply_model(raw, ma)
            self.assertTrue(np.isfinite(full).all() and (full > 0).all())

    def test_insufficient_fit_rejected(self):
        with self.assertRaises(ValueError):
            calibrate_nested([1, 2], [3, 4], ['inner_fit', 'outer_test'], np.ones((2, 2)))

    def test_first_sha_source_wins(self):
        union = [{'sha256': 'a', 'file': '020c1001-frame-000.png', 'aliases': [{'clip': '020c1001', 'frame': 0}]}]
        docs = [{'samples': [{'sha256': 'a', 'sourceFrame': 0, 'file': 'a.png'}]}]*2
        plan = plan_sources(union, docs, [Path('/tmp/kilo/first'), Path('/tmp/kilo/second')])
        self.assertTrue(plan[0]['source']['run'].endswith('/first'))
        self.assertEqual(plan[0]['sample']['sourceFrame'], 0)

    @unittest.skipUnless(os.environ.get('NEIGHBORHOOD_PRIOR_RUN'), 'Set NEIGHBORHOOD_PRIOR_RUN for artifact audit')
    def test_actual_artifacts(self):
        root = Path(os.environ['NEIGHBORHOOD_PRIOR_RUN'])
        metadata, report = read_json(root/'run.json'), read_json(root/'calibration.json')
        self.assertTrue(metadata['inputs_unchanged'])
        for path, sha in metadata['source_sha256'].items():
            self.assertEqual(digest(path), sha)
        for name, desc in metadata['artifacts'].items():
            self.assertEqual(digest(root/name), desc['sha256'])
        self.assertEqual(len(metadata['samples']), 53)
        self.assertEqual(report['rejected_views'], 0)
        self.assertEqual({s['sourceFrame'] for s in metadata['heldout']}, set(range(11, 16)))
        self.assertTrue({s['sha256'] for s in metadata['samples']}.isdisjoint(s['sha256'] for s in metadata['heldout']))
        with np.load(root/'predictions.npz', allow_pickle=False) as z:
            arrays = {k: z[k] for k in z.files}
        self.assertEqual(arrays['depth_z'].shape, (53, 252, 336, 1))
        self.assertTrue(np.isfinite(arrays['depth_z']).all() and (arrays['depth_z'] > 0).all())
        self.assertEqual(arrays['source_frames'].tolist(), [s['sourceFrame'] for s in metadata['samples']])
        sfm = Path(metadata['source_sfm'])
        cams = {c['image']: c for c in read_json(sfm/'cameras.json')['cameras']}
        sparse = {p['id']: p for p in read_json(sfm/'points.json')}
        resize = resize_matrix([320, 240], [336, 252])
        splits = {}
        outer_pred, outer_target = [], []
        for i, (sample, row) in enumerate(zip(metadata['samples'], report['frames'])):
            self.assertEqual(row['status'], 'calibrated')
            cam = cams[sample['sfm_image']]
            self.assertTrue(np.array_equal(arrays['camera_poses'][i], camera_pose(cam)))
            self.assertTrue(np.array_equal(arrays['intrinsics'][i], resize @ cam['K']))
            d = arrays['depth_z'][i, ..., 0]
            model = row['models'][row['chosen_index']]
            np.testing.assert_allclose(d, apply_model(arrays['raw_depth_z'][i, ..., 0].astype(float), model), rtol=1e-7)
            np.testing.assert_allclose(arrays['pts3d_cam'][i, ..., 2], d, rtol=0, atol=0)
            np.testing.assert_allclose(arrays['pts3d_cam'][i], unproject(d, arrays['intrinsics'][i], np.eye(4)), rtol=2e-7, atol=1e-5)
            np.testing.assert_allclose(arrays['pts3d'][i], unproject(d, arrays['intrinsics'][i], arrays['camera_poses'][i]), rtol=2e-7, atol=1e-5)
            for o in row['observations']:
                self.assertEqual(landmark_split(o['point_id']), o['split'])
                self.assertEqual(splits.setdefault(o['point_id'], o['split']), o['split'])
                target_z = (np.array(cam['R']) @ sparse[o['point_id']]['xyz'] + cam['t'])[2]
                self.assertAlmostEqual(target_z, o['sfm_depth_z'])
                sampled = bilinear(arrays['raw_depth_z'][i, ..., 0], o['xy_processed'])
                self.assertEqual(sampled, o['raw_prior_depth_z'])
                if o['split'] == 'outer_test':
                    outer_pred.append(float(apply_model(np.array(o['raw_prior_depth_z']), model)))
                    outer_target.append(o['sfm_depth_z'])
        self.assertEqual(quality(outer_pred, outer_target), report['pooled_sparse_quality']['outer_test']['selected'])
        for source in metadata['source_prior_runs']:
            with np.load(Path(source)/'predictions.npz', allow_pickle=False) as archive:
                raw = {k: archive[k] for k in ('depth_z', 'rgb', 'conf', 'non_ambiguous_mask')}
            for i, reference in enumerate(metadata['source_references']):
                if reference['run'] != source:
                    continue
                j = reference['index']
                for key in ('rgb', 'conf', 'non_ambiguous_mask'):
                    self.assertTrue(np.array_equal(arrays[key][i], raw[key][j]))
                self.assertTrue(np.array_equal(arrays['raw_depth_z'][i], raw['depth_z'][j]))
        evaluation = read_json(root/'heldout-evaluation.json')
        self.assertEqual(evaluation['input_run_sha256'], digest(root/'run.json'))
        self.assertTrue(evaluation['reuse_not_new_independent_test'])
        self.assertEqual(len(evaluation['frames']), 5)
        for frame in evaluation['frames']:
            self.assertFalse(set(frame['fit_ids']) & set(frame['test_ids']))
            cam = cams[frame['sample']['file']]
            self.assertEqual(frame['world_to_camera_rotation'], cam['R'])
            self.assertEqual(frame['world_to_camera_translation'], cam['t'])
            np.testing.assert_allclose(frame['intrinsics'], resize @ cam['K'])
            X = np.array(frame['points3d']) @ np.array(cam['R']).T + cam['t']
            q = X @ np.array(cam['K']).T
            uv = np.array([o['xy'] for o in frame['correspondences']])
            err = np.linalg.norm(q[:, :2]/q[:, 2:]-uv, axis=1)
            np.testing.assert_allclose(err, [o['error_px'] for o in frame['correspondences']], rtol=1e-7, atol=1e-6)
        print({'views': len(metadata['samples']), 'positive_pixels': report['positive_depth_pixels'],
               'models': report['selected_models'], 'outer': report['pooled_sparse_quality']['outer_test'],
               'cross_clip_outer': report['cross_clip_landmark_quality']['outer_test'],
               'depth_range': report['depth_min_max'], 'peak_rss_mib': metadata['peak_rss_mib']})


if __name__ == '__main__':
    unittest.main()

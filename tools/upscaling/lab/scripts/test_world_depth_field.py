import os
from pathlib import Path
import unittest

import numpy as np

from world_depth_field import SETTINGS, reliability, solve_field
from world_hybrid_prior import bilinear, digest, read_json, unproject
from world_neighborhood_prior import landmark_split, quality


def observation(x, y, target, pid=1, split='inner_fit'):
    return {'xy_processed': [x, y], 'sfm_depth_z': target, 'point_id': pid,
            'split': split, 'reliable': True, 'anchor_quality': 1.}


class FieldTests(unittest.TestCase):
    def test_foreground_corrected_without_background_bleed(self):
        z = np.full((24, 32), 6.)
        z[:, :16] = 2.4
        rgb = np.zeros((24, 32, 3), np.uint8)
        rgb[:, :16, 0] = 220
        rgb[:, 16:, 1] = 220
        rows = [observation(x, y, 2., i) for i, (x, y) in enumerate(( (x, y) for x in (3, 7, 11) for y in (3, 8, 13, 18, 22)))]
        r, weights, supported, diagnostic = solve_field(z, rgb, rows)
        after = z*np.exp(r)
        self.assertLess(np.median(np.abs(after[:, :16]-2.)), .02)
        np.testing.assert_array_equal(after[:, 16:], z[:, 16:])
        self.assertFalse(supported[:, 16:].any())
        self.assertEqual(diagnostic['anchors'], len(rows))

    def test_unsupported_view_preserves_prior(self):
        z = np.full((10, 12), 3.)
        r, weights, supported, diagnostic = solve_field(z, np.zeros((10, 12, 3), np.uint8), [])
        self.assertEqual(diagnostic['status'], 'unchanged_no_reliable_inner_fit')
        np.testing.assert_array_equal(r, 0)
        self.assertFalse(supported.any())

    def test_outlier_robust_and_positive_bound(self):
        z = np.full((20, 20), 2.)
        rgb = np.full((20, 20, 3), 100, np.uint8)
        rows = [observation(10, 10, 2., i) for i in range(10)] + [observation(10, 10, 200., 11)]
        r, _, _, d = solve_field(z, rgb, rows)
        self.assertLess(abs(r[10, 10]), .03)
        self.assertGreater(d['sweeps'][-1]['downweighted_anchors'], 0)
        bound, _, _, _ = solve_field(z, rgb, [observation(10, 10, 2000.)])
        self.assertLessEqual(np.abs(bound).max(), np.log(2.))
        self.assertTrue(np.isfinite(z*np.exp(bound)).all())
        self.assertTrue((z*np.exp(bound) > 0).all())

    def test_outer_and_selection_targets_cannot_affect_field(self):
        z = np.full((18, 20), 3.)
        rgb = np.full((18, 20, 3), 100, np.uint8)
        fit = [observation(5, 5, 2.8), observation(12, 12, 2.9, 2)]
        others = [observation(8, 8, 3., 3, 'outer_test'), observation(10, 10, 3., 4, 'inner_select')]
        a = solve_field(z, rgb, fit+others)[0]
        for o in others:
            o['sfm_depth_z'] *= 1000
        b = solve_field(z, rgb, fit+others)[0]
        np.testing.assert_array_equal(a, b)

    def test_reliability_reports_edges_and_track_quality(self):
        z = np.ones((12, 12)); z[:, 6:] = 3
        p = {'observations': [1, 2], 'max_parallax_deg': 1.}
        reasons = reliability(z, [5, 5], p, 2., SETTINGS)
        self.assertEqual(set(reasons), {'short_track', 'low_parallax', 'high_reprojection_error', 'depth_edge_ambiguous'})

    @unittest.skipUnless(os.environ.get('DEPTH_FIELD_RUN'), 'Set DEPTH_FIELD_RUN for persisted audit')
    def test_actual_artifacts(self):
        root = Path(os.environ['DEPTH_FIELD_RUN'])
        run, report = read_json(root/'run.json'), read_json(root/'field-report.json')
        for path, h in run['source_sha256'].items():
            self.assertEqual(digest(path), h)
        for path, desc in run['artifacts'].items():
            self.assertEqual(digest(root/path), desc['sha256'])
        with np.load(root/'predictions.npz', allow_pickle=False) as z:
            arrays = {k: z[k] for k in z.files}
        with np.load(Path(run['source_prior'])/'predictions.npz', allow_pickle=False) as z:
            for key in ('rgb', 'conf', 'non_ambiguous_mask', 'intrinsics', 'camera_poses', 'source_frames', 'raw_depth_z'):
                self.assertTrue(np.array_equal(arrays[key], z[key]), key)
            np.testing.assert_array_equal(arrays['pre_field_depth_z'], z['depth_z'])
        self.assertEqual(arrays['depth_z'].shape, (53, 252, 336, 1))
        self.assertTrue(np.isfinite(arrays['depth_z']).all() and (arrays['depth_z'] > 0).all())
        cap = SETTINGS['maximum_abs_log_correction']
        self.assertLessEqual(np.abs(arrays['log_depth_correction']).max(), cap+1e-7)
        np.testing.assert_allclose(arrays['depth_z'], arrays['pre_field_depth_z']*np.exp(arrays['log_depth_correction']), rtol=3e-7)
        pred_before, pred_after, target = [], [], []
        point_splits = {}
        points = {p['id']: p for p in read_json(Path(run['source_sfm'])/'points.json')}
        transform = np.array(run['resolution']['pixel_center_matrix'])
        for i, frame in enumerate(report['frames']):
            rows = frame['observations']
            fit = [o for o in rows if o['split'] == 'inner_fit' and o['reliable']]
            self.assertEqual(frame['solver']['anchors'], len(fit))
            if fit:
                self.assertEqual(frame['solver']['anchor_point_ids'], [o['point_id'] for o in fit])
                self.assertTrue(all(s['linear_relative_residual'] < 1e-7 for s in frame['solver']['sweeps']))
            depth = arrays['depth_z'][i, ..., 0]
            np.testing.assert_allclose(arrays['pts3d_cam'][i], unproject(depth, arrays['intrinsics'][i], np.eye(4)), rtol=2e-7, atol=1e-5)
            np.testing.assert_allclose(arrays['pts3d'][i], unproject(depth, arrays['intrinsics'][i], arrays['camera_poses'][i]), rtol=2e-7, atol=1e-5)
            unsupported = ~arrays['field_anchor_supported_component'][i]
            np.testing.assert_array_equal(arrays['log_depth_correction'][i, ..., 0][unsupported], 0.)
            for o in rows:
                self.assertEqual(o['split'], landmark_split(o['point_id']))
                self.assertEqual(point_splits.setdefault(o['point_id'], o['split']), o['split'])
                self.assertEqual(o['reliable'], not o['excluded_reasons'])
                point = points[o['point_id']]
                self.assertEqual(reliability(arrays['pre_field_depth_z'][i, ..., 0], o['xy_processed'], point,
                                             o['sfm_reprojection_error_native_px'], SETTINGS), o['excluded_reasons'])
                inverse = np.linalg.inv(arrays['camera_poses'][i])
                local = inverse[:3, :3] @ point['xyz'] + inverse[:3, 3]
                self.assertAlmostEqual(float(local[2]), o['sfm_depth_z'])
                K_native = np.linalg.solve(transform, arrays['intrinsics'][i])
                projected = K_native @ local
                reprojection = np.linalg.norm(projected[:2]/projected[2]-o['xy_native'])
                self.assertAlmostEqual(float(reprojection), o['sfm_reprojection_error_native_px'], places=6)
                self.assertAlmostEqual(o['before_depth_z'], bilinear(arrays['pre_field_depth_z'][i, ..., 0], o['xy_processed']))
                self.assertAlmostEqual(o['after_depth_z'], bilinear(depth, o['xy_processed']))
                if o['split'] == 'outer_test':
                    pred_before.append(o['before_depth_z']); pred_after.append(o['after_depth_z']); target.append(o['sfm_depth_z'])
        # Replay an actual full-resolution view after changing every non-fit target.
        changed = [dict(o) for o in report['frames'][0]['observations']]
        for o in changed:
            if o['split'] != 'inner_fit':
                o['sfm_depth_z'] *= 1000
        replay = solve_field(arrays['pre_field_depth_z'][0, ..., 0], arrays['rgb'][0], changed)[0]
        np.testing.assert_array_equal(replay.astype(np.float32), arrays['log_depth_correction'][0, ..., 0])
        self.assertEqual(quality(pred_before, target), report['all_sparse_quality']['outer_test']['before'])
        self.assertEqual(quality(pred_after, target), report['all_sparse_quality']['outer_test']['after'])
        evaluation = read_json(root/'heldout-evaluation.json')
        original = read_json(Path(run['source_prior'])/'heldout-evaluation.json')
        self.assertEqual(evaluation['input_run_sha256'], digest(root/'run.json'))
        self.assertEqual(evaluation['frames'], original['frames'])
        self.assertEqual(evaluation['intrinsics'], original['intrinsics'])
        self.assertEqual(run['samples'], read_json(Path(run['source_prior'])/'run.json')['samples'])
        print({'output': str(root), 'all_outer': report['all_sparse_quality']['outer_test'],
               'reliable_outer': report['reliable_sparse_quality']['outer_test'],
               'fit_anchors': report['fit_anchor_count'], 'clamped_pixels': report['clamped_pixels'],
               'peak_rss_mib': run['peak_rss_mib'], 'seconds': run['elapsed_seconds']})


if __name__ == '__main__':
    unittest.main()

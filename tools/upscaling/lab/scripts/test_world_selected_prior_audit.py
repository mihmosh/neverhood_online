"""Small synthetic tests; no cached source imagery or held-out pixels."""
from collections import defaultdict
import json
import os
from pathlib import Path
import unittest

import numpy as np

from world_selected_prior_audit import analyze_rows, assert_training, curvature, point_split, sample_depth


class PriorAuditTests(unittest.TestCase):
    def test_half_pixel_bilinear_sample(self):
        yy, xx = np.mgrid[:168, :224]
        depth = 100. + .01 * xx + .02 * yy
        xy = np.array([[100.3, 80.7], [200., 150.]])
        z, mapped, reasons = sample_depth(depth, np.ones((168, 224, 3), np.uint8), xy)
        np.testing.assert_allclose(mapped, (xy + .5) * .7 - .5)
        np.testing.assert_allclose(z, 100 + .01 * mapped[:, 0] + .02 * mapped[:, 1])
        self.assertTrue(all(reasons == 'accepted'))

    def test_black_mixed_invalid_and_boundary_are_rejected_without_clipping(self):
        rgb = np.ones((3, 3, 3), np.uint8)
        depth = np.ones((3, 3))
        _, _, reasons = sample_depth(depth, rgb, [[-.1, -.1]], native_wh=(3, 3))
        self.assertEqual(reasons[0], 'outside_bilinear_domain')
        depth[1, 1] = 1.1
        _, _, reasons = sample_depth(depth, rgb, [[.5, .5]], native_wh=(3, 3))
        self.assertEqual(reasons[0], 'mixed_depth_over_5percent')
        depth[:] = 1
        rgb[0, 0] = 0
        z, _, reasons = sample_depth(depth, rgb, [[.5, .5]], native_wh=(3, 3))
        self.assertEqual(reasons[0], 'pure_black_void')
        self.assertTrue(np.isnan(z[0]))

    def test_reserved_guard_checks_identity_and_exact_rgb_alias(self):
        with self.assertRaises(ValueError):
            assert_training('video', 3, ['a'], {('video', 3)}, set())
        with self.assertRaises(ValueError):
            assert_training('video', 4, ['a'], set(), {'a'})

    def rows(self):
        return [{'point_id': pid, 'split': point_split(pid), 'frame': frame,
                 'model_Z': 6., 'prior_Z': 2., 'reason': 'accepted'}
                for pid in range(1, 301) for frame in range(8)]

    def test_one_video_scale_and_physical_point_split(self):
        rows = self.rows()
        doc = analyze_rows(rows, range(8))
        self.assertAlmostEqual(doc['positive_whole_video_scale'], 3.)
        self.assertFalse(set(doc['fit_point_ids']) & set(doc['test_point_ids']))
        self.assertTrue(doc['one_scale_compatible'])
        self.assertLess(doc['test']['unique_landmarks']['p90'], 1e-14)

    def test_test_points_cannot_change_scale_and_drift_is_not_warped_away(self):
        rows = self.rows()
        for r in rows:
            if r['split'] == 'test':
                r['model_Z'] = 12.
        doc = analyze_rows(rows, range(8))
        self.assertAlmostEqual(doc['positive_whole_video_scale'], 3.)
        self.assertAlmostEqual(doc['test']['unique_landmarks']['median'], .5)
        self.assertFalse(doc['one_scale_compatible'])
        rows = self.rows()
        for r in rows:
            if r['frame'] == 7:
                r['prior_Z'] = 4.
        doc = analyze_rows(rows, range(8))
        self.assertAlmostEqual(doc['positive_whole_video_scale'], 3.)
        self.assertAlmostEqual(doc['per_frame'][7]['required_scale_over_whole_video_scale']['median'], .5)
        self.assertFalse(doc['one_scale_compatible'])

    def test_inverse_depth_plane_and_curvature_are_scale_invariant(self):
        yy, xx = np.mgrid[:168, :224]
        rgb = np.ones((168, 224, 3), np.uint8)
        K = np.array([[332., 0, 160], [0, 332., 120], [0, 0, 1.]])
        plane = 1. / (1 + .0003 * xx + .0002 * yy)
        a = curvature(plane, rgb, [40, 40, 180, 180], 3., K)
        self.assertLess(a['inverse_Z_plane_normalized_residual']['p90'], 1e-14)
        curved = plane * (1. + .2 * ((xx - 100) / 100) ** 2)
        a = curvature(curved, rgb, [40, 40, 180, 180], 3., K)
        b = curvature(curved, rgb, [40, 40, 180, 180], 30., K)
        self.assertGreater(a['inverse_Z_plane_normalized_residual']['p90'], .005)
        self.assertEqual(a['inverse_Z_plane_normalized_residual'], b['inverse_Z_plane_normalized_residual'])

    def test_saved_actual_audit_point_split_scale_residuals_and_pair_identity(self):
        if 'SELECTED_PRIOR_AUDIT_OUTPUT' not in os.environ:
            self.skipTest('Set SELECTED_PRIOR_AUDIT_OUTPUT for saved numerical artifact audit')
        out = Path(os.environ['SELECTED_PRIOR_AUDIT_OUTPUT'])
        report = json.loads((out / 'report.json').read_text())
        self.assertEqual(len(report['selectedVideos']), 34)
        self.assertTrue(report['source_inputs_unchanged'])
        self.assertFalse(report['policy']['heldout_frame_pixels_read'])
        global_fit, global_test = set(), set()
        pairs = 0
        for video in report['selectedVideos']:
            doc = json.loads((out / 'videos' / (video + '.json')).read_text())
            fit, test = set(doc['fit_point_ids']), set(doc['test_point_ids'])
            self.assertFalse(fit & test)
            global_fit.update(fit)
            global_test.update(test)
            ratios, test_errors = defaultdict(list), defaultdict(list)
            for row in doc['observations']:
                self.assertEqual(row['split'], point_split(row['point_id']))
                np.testing.assert_allclose(row['prior_xy'], (np.asarray(row['native_xy']) + .5) * .7 - .5)
                if row['reason'] != 'accepted':
                    continue
                if row['split'] == 'fit':
                    ratios[row['point_id']].append(np.log(row['model_Z'] / row['prior_Z']))
                error = abs(doc['positive_whole_video_scale'] * row['prior_Z'] / row['model_Z'] - 1.)
                self.assertAlmostEqual(error, row['absolute_relative_Z_error'], places=13)
                if row['split'] == 'test':
                    test_errors[row['point_id']].append(error)
            scale = np.exp(np.median([np.median(r) for r in ratios.values()]))
            self.assertAlmostEqual(scale, doc['positive_whole_video_scale'], places=12)
            errors = [np.median(v) for v in test_errors.values()]
            self.assertAlmostEqual(float(np.median(errors)), doc['test']['unique_landmarks']['median'], places=12)
            self.assertAlmostEqual(float(np.percentile(errors, 90)), doc['test']['unique_landmarks']['p90'], places=12)
            self.assertTrue(all(p['processed_RGB_exact'] for p in doc['source_pairs']))
            pairs += len(doc['source_pairs'])
        self.assertFalse(global_fit & global_test)
        self.assertEqual(pairs, 272)


if __name__ == '__main__':
    unittest.main()

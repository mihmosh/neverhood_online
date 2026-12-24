import os
from pathlib import Path
import unittest

import cv2
import numpy as np

from world_hybrid_prior import digest, read_json
from world_object_consistency import choose_candidate, cluster_points, fit_center, project, red_candidates
from world_sparse import stats


class ObjectTests(unittest.TestCase):
    def test_cap_not_larger_vertical_door_and_spots_filled(self):
        rgb = np.zeros((160, 320, 3), np.uint8)
        cv2.ellipse(rgb, (90, 50), (45, 15), 0, 0, 360, (240, 20, 20), -1)
        cv2.circle(rgb, (90, 50), 4, (240, 220, 150), -1)
        rgb[10:140, 240:285] = (240, 20, 20)
        raw, candidates = red_candidates(rgb)
        chosen = choose_candidate(candidates)
        self.assertLess(np.linalg.norm(np.array(chosen['center'])-[90, 50]), 1.)
        self.assertTrue(chosen['mask'][50, 90])
        self.assertFalse(raw[50, 90])

    def test_geometric_association_not_largest(self):
        rgb = np.zeros((160, 320, 3), np.uint8)
        cv2.ellipse(rgb, (80, 50), (50, 18), 0, 0, 360, (240, 20, 20), -1)
        cv2.ellipse(rgb, (250, 80), (30, 10), 0, 0, 360, (240, 20, 20), -1)
        _, candidates = red_candidates(rgb)
        chosen = choose_candidate(candidates, [250, 80])
        self.assertLess(np.linalg.norm(np.array(chosen['center'])-[250, 80]), 1.)

    def test_cropped_cap_flagged(self):
        rgb = np.zeros((100, 160, 3), np.uint8)
        cv2.ellipse(rgb, (-5, 40), (40, 18), 0, 0, 360, (240, 20, 20), -1)
        _, candidates = red_candidates(rgb)
        self.assertTrue(choose_candidate(candidates)['clipped'])

    def test_ray_fit_and_outlier_errors_retained(self):
        X = np.array([.2, -.3, 8.])
        K = np.array([[300., 0, 160], [0, 320., 120], [0, 0, 1.]])
        poses = np.repeat(np.eye(4)[None], 7, axis=0)
        poses[:, 0, 3] = np.linspace(-2, 2, len(poses))
        centers = np.array([project(X, K, pose)[0] for pose in poses])
        fitted, report = fit_center(centers, np.repeat(K[None], len(poses), axis=0), poses)
        np.testing.assert_allclose(fitted, X, atol=1e-8)
        centers[-1] += [80, 0]
        fitted, report = fit_center(centers, np.repeat(K[None], len(poses), axis=0), poses)
        self.assertEqual(len(report['all_errors_px']), 7)
        self.assertGreater(report['all_errors_px'][-1], 70)
        self.assertLess(np.median(report['all_errors_px']), 2.)
        self.assertLess(np.linalg.norm(fitted-X), .3)

    def test_zero_baseline_rejected_and_clusters_preserved(self):
        with self.assertRaises(ValueError):
            fit_center([[0, 0]]*3, [np.eye(3)]*3, [np.eye(4)]*3)
        points = [[0, 0, 0], [.01, 0, 0], [.02, 0, 0], [1, 0, 0], [1.01, 0, 0], [1.02, 0, 0], [10, 0, 0]]
        labels = cluster_points(points, .1)
        self.assertEqual(set(labels), {-1, 0, 1})
        self.assertEqual(labels[-1], -1)

    @unittest.skipUnless(os.environ.get('OBJECT_CONSISTENCY_RUN'), 'Set OBJECT_CONSISTENCY_RUN for persisted audit')
    def test_actual_artifacts(self):
        root = Path(os.environ['OBJECT_CONSISTENCY_RUN'])
        report, selections = read_json(root/'report.json'), read_json(root/'selections.json')
        self.assertTrue(report['inputs_unchanged'])
        for path, h in report['input_sha256'].items():
            self.assertEqual(digest(path), h)
        prediction = next(Path(p) for p in report['input_sha256'] if p.endswith('predictions.npz'))
        with np.load(prediction, allow_pickle=False) as archive:
            arrays = {k: archive[k] for k in ('rgb', 'depth_z', 'pre_field_depth_z', 'raw_depth_z', 'intrinsics', 'camera_poses')}
        with np.load(root/'masks.npz', allow_pickle=False) as archive:
            masks, raw = archive['cap_masks'], archive['raw_red_masks']
        self.assertEqual(masks.shape, (53, 252, 336))
        self.assertEqual(report['selected_views'], 53)
        self.assertEqual(report['centroid_fit_views'], 49)
        X = np.array(report['all_fit']['world_center'])
        errors = []
        for i, row in enumerate(selections):
            self.assertTrue(row['selected'])
            yy, xx = np.nonzero(masks[i])
            np.testing.assert_allclose([xx.mean(), yy.mean()], row['center'])
            expected_raw, _ = red_candidates(arrays['rgb'][i])
            np.testing.assert_array_equal(raw[i], expected_raw)
            uv, z = project(X, arrays['intrinsics'][i], arrays['camera_poses'][i])
            e = np.linalg.norm(uv-row['center'])
            self.assertAlmostEqual(float(e), row['reprojection_error_px'])
            self.assertAlmostEqual(float(z), row['target_center_z'])
            self.assertEqual(row['centroid_used_in_fit'], not row['clipped'])
            if row['centroid_used_in_fit']:
                errors.append(e)
            median = float(np.median(arrays['depth_z'][i, ..., 0][masks[i]]))
            self.assertEqual(median, row['depth_stages']['field']['median_z'])
            self.assertAlmostEqual(median/z, row['depth_stages']['field']['ratio_to_centroid_z'])
        self.assertEqual(stats(errors), report['all_fit']['all_reprojection_px'])
        tracks = read_json(root/'cap-tracks.json')
        self.assertEqual(len(tracks), report['cap_tracks'])
        expanded = np.stack([cv2.dilate(m.astype(np.uint8), np.ones((5,5), np.uint8)).astype(bool) for m in masks])
        for t in tracks:
            self.assertGreaterEqual(len(t['inside_cap_views']), 3)
            for o in t['inside_cap_views']:
                x, y = np.rint(o['xy_processed']).astype(int)
                self.assertTrue(expanded[o['index'], y, x])
                bbox = selections[o['index']]['bbox']
                np.testing.assert_allclose(o['normalized_cap_uv'], (np.array(o['xy_processed'])-bbox[:2])/bbox[2:])
        byid = {t['point_id']: t for t in tracks}
        for pair in report['cross_cluster_same_view_interior_pairs_within2px']:
            a, b = [byid[pid] for pid in pair['point_ids']]
            self.assertAlmostEqual(np.linalg.norm(np.array(pair['xy'][0])-pair['xy'][1]), pair['pixel_distance'])
            self.assertAlmostEqual(np.linalg.norm(np.array(a['xyz'])-b['xyz']), pair['world_distance'])
            self.assertLessEqual(pair['pixel_distance'], 2.)
        for name in ('cap-contact-1.png', 'cap-contact-2.png', 'cap-contact-3.png', 'cap-contact-4.png', 'cap-track-clusters.png'):
            self.assertTrue(cv2.imread(str(root/name)) is not None)
        print({'output': str(root), 'centroid': report['all_fit']['all_reprojection_px'],
               'condition': report['all_fit']['ray_condition_number'],
               'separation': report['large_cluster_separation'],
               'interior_cross_cluster_pairs': len(report['cross_cluster_same_view_interior_pairs_within2px']),
               'group_fits': [{'cluster': r['cluster'], 'views': len(r['indices']),
                    'center': r.get('fit', {}).get('world_center'), 'errors': r.get('fit', {}).get('all_reprojection_px')} for r in report['cluster_dominant_view_centroid_fits']]})


if __name__ == '__main__':
    unittest.main()

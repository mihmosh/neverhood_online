"""Conditional navigation prior tests; no heldout pixels or new feature work."""
import json
import os
from pathlib import Path
import unittest

import numpy as np
import pycolmap

import world_selected_nav_seed as nav
from world_selected_sfm_temporal import feature_bank, exclusions, RESERVED
from world_sparse import sha256


class NavigationSeedTests(unittest.TestCase):
    def synthetic(self, focal=410.):
        delta = 2 * np.pi / 81
        result, j = {}, 0
        for video, count in zip(nav.MAIN_CYCLE, [13, 14, 14, 13, 14, 13]):
            rows = []
            for t in range(count):
                alpha = np.linspace(-.25, .25, 40)
                pa = np.column_stack([160 + focal * np.tan(alpha), np.full(40, 120.)])
                pb = np.column_stack([160 + focal * np.tan(alpha - delta), np.full(40, 120.)])
                rows.append(dict(pa=pa, pb=pb, frames=[t, t + 1], image_ids=[j, j + 1]))
                j += 1
            result[video] = rows
        return result

    def test_native_ray_loop_recovers_conditional_not_arbitrary_focal(self):
        focal, report = nav.focal_from_loop(self.synthetic())
        self.assertAlmostEqual(focal, 410., places=7)
        self.assertAlmostEqual(report['summed_angle_rad'], 2 * np.pi, places=10)
        self.assertEqual(report['interval_count'], 81)
        self.assertLess(report['rotation_only_native_pixel_error']['max'], 1e-8)
        self.assertIn('INITIALIZATION ONLY', report['prior'])

    def test_opposite_pan_or_missing_interval_aborts_before_solve(self):
        rows = self.synthetic()
        row = rows[nav.MAIN_CYCLE[0]][0]
        row['pa'], row['pb'] = row['pb'], row['pa']
        with self.assertRaisesRegex(ValueError, 'contradicts'):
            nav.focal_from_loop(rows)
        row['pa'] = np.empty((0, 2))
        with self.assertRaisesRegex(ValueError, 'unsupported'):
            nav.focal_from_loop(rows)

    def test_no_root_in_declared_bracket_is_not_clamped_or_swept(self):
        with self.assertRaisesRegex(ValueError, 'No conditional full-loop focal root'):
            nav.focal_from_loop(self.synthetic(2000.))

    def test_right_positive_camera_rotation_moves_native_rays_left(self):
        R = nav.yaw_rotation(.2)
        np.testing.assert_allclose(R @ R.T, np.eye(3), atol=1e-12)
        self.assertAlmostEqual(np.linalg.det(R), 1.)
        self.assertAlmostEqual(nav.frame_yaw(R), .2)
        self.assertLess((R @ [0., 0., 1.])[0], 0.)

    def test_progress_is_image_driven_and_missing_intervals_are_explicit(self):
        rows = self.synthetic()[nav.MAIN_CYCLE[0]][:3]
        rows[1]['pa'] = rows[1]['pa'][:0]
        rows[1]['pb'] = rows[1]['pb'][:0]
        progress, total, missing = nav.monotone_progress(rows, 410., 1)
        self.assertEqual(missing, [[1, 2]])
        self.assertEqual(progress[0], 0.)
        self.assertEqual(progress[-1], 1.)
        self.assertTrue(np.all(np.diff(progress) >= 0))
        self.assertGreater(total, 0)

    def test_capture_equality_is_only_rotation_seed_not_translation_constraint(self):
        seed = {1: nav.yaw_rotation(.1), 2: nav.yaw_rotation(.2), 3: nav.yaw_rotation(1.)}
        result, report = nav.certified_seed_equality(seed, {1: 1, 2: 1, 3: 3})
        np.testing.assert_allclose(result[1], result[2])
        np.testing.assert_array_equal(result[3], seed[3])
        self.assertIn('translations NOT tied', report['policy'])
        self.assertIn('NOT constrained in final BA', report['policy'])

    @unittest.skipUnless(os.getenv('NAV_SEED_ARTIFACT'), 'set NAV_SEED_ARTIFACT for actual initialization/model audit')
    def test_actual_native_coordinates_tracks_focal_objective_and_winding(self):
        out = Path(os.environ['NAV_SEED_ARTIFACT'])
        report = json.loads((out / 'report.json').read_text())
        self.assertTrue(report['source_artifact_unchanged'])
        self.assertFalse(report['settings']['rotation_averaging'])
        self.assertEqual(report['unique_images'], 503)
        for p, h in json.loads((out / 'source-artifact-sha256.json').read_text()).items():
            self.assertEqual(sha256(Path(p)), h, p)
        before = feature_bank(nav.SOURCE / 'database.db')
        after = feature_bank(out / 'database.db')
        self.assertEqual(before[0], after[0])
        for i in before[0]:
            np.testing.assert_array_equal(before[1][i], after[1][i])
            np.testing.assert_array_equal(before[2][i], after[2][i])
        for pid, m in before[3].items():
            np.testing.assert_array_equal(after[3][pid], m)
        self.assertEqual(json.loads((nav.SOURCE / 'trusted-tracks.json').read_text()), json.loads((out / 'trusted-tracks.json').read_text()))
        snapshot = json.loads((out / 'source-snapshot.json').read_text())
        ids, hashes, _ = exclusions(RESERVED)
        self.assertTrue(all((a['videoId'], a['frame']) not in ids and a['rgbSHA256'] not in hashes for a in snapshot['observations']))
        focal = json.loads((out / 'native-loop-focal-prior.json').read_text())
        self.assertAlmostEqual(focal['summed_angle_rad'], 2 * np.pi, places=8)
        self.assertGreater(focal['focal_initial_px'], 160)
        self.assertLess(focal['focal_initial_px'], 1600)
        headings = json.loads((out / 'heading-initialization.json').read_text())
        main = next(c for c in headings['cycles'] if c['videos'] == nav.MAIN_CYCLE)
        self.assertEqual(main['winding'], 1)
        self.assertTrue(all(v > 0 for v in main['movie_yaw_degrees']))
        for component in report['components']:
            folder = out / component['path']
            ba = json.loads((folder / 'safe-bundle-report.json').read_text())
            self.assertEqual(ba['initial']['observations'], ba['final']['observations'])
            self.assertTrue(ba['final']['valid'])
            self.assertEqual(ba['final']['invalid_observations'], 0)
            self.assertLessEqual(ba['final']['cost'], ba['initial']['cost'])
            for iteration in ba['iterations']:
                if 'accepted_alpha' in iteration:
                    self.assertGreater(iteration['accepted_parameter_update'], ba['improvement_tolerances']['parameter_update'])
                    self.assertGreater(iteration['cost_decrease'], iteration['required_cost_decrease'])
            rec = pycolmap.Reconstruction(folder / 'model')
            self.assertEqual(len(rec.cameras), 1)
            camera = next(iter(rec.cameras.values()))
            np.testing.assert_array_equal(camera.params[1:], [160., 120.])
            self.assertGreater(camera.params[0], 0)
            for p in json.loads((folder / 'points.json').read_text()):
                self.assertEqual(len(p['observations']), len({o['image'] for o in p['observations']}))
                self.assertGreaterEqual(len({o['capture_group'] for o in p['observations']}), 3)
                for o in p['observations']:
                    image = rec.find_image_with_name(o['image'])
                    np.testing.assert_array_equal(o['xy'], after[1][image.image_id][o['keypoint'], :2])
                    q = image.cam_from_world() * p['xyz']
                    self.assertGreater(q[2], 0)
                    h = camera.calibration_matrix() @ q
                    error = float(np.linalg.norm(h[:2] / h[2] - o['xy']))
                    self.assertLessEqual(error, 3)
                    self.assertAlmostEqual(error, o['error_px'], places=8)
        self.assertTrue((out / 'heading-after-bundle.json').exists())


if __name__ == '__main__':
    unittest.main()

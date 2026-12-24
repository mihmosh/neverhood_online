"""Synthetic-only tests. Never open reconstruction databases or held-out pixels."""
import hashlib
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import numpy as np
import pycolmap
from scipy.spatial.transform import Rotation

from world_selected_safe_bundle import (
    _interpolate, _observations, _objective, _pose, _set_pose,
    safe_bundle_adjustment,
)


def synthetic(folder, model='SIMPLE_PINHOLE'):
    params = '200 160 120' if model == 'SIMPLE_PINHOLE' else '200 240 160 120'
    fy = 200 if model == 'SIMPLE_PINHOLE' else 240
    (folder / 'cameras.txt').write_text(f'1 {model} 320 240 {params}\n')
    (folder / 'rigs.txt').write_text('1 1 CAMERA 1\n')
    (folder / 'frames.txt').write_text(''.join(
        f'{iid} 1 1 0 0 0 {-x} 0 0 1 CAMERA 1 {iid}\n'
        for iid, x in enumerate([0., 1., 2.], 1)))
    xyz = np.array([[.1, .1, 4.], [.3, -.2, 4.], [-.4, .25, 4.], [.7, .3, 4.]])
    lines = []
    for iid, x in enumerate([0., 1., 2.], 1):
        lines.append(f'{iid} 1 0 0 0 {-x} 0 0 1 {iid}.png')
        pixels = np.array([200, fy]) * (xyz[:, :2] - [x, 0]) / 2. + [160, 120]
        lines.append(' '.join(f'{uv[0]} {uv[1]} {k + 1}' for k, uv in enumerate(pixels)))
    (folder / 'images.txt').write_text('\n'.join(lines) + '\n')
    (folder / 'points3D.txt').write_text(''.join(
        f'{k + 1} {X[0]} {X[1]} {X[2]} 128 128 128 0 1 {k} 2 {k} 3 {k}\n'
        for k, X in enumerate(xyz)))
    return pycolmap.Reconstruction(folder)


def fingerprint(rec):
    return (
        tuple((cid, c.model_name, tuple(c.params)) for cid, c in sorted(rec.cameras.items())),
        tuple((fid, tuple(f.rig_from_world.matrix().ravel())) for fid, f in sorted(rec.frames.items())),
        tuple((pid, tuple(p.xyz), tuple((e.image_id, e.point2D_idx) for e in p.track.elements))
              for pid, p in sorted(rec.points3D.items())),
        tuple((iid, im.camera_id, im.frame_id, im.name,
               tuple((tuple(p.xy), p.point3D_id) for p in im.points2D))
              for iid, im in sorted(rec.images.items())),
    )


class SafeBundleTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(dir='/tmp/kilo')
        self.folder = Path(self.temp.name)
        self.rec = synthetic(self.folder)

    def tearDown(self):
        self.temp.cleanup()

    def test_behind_camera_proposal_backtracks_without_dropping_observations(self):
        original = fingerprint(self.rec)
        hashes = {p.name: hashlib.sha256(p.read_bytes()).hexdigest() for p in self.folder.iterdir()}

        def proposer(rec, cfg, refine, seconds):
            self.assertEqual(cfg.fixed_gauge, pycolmap.BundleAdjustmentGauge.TWO_CAMS_FROM_WORLD)
            self.assertEqual(cfg.num_constant_rig_from_world_poses(), 1)
            for point in rec.points3D.values():
                point.xyz = np.array([*point.xyz[:2], -1.])
            return {'solution_usable': True, 'claimed_cost': 0.}

        result = safe_bundle_adjustment(self.rec, max_proposals=1, proposal_fn=proposer)
        row = result['iterations'][0]
        self.assertFalse(row['trials'][0]['valid'])
        self.assertIsNone(row['trials'][0]['cost'])
        self.assertEqual(row['trials'][0]['invalid_observations'], 12)
        self.assertEqual(row['accepted_alpha'], .5)
        self.assertLess(result['final']['cost'], result['initial']['cost'])
        self.assertEqual(result['initial']['observations'], result['final']['observations'])
        self.assertEqual(fingerprint(self.rec), original)
        self.assertEqual(hashes, {p.name: hashlib.sha256(p.read_bytes()).hexdigest() for p in self.folder.iterdir()})
        json.dumps(result, allow_nan=False)
        self.assertIsNot(result.reconstruction, self.rec)

    def test_no_improving_step_rolls_back_without_false_convergence(self):
        def proposer(rec, *args):
            for point in rec.points3D.values():
                point.xyz = point.xyz + [0, 0, 1]
            return {'solution_usable': True, 'claimed_cost': 0.}
        result = safe_bundle_adjustment(self.rec, proposal_fn=proposer, local_proposal_fn=proposer)
        self.assertEqual(result['status'], 'rollback_no_feasible_improving_step')
        self.assertEqual(result['accepted_steps'], 0)
        self.assertEqual(result['final'], result['initial'])
        self.assertEqual(fingerprint(self.rec), fingerprint(result.reconstruction))

    def test_non_descent_long_endpoint_restarts_local_and_stays_local(self):
        original = fingerprint(self.rec)
        calls = []

        def long_proposer(rec, *args):
            calls.append('long')
            for point in rec.points3D.values():
                point.xyz = point.xyz + [0, 0, 1]
            return {'claimed_cost': 0.}

        def local_proposer(rec, *args):
            if calls == ['long']:
                self.assertEqual(fingerprint(rec), original)
            calls.append('local')
            for point in rec.points3D.values():
                point.xyz = np.array([*point.xyz[:2], 2. + .75 * (point.xyz[2] - 2.)])
            return {}

        result = safe_bundle_adjustment(self.rec, max_proposals=4,
                                        proposal_fn=long_proposer, local_proposal_fn=local_proposer)
        self.assertEqual(calls, ['long', 'local', 'local', 'local'])
        self.assertNotIn('accepted_alpha', result['iterations'][0])
        self.assertEqual(len(result['iterations'][0]['trials']), 21)
        self.assertTrue(all(t['cost'] > result['initial']['cost'] for t in result['iterations'][0]['trials']))
        self.assertIn('fallback', result['iterations'][0])
        self.assertEqual(result['iterations'][1]['before'], result['initial'])
        self.assertEqual(result['accepted_steps'], 3)
        self.assertEqual(result['final_mode'], 'local')
        cost = result['initial']['cost']
        for row in result['iterations'][1:]:
            self.assertLess(row['after']['cost'], cost)
            self.assertGreater(row['after']['minimum_depth_margin_clearance'], 0)
            self.assertEqual(row['after']['observations'], 12)
            cost = row['after']['cost']
        self.assertEqual(fingerprint(self.rec), original)
        self.assertEqual(result['depth_margin_by_image'], {'1': 8e-6, '2': 8e-6, '3': 8e-6})
        json.dumps(result, allow_nan=False)

    def test_actual_single_iteration_local_ceres_is_monotone(self):
        original = fingerprint(self.rec)
        result = safe_bundle_adjustment(self.rec, initial_mode='local',
                                        max_proposals=32, proposal_seconds=1.)
        self.assertGreater(result['accepted_steps'], 2)
        self.assertLess(result['final']['cost'], result['initial']['cost'] * .01)
        costs = [result['initial']['cost']]
        for row in result['iterations']:
            self.assertEqual(row['mode'], 'local')
            self.assertEqual(row['solver']['max_num_iterations'], 1)
            self.assertEqual(row['solver']['trust_region_strategy'], 'LEVENBERG_MARQUARDT')
            self.assertEqual(row['solver']['residuals'], 24)
            if 'accepted_alpha' in row:
                self.assertTrue(row['after']['valid'])
                self.assertGreater(row['after']['minimum_depth_margin_clearance'], 0)
                self.assertEqual(row['after']['observations'], 12)
                costs.append(row['after']['cost'])
        self.assertTrue(all(b < a for a, b in zip(costs, costs[1:])))
        self.assertEqual(fingerprint(self.rec), original)
        for im in result.reconstruction.images.values():
            R = im.cam_from_world().rotation.matrix()
            np.testing.assert_allclose(R @ R.T, np.eye(3), atol=1e-14)
            self.assertAlmostEqual(np.linalg.det(R), 1.)

    def test_failed_long_proposal_uses_real_one_iteration_lm_fallback(self):
        original = fingerprint(self.rec)

        def non_descent_endpoint(rec, *args):
            for point in rec.points3D.values():
                point.xyz = point.xyz + [0, 0, 1]
            return {}

        result = safe_bundle_adjustment(self.rec, max_proposals=8, proposal_seconds=1.,
                                        proposal_fn=non_descent_endpoint)
        self.assertNotIn('accepted_alpha', result['iterations'][0])
        self.assertEqual(result['iterations'][1]['before'], result['initial'])
        self.assertGreater(result['accepted_steps'], 0)
        self.assertLess(result['final']['cost'], result['initial']['cost'])
        for row in result['iterations'][1:]:
            self.assertEqual(row['mode'], 'local')
            self.assertEqual(row['solver']['max_num_iterations'], 1)
            self.assertAlmostEqual(row['solver']['ceres_initial_cost'], row['before']['cost'], places=8)
            if 'accepted_alpha' in row:
                self.assertLess(row['after']['cost'], row['before']['cost'])
                self.assertGreater(row['after']['minimum_depth_margin_clearance'], 0)
        self.assertEqual(fingerprint(self.rec), original)

    def test_initial_local_mode_never_calls_long_proposer_and_budget_is_bounded(self):
        def forbidden_long(*args):
            self.fail('Long proposer called in initial local mode')

        def local_proposer(rec, *args):
            for point in rec.points3D.values():
                point.xyz = np.array([*point.xyz[:2], 2.])
            return {}

        result = safe_bundle_adjustment(self.rec, initial_mode='local', max_proposals=64,
                                        proposal_fn=forbidden_long, local_proposal_fn=local_proposer)
        self.assertEqual(result['accepted_steps'], 1)
        self.assertEqual(result['status'], 'rollback_no_feasible_improving_step')
        self.assertEqual(result['limits']['proposals'], 64)
        self.assertLessEqual(result['elapsed_seconds'], 60.)
        with self.assertRaisesRegex(ValueError, 'Budget'):
            safe_bundle_adjustment(self.rec, max_proposals=65)
        with self.assertRaisesRegex(ValueError, 'initial_mode'):
            safe_bundle_adjustment(self.rec, initial_mode='invalid')

    def test_noop_ceres_is_not_accepted_from_normalization_roundoff(self):
        original = fingerprint(self.rec)

        def noop_ceres(rec, *args):
            cost = _objective(rec, _observations(rec, set(rec.points3D), 2e-6))['cost']
            return {'ceres_initial_cost': cost, 'ceres_final_cost': cost,
                    'num_successful_steps': 1, 'num_unsuccessful_steps': 1,
                    'brief_report': 'Iterations: 2, NO_CONVERGENCE'}

        result = safe_bundle_adjustment(self.rec, initial_mode='local', max_local_retries=3,
                                        local_proposal_fn=noop_ceres)
        self.assertEqual(result['accepted_steps'], 0)
        self.assertEqual(result['status'], 'rollback_no_feasible_improving_step')
        self.assertEqual(result['final'], result['initial'])
        self.assertEqual(fingerprint(result.reconstruction), original)
        np.testing.assert_allclose([r['trust_region_radius'] for r in result['iterations']], [1., .1, .01])
        for row in result['iterations']:
            self.assertFalse(row['has_parameter_update'])
            self.assertEqual(row['raw_parameter_update'], 0.)
            self.assertEqual(row['trials'], [])
            self.assertEqual(row['solver']['num_unsuccessful_steps'], 1)

    def test_pure_gauge_roundoff_does_not_pass_meaningful_cost_tolerance(self):
        original = fingerprint(self.rec)

        def gauge_only(rec, *args):
            A = Rotation.from_euler('xyz', [11, 22, 33], degrees=True).as_matrix()
            offset = np.array([.123, .321, -.456])
            for fid in rec.frames:
                R, C = _pose(rec, fid)
                _set_pose(rec, fid, R @ A.T, 1.3 * A @ C + offset)
            for point in rec.points3D.values():
                point.xyz = 1.3 * A @ point.xyz + offset
            return {}

        result = safe_bundle_adjustment(self.rec, initial_mode='local', max_local_retries=1,
                                        local_proposal_fn=gauge_only)
        self.assertEqual(result['accepted_steps'], 0)
        row = result['iterations'][0]
        self.assertTrue(row['has_parameter_update'])
        self.assertGreater(row['required_cost_decrease'], 1e-8)
        self.assertTrue(all(row['before']['cost'] - t['cost'] < row['required_cost_decrease'] for t in row['trials']))
        self.assertEqual(fingerprint(result.reconstruction), original)

    def test_unsuccessful_first_lm_trial_retries_same_state_with_more_damping(self):
        original = fingerprint(self.rec)
        attempts = []

        def local_trial(rec, *args):
            attempts.append(fingerprint(rec))
            if len(attempts) == 1:
                return {'num_successful_steps': 1, 'num_unsuccessful_steps': 1}
            for point in rec.points3D.values():
                point.xyz = np.array([*point.xyz[:2], 3.])
            return {'num_successful_steps': 2, 'num_unsuccessful_steps': 0}

        result = safe_bundle_adjustment(self.rec, initial_mode='local', max_proposals=2,
                                        local_proposal_fn=local_trial)
        self.assertEqual(attempts, [original, original])
        self.assertEqual(result['accepted_steps'], 1)
        self.assertFalse(result['iterations'][0]['has_parameter_update'])
        self.assertEqual(result['iterations'][1]['trust_region_radius'], .1)
        self.assertTrue(result['iterations'][1]['has_parameter_update'])
        self.assertEqual(result['iterations'][1]['solver']['num_successful_steps'], 2)
        self.assertEqual(result['final_trust_region_radius'], .2)
        self.assertGreater(result['iterations'][1]['cost_decrease'], result['iterations'][1]['required_cost_decrease'])
        self.assertLess(result['final']['cost'], result['initial']['cost'])
        self.assertEqual(fingerprint(self.rec), original)

    def test_total_budget_reserves_final_copy_and_objective_time(self):
        with patch('world_selected_safe_bundle.time.monotonic', side_effect=[0., 58.1, 59.9]):
            result = safe_bundle_adjustment(self.rec, initial_mode='local', total_seconds=60.)
        self.assertEqual(result['status'], 'time_budget')
        self.assertEqual(result['accepted_steps'], 0)
        self.assertEqual(result['iterations'], [])
        self.assertEqual(result['limits']['finalization_reserve_seconds'], 2.)
        self.assertEqual(result['elapsed_seconds'], 59.9)

    def test_valid_depth_but_worse_true_cost_requires_backtracking(self):
        def proposer(rec, *args):
            for point in rec.points3D.values():
                point.xyz = np.array([*point.xyz[:2], .5])
            return {'claimed_cost': 0.}
        result = safe_bundle_adjustment(self.rec, max_proposals=1, proposal_fn=proposer)
        row = result['iterations'][0]
        self.assertTrue(row['trials'][0]['valid'])
        self.assertGreater(row['trials'][0]['cost'], row['before']['cost'])
        self.assertEqual(row['accepted_alpha'], .5)
        self.assertLess(result['final']['cost'], result['initial']['cost'])

    def test_margin_is_fixed_per_initial_camera_and_invalid_input_rejected(self):
        obs = _observations(self.rec, set(self.rec.points3D), 2e-6)
        self.assertTrue(all(row[3] == 8e-6 for row in obs))
        self.rec.points3D[1].xyz = np.array([.1, .1, 1e-8])
        self.assertFalse(_objective(self.rec, obs)['valid'])
        with self.assertRaisesRegex(ValueError, 'margin'):
            safe_bundle_adjustment(self.rec)

    def test_shared_pinhole_focal_is_one_log_scale(self):
        folder = self.folder / 'pinhole'
        folder.mkdir()
        rec = synthetic(folder, 'PINHOLE')

        def proposer(proposal, *args):
            proposal.cameras[1].params = np.array([400., 480., 160., 120.])
            return {}
        result = safe_bundle_adjustment(rec, refine_focal=True, max_proposals=1, proposal_fn=proposer)
        self.assertLess(result['final']['cost'], result['initial']['cost'])
        self.assertEqual(set(result.reconstruction.cameras), {1})
        self.assertEqual({im.camera_id for im in result.reconstruction.images.values()}, {1})
        np.testing.assert_allclose(result.reconstruction.cameras[1].params, [400, 480, 160, 120])
        np.testing.assert_array_equal(rec.cameras[1].params, [200, 240, 160, 120])

    def test_slerp_proper_frame_rotation_and_seven_dof_gauge(self):
        proposal = pycolmap.Reconstruction(self.rec)
        anchors = (1, 3)
        R, C = _pose(proposal, 2)
        _set_pose(proposal, 2, Rotation.from_euler('xyz', [20, 35, 10], degrees=True).as_matrix(), C + [0, .3, .1])
        trial = _interpolate(self.rec, proposal, .5, anchors)
        for im in trial.images.values():
            R = im.cam_from_world().rotation.matrix()
            np.testing.assert_allclose(R @ R.T, np.eye(3), atol=1e-14)
            self.assertAlmostEqual(np.linalg.det(R), 1.)
            np.testing.assert_allclose(-R.T @ im.cam_from_world().translation, im.projection_center())
        np.testing.assert_allclose(trial.frames[1].rig_from_world.matrix(), self.rec.frames[1].rig_from_world.matrix(), atol=1e-14)
        self.assertAlmostEqual(np.linalg.norm(_pose(trial, 3)[1] - _pose(trial, 1)[1]), 2.)
        self.assertGreater(np.linalg.norm(_pose(trial, 2)[0] - _pose(self.rec, 2)[0]), .1)
        proposal.cameras[1].params = np.array([800., 160., 120.])
        trial = _interpolate(self.rec, proposal, .5, anchors)
        self.assertAlmostEqual(trial.cameras[1].params[0], 400.)
        np.testing.assert_array_equal(trial.cameras[1].params[1:], [160., 120.])

    def test_capture_group_scale_anchor_and_fixed_lens_rejection(self):
        result = safe_bundle_adjustment(self.rec, capture_groups={1: 'same', 3: 'same', 2: 'other'},
                                        max_proposals=1, proposal_fn=lambda *args: {})
        a, b = result['gauge']['reference_frame'], result['gauge']['scale_frame']
        self.assertNotEqual({1: 'same', 3: 'same', 2: 'other'}[a], {1: 'same', 3: 'same', 2: 'other'}[b])
        with self.assertRaisesRegex(ValueError, 'independent'):
            safe_bundle_adjustment(self.rec, capture_groups={1: 'same', 2: 'same', 3: 'same'})

        def bad_lens(rec, *args):
            rec.cameras[1].params = np.array([210., 160., 120.])
            return {}
        result = safe_bundle_adjustment(self.rec, proposal_fn=bad_lens)
        self.assertEqual(result['accepted_steps'], 0)
        self.assertIn('fixed focal', result['iterations'][0]['error'])

    def test_real_ceres_proposal_decreases_direct_cost(self):
        result = safe_bundle_adjustment(self.rec, max_proposals=4, proposal_seconds=1.)
        self.assertGreater(result['accepted_steps'], 0)
        self.assertLess(result['final']['cost'], result['initial']['cost'] * .01)
        self.assertTrue(result['final']['valid'])
        self.assertEqual(result['final']['observations'], 12)
        self.assertEqual(result['iterations'][0]['solver']['effective_parameters_reduced'], 23)
        np.testing.assert_array_equal(result.reconstruction.cameras[1].params, [200, 160, 120])

    def test_proposal_cannot_silently_drop_a_track(self):
        def proposer(rec, *args):
            rec.delete_point3D(1)
            return {'claimed_cost': 0.}
        result = safe_bundle_adjustment(self.rec, proposal_fn=proposer)
        self.assertEqual(result['accepted_steps'], 0)
        self.assertIn('identity', result['iterations'][0]['error'])
        self.assertEqual(fingerprint(result.reconstruction), fingerprint(self.rec))

    def test_accepted_subset_does_not_change_or_fit_other_points(self):
        original = fingerprint(self.rec)

        def proposer(rec, *args):
            self.assertEqual(set(rec.points3D), {1, 2, 3})
            for point in rec.points3D.values():
                point.xyz = np.array([*point.xyz[:2], 2.])
            return {}
        result = safe_bundle_adjustment(self.rec, accepted_point_ids={1, 2, 3},
                                        max_proposals=1, proposal_fn=proposer)
        self.assertEqual(result['final']['observations'], 9)
        self.assertEqual(set(result.reconstruction.points3D), {1, 2, 3, 4})
        np.testing.assert_array_equal(result.reconstruction.points3D[4].xyz, self.rec.points3D[4].xyz)
        self.assertEqual(fingerprint(self.rec), original)

    def test_direct_soft_l1_cost_matches_unfiltered_native_projection(self):
        obs = _observations(self.rec, set(self.rec.points3D), 2e-6)
        squared = []
        for point in self.rec.points3D.values():
            for el in point.track.elements:
                im = self.rec.images[el.image_id]
                q = im.cam_from_world() * point.xyz
                uv = self.rec.cameras[1].calibration_matrix() @ q
                squared.append(np.sum((uv[:2] / uv[2] - im.points2D[el.point2D_idx].xy) ** 2))
        self.assertAlmostEqual(_objective(self.rec, obs)['cost'], float(np.sum(np.sqrt(1. + np.array(squared)) - 1.)), places=11)

    def test_actual_gauge_skips_zero_baseline_duplicate_capture(self):
        duplicate = pycolmap.Reconstruction(self.rec)
        _set_pose(duplicate, 2, np.eye(3), np.zeros(3))
        for idx, point in enumerate(duplicate.images[1].points2D):
            duplicate.images[2].points2D[idx].xy = point.xy.copy()
        result = safe_bundle_adjustment(duplicate, capture_groups={1: 'a', 2: 'a', 3: 'b'},
                                        max_proposals=1, proposal_seconds=1.)
        self.assertEqual({result['gauge']['reference_frame'], result['gauge']['scale_frame']}, {2, 3})
        self.assertGreater(result['accepted_steps'], 0)
        self.assertLess(result['final']['cost'], result['initial']['cost'])
        self.assertAlmostEqual(np.linalg.norm(_pose(result.reconstruction, 3)[1] - _pose(result.reconstruction, 2)[1]), 2.)


if __name__ == '__main__':
    unittest.main()

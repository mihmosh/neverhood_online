"""Proper-projection synthetic tests and independent actual candidate audits."""
import itertools
import json
import os
from pathlib import Path
import tempfile
import unittest

import numpy as np
import pycolmap

from world_selected_global_calibration import FOCAL_GATE, configuration, options, training_objective
from world_selected_sfm import SELECTED
from world_selected_sfm_merge import write_classic
from world_sparse import sha256


class SyntheticCalibration(unittest.TestCase):
    def test_proper_projection_tied_focal_recovery(self):
        rng = np.random.default_rng(42)
        xyz = rng.uniform([-1.5, -1., -1.], [1.5, 1., 1.], (100, 3))
        images = {}
        for iid in range(1, 10):
            center = np.array([2. * np.sin(iid * .65), 1.3 * np.cos(iid * 1.1), -5. + .2 * iid])
            z = -center / np.linalg.norm(center)
            x = np.cross([0., 1., 0.], z)
            x /= np.linalg.norm(x)
            R = np.array([x, np.cross(z, x), z])
            t = -R @ center
            q = xyz @ R.T + t
            uv = 260. * q[:, :2] / q[:, 2:] + [160, 120]
            np.testing.assert_allclose(R @ R.T, np.eye(3), atol=1e-14)
            self.assertAlmostEqual(np.linalg.det(R), 1.)
            images[iid] = {'R': R, 't': t, 'image': f'{iid}.png', 'xy': uv}
        points = {i + 1: {'xyz': X, 'rgb': [128, 128, 128], 'obs': {iid: i for iid in images}}
                  for i, X in enumerate(xyz)}
        with tempfile.TemporaryDirectory(dir='/tmp/kilo') as tmp:
            rec = write_classic(Path(tmp) / 'model', images, points, 210.)
            before = training_objective(rec)
            opt = options()
            opt.ceres.solver_options.max_solver_time_in_seconds = 8.
            summary = pycolmap.create_default_bundle_adjuster(opt, configuration(rec), rec).solve()
            self.assertTrue(summary.is_solution_usable())
            self.assertAlmostEqual(rec.cameras[1].params[0], 260., places=3)
            self.assertLess(training_objective(rec)['soft_l1_scale1_ceres_cost'], before['soft_l1_scale1_ceres_cost'] * 1e-6)
            self.assertEqual({im.camera_id for im in rec.images.values()}, {1})
            np.testing.assert_array_equal(rec.cameras[1].params[1:], [160., 120.])
            self.assertEqual(configuration(rec).fixed_gauge, pycolmap.BundleAdjustmentGauge.TWO_CAMS_FROM_WORLD)

    def test_predeclared_physical_gate_and_budget(self):
        self.assertEqual(FOCAL_GATE, (64., 640.))
        opt = options()
        self.assertTrue(opt.refine_focal_length and opt.refine_points3D and opt.refine_rig_from_world)
        self.assertFalse(opt.refine_principal_point or opt.refine_extra_params or opt.refine_sensor_from_rig or opt.ceres.use_gpu)
        self.assertEqual(opt.ceres.solver_options.num_threads, 2)
        self.assertEqual(opt.ceres.solver_options.max_num_iterations, 300)
        self.assertLessEqual(opt.ceres.solver_options.max_solver_time_in_seconds, 60.)
        self.assertEqual(opt.ceres.loss_function_type, pycolmap.LossFunctionType.SOFT_L1)
        self.assertEqual(opt.ceres.loss_function_scale, 1.)


class ActualCalibrationAudit(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        if 'SELECTED_GLOBAL_CALIBRATION_OUTPUT' not in os.environ:
            raise unittest.SkipTest('Set SELECTED_GLOBAL_CALIBRATION_OUTPUT for actual artifact audit')
        cls.out = Path(os.environ['SELECTED_GLOBAL_CALIBRATION_OUTPUT'])
        cls.report = json.loads((cls.out / 'report.json').read_text())

    def test_training_only_identity_and_ceres_cost(self):
        r = self.report
        self.assertFalse(r['heldout_used'] or r['cancelled'])
        self.assertIn(r['status'], ('completed_training_calibration_candidate', 'rejected_calibration_no_forced_model'))
        before = pycolmap.Reconstruction(self.out / 'training-input-model')
        after = pycolmap.Reconstruction(self.out / 'unfiltered-refined-model')
        self.assertEqual(set(before.points3D), set(after.points3D))
        self.assertEqual(len(before.points3D), 11343)
        for iid, im in before.images.items():
            self.assertEqual(im.name, after.images[iid].name)
            np.testing.assert_array_equal([p.xy for p in im.points2D], [p.xy for p in after.images[iid].points2D])
        for pid, p in before.points3D.items():
            self.assertEqual([(e.image_id, e.point2D_idx) for e in p.track.elements],
                             [(e.image_id, e.point2D_idx) for e in after.points3D[pid].track.elements])
        a, b = training_objective(before), training_objective(after)
        self.assertEqual(a['observations'], b['observations'])
        self.assertAlmostEqual(a['soft_l1_scale1_ceres_cost'], r['ceres']['initial_cost'], places=5)
        self.assertAlmostEqual(b['soft_l1_scale1_ceres_cost'], r['after_unfiltered_same_training_tracks']['soft_l1_scale1_ceres_cost'], places=5)
        if r['status'] == 'completed_training_calibration_candidate':
            self.assertAlmostEqual(b['soft_l1_scale1_ceres_cost'], r['ceres']['final_cost'], places=5)
            self.assertLess(b['soft_l1_scale1_ceres_cost'], a['soft_l1_scale1_ceres_cost'])
        else:
            self.assertFalse(r['acceptance']['same_training_objective_nonworsening'])
            self.assertGreater(b['soft_l1_scale1_ceres_cost'], a['soft_l1_scale1_ceres_cost'])
            self.assertEqual(r['components'], [])
            self.assertFalse((self.out / 'component-000').exists())
            audit = json.loads((self.out / 'projection-failure-audit.json').read_text())
            self.assertGreater(audit['observations_failing_export_gate'], 0)
            self.assertTrue(any(ob['depth'] <= 0 for ob in audit['observations']))
        self.assertEqual(r['ceres']['num_residuals'], 2 * a['observations'])

    def test_source_hashes_unchanged(self):
        self.assertTrue(self.report['source_artifact_unchanged'] and self.report['source_inputs_unchanged'])
        snapshot = json.loads((self.out / 'source-snapshot.json').read_text())
        expected = json.loads((self.out / 'source-artifact-sha256.json').read_text())
        for path, digest in {**expected, **snapshot['inputSHA256']}.items():
            self.assertEqual(sha256(Path(path)), digest, path)

    def test_rejected_raw_landmarks_never_enter_saved_optimizer_input(self):
        published = json.loads((Path(self.report['source']) / 'component-000' / 'points.json').read_text())
        accepted = {p['id'] for p in published}
        raw = pycolmap.Reconstruction(self.out / 'source-model-copy')
        optimizer_input = pycolmap.Reconstruction(self.out / 'training-input-model')
        rejected = set(raw.points3D) - accepted
        self.assertGreater(len(rejected), 0)
        self.assertEqual(set(optimizer_input.points3D), accepted)
        self.assertFalse(set(optimizer_input.points3D) & rejected)
        self.assertIn(19677, accepted)
        self.assertIn(19677, optimizer_input.points3D)
        for point in published:
            np.testing.assert_array_equal(optimizer_input.points3D[point['id']].xyz, point['xyz'])

    def test_every_available_point_camera_and_recorded_connectivity(self):
        # A rejected candidate must not be exported; audit the immutable training artifact instead.
        rejected = self.report['status'] == 'rejected_calibration_no_forced_model'
        self.assertEqual(len(self.report['components']), 0 if rejected else 1)
        folder = Path(self.report['source']) / 'component-000' if rejected else self.out / 'component-000'
        rec = pycolmap.Reconstruction(self.out / 'training-input-model' if rejected else folder / 'model')
        configuration(rec)
        f = rec.cameras[1].params[0]
        self.assertTrue(FOCAL_GATE[0] <= f <= FOCAL_GATE[1])
        self.assertEqual(len(rec.reg_image_ids()), 217)
        cameras = json.loads((folder / 'cameras.json').read_text())['cameras']
        self.assertEqual({a['videoId'] for c in cameras for a in c['aliases']}, set(SELECTED))
        for c in cameras:
            R, t = np.asarray(c['R']), np.asarray(c['t'])
            np.testing.assert_allclose(R @ R.T, np.eye(3), atol=1e-9)
            self.assertAlmostEqual(np.linalg.det(R), 1., places=8)
            np.testing.assert_allclose(-R.T @ t, c['center'], atol=1e-9)
            np.testing.assert_array_equal(c['K'], [[f, 0, 160], [0, f, 120], [0, 0, 1]])
        points = json.loads((folder / 'points.json').read_text())
        self.assertEqual({p['id'] for p in points}, set(rec.points3D))
        used = set()
        neighbors = {iid: set() for iid in rec.reg_image_ids()}
        for p in points:
            X = np.array(p['xyz'])
            np.testing.assert_array_equal(X, rec.points3D[p['id']].xyz)
            rays, ids = [], []
            self.assertGreaterEqual(len(p['observations']), 2)
            self.assertEqual(len({o['image'] for o in p['observations']}), len(p['observations']))
            for ob in p['observations']:
                im = rec.find_image_with_name(ob['image'])
                identity = (im.image_id, ob['keypoint'])
                self.assertNotIn(identity, used)
                used.add(identity)
                ids.append(im.image_id)
                np.testing.assert_array_equal(ob['xy'], im.points2D[ob['keypoint']].xy)
                q = im.cam_from_world().rotation.matrix() @ X + im.cam_from_world().translation
                self.assertGreater(q[2], 0)
                error = np.linalg.norm(f * q[:2] / q[2] + [160, 120] - ob['xy'])
                self.assertLessEqual(error, 3. + 1e-9)
                self.assertAlmostEqual(error, ob['error_px'], places=7)
                ray = X - im.projection_center()
                rays.append(ray / np.linalg.norm(ray))
            angle = max(float(np.degrees(np.arccos(np.clip(a @ b, -1, 1)))) for a, b in itertools.combinations(rays, 2))
            self.assertGreaterEqual(angle, 1. - 1e-8)
            self.assertAlmostEqual(angle, p['max_parallax_deg'], places=6)
            for iid in ids:
                neighbors[iid].update(ids)
        visited, pending = set(), [next(iter(neighbors))]
        while pending:
            iid = pending.pop()
            if iid not in visited:
                visited.add(iid)
                pending.extend(neighbors[iid] - visited)
        if rejected:
            recorded = self.report['training_input']['track_connectivity']
            self.assertEqual(len(visited), recorded['component_camera_counts'][0])
            isolated = [iid for iid, connected in neighbors.items() if not (connected - {iid})]
            self.assertEqual(set(isolated), {r['image_id'] for r in recorded['unsupported_images']})
            self.assertFalse(recorded['one_connected_component'])
        else:
            self.assertEqual(len(visited), 217, 'All cameras must be supported in ONE actual track-connected component')


if __name__ == '__main__':
    unittest.main()

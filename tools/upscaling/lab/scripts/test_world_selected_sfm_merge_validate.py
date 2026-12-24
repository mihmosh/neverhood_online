"""Independent native holdout recomputation for the concrete29-pair question."""
import json
import os
from pathlib import Path
import unittest

import numpy as np
import pycolmap

from world_selected_sfm_merge import read_root
from world_selected_sfm_merge_validate import BASE, REFERENCE, disjoint_split, physical_groups
from world_sparse import sha256


class SplitTests(unittest.TestCase):
    def test_group_disjoint_deterministic19_10(self):
        groups = [[0, 1], [2, 3]] + [[i] for i in range(4, 29)]
        fit, test = disjoint_split(groups, 29)
        self.assertEqual((len(fit), len(test)), (19, 10))
        self.assertEqual((fit, test), disjoint_split(groups, 29))
        for group in groups:
            self.assertTrue(set(group) <= set(fit) or set(group) <= set(test))
        self.assertFalse(set(fit) & set(test))
        self.assertIsNone(disjoint_split([list(range(29))], 29))

    def test_nearby_source_observations_group_despite_different_target_feature(self):
        images = {1: {'xy': np.array([[0., 0.], [50., 50.], [51., 50.], [100., 100.]])}}
        source = {1: {'obs': {1: 1}}, 2: {'obs': {1: 2}}}
        target = {3: {'obs': {1: 0}}, 4: {'obs': {1: 3}}}
        self.assertEqual(physical_groups([(1, 3), (2, 4)], source, target, images), [[0, 1]])


class ActualValidation(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        if 'SELECTED_SFM_VALIDATE29_OUTPUT' not in os.environ:
            raise unittest.SkipTest('Set SELECTED_SFM_VALIDATE29_OUTPUT for actual diagnostic')
        cls.out = Path(os.environ['SELECTED_SFM_VALIDATE29_OUTPUT'])
        cls.report = json.loads((cls.out / 'report.json').read_text())
        cls.d = json.loads((cls.out / 'diagnostic.json').read_text())
        rows = {r['id']: r for r in json.loads((BASE / 'report.json').read_text())['components']}
        cls.ti, _ = read_root(BASE, rows['component-000'])
        cls.si, cls.sp = read_root(BASE, rows['component-001'])
        row = next(r for r in json.loads((REFERENCE / 'report.json').read_text())['components'] if r['id'] == 'component-000')
        _, cls.tp = read_root(REFERENCE, row)
        rec = pycolmap.Reconstruction(BASE / 'component-000/model')
        for pid in cls.tp:
            cls.tp[pid]['xyz'] = rec.points3D[pid].xyz.copy()
        cls.f = json.loads((BASE / 'report.json').read_text())['settings']['common_focal_px']

    def test29_identities_disjoint_physical_support_and_fit_only_transform(self):
        d = self.d
        self.assertEqual(d['pair_count'], 29)
        pairs = d['pairs']
        fit, test = d['fit_indices'], d['heldout_indices']
        self.assertEqual((len(fit), len(test)), (19, 10))
        for group in d['physical_groups']:
            self.assertTrue(set(group) <= set(fit) or set(group) <= set(test))
        for axis in (0, 1):
            self.assertFalse({pairs[i][axis] for i in fit} & {pairs[i][axis] for i in test})
        for a, b in pairs:
            source_obs = set(self.sp[a]['obs'].items())
            target_obs = set(self.tp[b]['obs'].items())
            self.assertTrue(source_obs & target_obs)
        groups = physical_groups(pairs, self.sp, self.tp, {**self.si, **self.ti})
        self.assertEqual(groups, d['physical_groups'])
        X = np.array([self.sp[pairs[i][0]]['xyz'] for i in fit])
        Y = np.array([self.tp[pairs[i][1]]['xyz'] for i in fit])
        A, B = X - X.mean(0), Y - Y.mean(0)
        U, _, Vt = np.linalg.svd(A.T @ B)
        signs = np.diag([1., 1., np.linalg.det(Vt.T @ U.T)])
        R = Vt.T @ signs @ U.T
        s = float(np.sum(B * (A @ R.T)) / np.sum(A * A))
        t = Y.mean(0) - s * R @ X.mean(0)
        self.assertGreater(s, 0)
        np.testing.assert_allclose(R, d['R'], atol=1e-10)
        self.assertAlmostEqual(s, d['scale'], places=10)
        np.testing.assert_allclose(t, d['t'], atol=1e-10)

    def test_all_heldout_native_pixels_and3d_errors(self):
        d = self.d
        s, R, t = d['scale'], np.array(d['R']), np.array(d['t'])
        spread = d['geometry']['target_fit_extent']
        errors, relative = [], []
        for row in d['heldout']:
            X = self.sp[row['source_point_id']]['xyz']
            Y = self.tp[row['target_point_id']]['xyz']
            error3d = float(np.linalg.norm(s * R @ X + t - Y))
            self.assertAlmostEqual(error3d, row['error_3d'], places=9)
            self.assertAlmostEqual(error3d / spread, row['relative_error_3d'], places=9)
            relative.append(error3d / spread)
            for ob in row['pixels']:
                if ob['direction'] == 'source_to_target':
                    P, im = s * R @ X + t, self.ti[ob['image_id']]
                    source_identity = self.tp[row['target_point_id']]['obs'][ob['image_id']]
                else:
                    P, im = R.T @ (Y - t) / s, self.si[ob['image_id']]
                    source_identity = self.sp[row['source_point_id']]['obs'][ob['image_id']]
                self.assertEqual(source_identity, ob['keypoint'])
                q = im['R'] @ P + im['t']
                xy = self.f * q[:2] / q[2] + [160, 120]
                err = float(np.linalg.norm(xy - im['xy'][ob['keypoint']]))
                self.assertAlmostEqual(err, ob['error_px'], places=7)
                self.assertAlmostEqual(q[2], ob['depth'], places=9)
                np.testing.assert_array_equal(im['xy'][ob['keypoint']], ob['xy'])
                errors.append(err)
        self.assertEqual(len(errors), d['heldout_native_reprojection_px']['count'])
        self.assertAlmostEqual(float(np.median(errors)), d['heldout_native_reprojection_px']['median'])
        self.assertAlmostEqual(float(np.percentile(relative, 90)), d['heldout_relative_3d']['p90'])

    def test_camera_uncertainty_and_failed_guards_not_hidden(self):
        d = self.d
        R, t, s = np.array(d['R']), np.array(d['t']), d['scale']
        for row in d['common_cameras']:
            src, tgt = self.si[row['image_id']], self.ti[row['image_id']]
            rel = src['R'] @ R.T @ tgt['R'].T
            angle = float(np.degrees(np.arccos(np.clip((np.trace(rel) - 1) / 2, -1, 1))))
            self.assertAlmostEqual(angle, row['rotation_error_deg'], places=8)
            error = float(np.linalg.norm(s * R @ src['center'] + t - tgt['center']))
            self.assertAlmostEqual(error, row['center_error'], places=8)
        samples = np.array(d['transform_uncertainty']['samples_relative_scale_rotation_deg_relative_shift'])
        self.assertEqual(len(samples), 200)
        for i, key in enumerate(('p90_relative_scale', 'p90_rotation_deg', 'p90_relative_point_shift')):
            self.assertAlmostEqual(float(np.percentile(samples[:, i], 90)), d['transform_uncertainty'][key])
        self.assertFalse(d['passed'])
        self.assertEqual(set(d['failure']), {k for k, passed in d['checks'].items() if not passed})
        self.assertFalse(d['model_rerun'])
        self.assertEqual(self.report['status'], 'validation_failed_no_model_rerun')
        self.assertEqual(list(self.out.glob('component-*')), [])

    def test_all_old_sources_byte_unchanged(self):
        self.assertTrue(self.report['source_artifact_unchanged'])
        for path, digest in json.loads((self.out / 'source-artifact-sha256.json').read_text()).items():
            self.assertEqual(sha256(Path(path)), digest, path)


if __name__ == '__main__':
    unittest.main()

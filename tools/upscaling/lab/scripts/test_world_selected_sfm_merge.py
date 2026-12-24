"""Synthetic model construction and independent exact-feature merged artifact audits."""
import json
import os
from pathlib import Path
import tempfile
import unittest

import numpy as np
import pycolmap

import test_world_selected_sfm as base
from world_selected_sfm_merge import (incorporate, robust_similarity, similarity,
                                      union_observations, write_classic)
from world_sparse import sha256


class SyntheticMerge(unittest.TestCase):
    def test_positive_sim3_with_outliers_and_collinear_rejection(self):
        rng = np.random.default_rng(8)
        X = rng.normal(size=(100, 3))
        R = pycolmap.Rotation3d(np.array([.1, -.2, .15])).matrix()
        Y = 2.3 * X @ R.T + [1., -3., 2.]
        Y[:25] = rng.normal(size=(25, 3)) * 10
        fit = robust_similarity(X, Y, 1e-7)
        self.assertIsNotNone(fit)
        (scale, rotation, translation), inside = fit
        self.assertEqual(int(inside.sum()), 75)
        self.assertAlmostEqual(scale, 2.3)
        np.testing.assert_allclose(rotation, R, atol=1e-10)
        np.testing.assert_allclose(translation, [1, -3, 2], atol=1e-10)
        line = np.c_[np.arange(40), np.zeros((40, 2))]
        self.assertIsNone(similarity(line, line))

    def test_feature_union_rejects_two_features_in_one_image(self):
        self.assertEqual(union_observations([{1: 2, 2: 3}, {2: 3, 3: 4}]), {1: 2, 2: 3, 3: 4})
        self.assertIsNone(union_observations([{1: 2}, {1: 3}]))

    def test_actual_landmark_union_and_legacy_loader(self):
        f = 190.
        xyz = np.array([[x, y, 4 + .1 * x] for x in np.linspace(-1, 1, 6) for y in np.linspace(-.5, .5, 6)])
        images = {}
        for iid, cx in [(1, 0), (2, .5), (3, 1.)]:
            center = np.array([cx, 0., 0.])
            q = xyz - center
            xy = f * q[:, :2] / q[:, 2, None] + [160, 120]
            # An untriangulated trailing feature proves full indices remain present.
            images[iid] = {'image': f'{iid}.png', 'R': np.eye(3), 't': -center,
                           'center': center, 'xy': np.vstack([xy, [1., 2.]])}
        points = {i + 1: {'xyz': X.copy(), 'rgb': [10, 20, 30], 'obs': {1: i, 2: i}, 'origins': [['a', i + 1]]}
                  for i, X in enumerate(xyz)}
        other = {i + 11: {'xyz': X.copy(), 'rgb': [10, 20, 30], 'obs': {2: i, 3: i}, 'origins': [['b', i + 11]]}
                 for i, X in enumerate(xyz)}
        kept = {iid: images[iid] for iid in (1, 2)}
        result = incorporate(kept, points, {iid: images[iid] for iid in (2, 3)}, other,
                             (1., np.eye(3), np.zeros(3), images), f)
        self.assertEqual(result['added_cameras'], 1)
        self.assertEqual(len(points), 36)
        self.assertTrue(all(len(p['obs']) == 3 and len(p['origins']) == 2 for p in points.values()))
        with tempfile.TemporaryDirectory(prefix='sfm-merge-synthetic-', dir='/tmp/kilo') as tmp:
            rec = write_classic(Path(tmp) / 'classic', kept, points, f)
            self.assertEqual(len(rec.reg_image_ids()), 3)
            self.assertEqual(len(rec.points3D), 36)
            for iid in rec.reg_image_ids():
                self.assertEqual(len(rec.images[iid].points2D), 37)
                np.testing.assert_array_equal(rec.images[iid].points2D[-1].xy, [1., 2.])


class MergedArtifactAudit(base.SelectedSfMAudit):
    @classmethod
    def setUpClass(cls):
        if 'SELECTED_SFM_MERGE_OUTPUT' not in os.environ:
            raise unittest.SkipTest('Set SELECTED_SFM_MERGE_OUTPUT for actual merged artifact audits')
        cls.out = Path(os.environ['SELECTED_SFM_MERGE_OUTPUT'])
        cls.report = json.loads((cls.out / 'report.json').read_text())
        cls.snapshot = json.loads((cls.out / 'source-snapshot.json').read_text())

    def test_source_artifact_bytes_unchanged(self):
        self.assertTrue(self.report['source_artifact_unchanged'])
        for path, digest in json.loads((self.out / 'source-artifact-sha256.json').read_text()).items():
            self.assertEqual(sha256(Path(path)), digest, path)

    def test_every_native_feature_index_and_landmark_origin(self):
        source = Path(self.report['source'])
        source_models = {}
        source_points = {}
        source_report = json.loads((source / 'report.json').read_text())
        focal = self.report['settings']['common_focal_px']
        for row in source_report['components']:
            model = pycolmap.Reconstruction(source / row['path'] / 'model')
            source_models[row['id']] = model
            source_points[row['id']] = {p['id']: p for p in json.loads((source / row['path'] / 'points.json').read_text())}
        rec = pycolmap.Reconstruction(self.out / 'component-000/model')
        lineage = json.loads((self.out / 'landmark-lineage.json').read_text())
        for iid in rec.reg_image_ids():
            im = rec.images[iid]
            original = next(m.images[iid] for m in source_models.values() if iid in m.images)
            self.assertEqual(im.name, original.name)
            np.testing.assert_array_equal([p.xy for p in im.points2D], [p.xy for p in original.points2D])
            np.testing.assert_array_equal(rec.cameras[im.camera_id].params, [focal, 160, 120])
        variable_by_identity = {}
        for pid, p in rec.points3D.items():
            line = lineage[str(pid)]
            allowed = set()
            for component, source_id in line['origins']:
                for ob in source_points[component][source_id]['observations']:
                    iid = source_models[component].find_image_with_name(ob['image']).image_id
                    allowed.add((iid, ob['keypoint']))
            actual = {(el.image_id, el.point2D_idx) for el in p.track.elements}
            self.assertTrue(actual <= allowed)
            self.assertEqual(len({i for i, k in actual}), len(actual))
            self.assertEqual(actual, {tuple(v) for v in line['observations']})
            for identity in actual:
                self.assertNotIn(identity, variable_by_identity)
                variable_by_identity[identity] = pid

    def test_joint_ba_moves_shared_variables_and_keeps_lens(self):
        before = pycolmap.Reconstruction(self.out / 'component-000/raw-mapper-model')
        after = pycolmap.Reconstruction(self.out / 'component-000/model')
        self.assertEqual(set(before.reg_image_ids()), set(after.reg_image_ids()))
        self.assertTrue(any(np.linalg.norm(before.points3D[pid].xyz - after.points3D[pid].xyz) > 1e-9
                            for pid in before.points3D))
        self.assertTrue(any(np.linalg.norm(before.images[iid].projection_center() - after.images[iid].projection_center()) > 1e-9
                            for iid in before.reg_image_ids()))
        for cam in after.cameras.values():
            np.testing.assert_array_equal(cam.params, [self.report['settings']['common_focal_px'], 160, 120])


if __name__ == '__main__':
    unittest.main()

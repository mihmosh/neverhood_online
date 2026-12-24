"""Native numeric audits for the single shared-lens follow-up."""
import hashlib
from contextlib import closing
import json
import os
from pathlib import Path
import shutil
import sqlite3
import tempfile
import unittest

import numpy as np
import pycolmap

import test_world_selected_sfm as base
from world_selected_sfm_calibrated import select_root, translation_pair
from world_sparse import sha256


def table_digest(database, table, key):
    h = hashlib.sha256()
    with closing(sqlite3.connect(f'file:{database}?mode=ro', uri=True)) as db:
        for row in db.execute(f'SELECT * FROM {table} ORDER BY {key}'):
            for value in row:
                b = value if isinstance(value, bytes) else repr(value).encode()
                h.update(len(b).to_bytes(8, 'little'))
                h.update(b)
    return h.hexdigest()


class SharedLensAudit(base.SelectedSfMAudit):
    @classmethod
    def setUpClass(cls):
        if 'SELECTED_SFM_CALIBRATED_OUTPUT' not in os.environ:
            raise unittest.SkipTest('Set SELECTED_SFM_CALIBRATED_OUTPUT to audit actual fixed-lens result')
        cls.out = Path(os.environ['SELECTED_SFM_CALIBRATED_OUTPUT'])
        cls.snapshot = json.loads((cls.out / 'source-snapshot.json').read_text())
        cls.report = json.loads((cls.out / 'report.json').read_text())

    def test_one_fixed_lens_across_every_root(self):
        focal = self.report['settings']['common_focal_px']
        self.assertFalse(self.report['settings']['refine_focal'])
        for c in self.report['components'] + self.report['rejected_components']:
            cameras = json.loads((self.out / c['path'] / 'cameras.json').read_text())['cameras']
            for camera in cameras:
                np.testing.assert_array_equal(camera['K'], [[focal, 0, 160], [0, focal, 120], [0, 0, 1]])
        self.assertLessEqual(self.report['elapsed_seconds'], 240.)

    def test_original_artifact_immutable_and_raw_features_reused(self):
        expected = json.loads((self.out / 'first-output-sha256.json').read_text())
        self.assertTrue(self.report['first_output_unchanged'])
        for path, digest in expected.items():
            self.assertEqual(sha256(Path(path)), digest, path)
        source = Path(self.report['source'])
        # Even sqlite can update WAL bookkeeping, so never open the original DB.
        with tempfile.TemporaryDirectory(prefix='selected-lens-audit-', dir='/tmp/kilo') as tmp:
            copied = Path(tmp) / 'database.db'
            for suffix in ('', '-wal', '-shm'):
                src = source / ('database.db' + suffix)
                if src.exists():
                    shutil.copy2(src, Path(str(copied) + suffix))
            for table, key in [('keypoints', 'image_id'), ('descriptors', 'image_id'), ('matches', 'pair_id')]:
                self.assertEqual(table_digest(copied, table, key), table_digest(self.out / 'database.db', table, key), table)
        for path, digest in expected.items():
            self.assertEqual(sha256(Path(path)), digest, path)

    def test_calibration_selection_and_actual_translation_support(self):
        source = Path(self.report['source'])
        selected = select_root(json.loads((source / 'report.json').read_text()))
        self.assertIsNotNone(selected)
        self.assertEqual(selected['id'], self.report['calibration_root'])
        root = source / selected['path']
        pair = translation_pair(json.loads((root / 'points.json').read_text()),
                                json.loads((root / 'cameras.json').read_text())['cameras'])
        self.assertEqual(pair, self.report['translation_seed'])
        self.assertGreaterEqual(pair['shared_filtered_points'], 50)
        self.assertGreaterEqual(pair['parallax_deg']['median'], 5.)
        initial = pycolmap.Reconstruction(self.out / 'initial-model')
        self.assertTrue(all(initial.find_image_with_name(name).has_pose for name in pair['images']))

    def test_profile_reprojection_and_honest_uncertainty(self):
        calibration = json.loads((self.out / 'calibration.json').read_text())
        self.assertEqual([p['ratio'] for p in calibration['profile']], [.9, 1., 1.1])
        for row in calibration['profile']:
            folder = self.out / f'calibration-profile-{row["ratio"]:.1f}'
            rec = pycolmap.Reconstruction(folder)
            observations = json.loads((folder / 'observations.json').read_text())
            errors = []
            for ob in observations:
                im = rec.find_image_with_name(ob['image'])
                X = rec.points3D[ob['point_id']].xyz
                np.testing.assert_array_equal(X, ob['xyz'])
                q = im.cam_from_world() * X
                pred = rec.cameras[im.camera_id].calibration_matrix() @ q
                err = float(np.linalg.norm(pred[:2] / pred[2] - ob['xy']))
                self.assertAlmostEqual(err, ob['error_px'], places=7)
                errors.append(err)
            robust = float(np.sum(2 * (np.sqrt(1 + np.square(errors)) - 1)))
            self.assertAlmostEqual(robust, row['robust_cost'], places=7)
        rows = calibration['profile']
        identifiable = all(r['robust_cost'] > 1.05 * rows[1]['robust_cost'] for r in (rows[0], rows[2]))
        self.assertEqual(identifiable, calibration['locally_identifiable_at_10percent'])
        self.assertIn('not independent', calibration['uncertainty'])


if __name__ == '__main__':
    unittest.main()

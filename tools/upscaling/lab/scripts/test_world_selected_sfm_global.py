"""Independent global graph cycles, source identities, poses and pixel audits."""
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
from test_world_selected_sfm_calibrated import table_digest
from world_selected_sfm_global import global_options, rotation_cycles
from world_sparse import sha256


class GlobalCycleSynthetic(unittest.TestCase):
    def test_native_rotation_cycle_and_rejection(self):
        R = [pycolmap.Rotation3d(np.array([.01 * i, -.02 * i, .03 * i])).matrix() for i in range(6)]
        edges = {(a, b): R[b] @ R[a].T for a in range(6) for b in range(a + 1, 6)}
        triangles, decisions = rotation_cycles(edges)
        self.assertEqual(len(triangles), 20)
        self.assertLess(max(r['error_deg'] for r in triangles), 1e-5)
        self.assertFalse(any(r['removed'] for r in decisions.values()))
        edges[(0, 1)] = pycolmap.Rotation3d(np.array([0., .4, 0.])).matrix() @ edges[(0, 1)]
        triangles, decisions = rotation_cycles(edges)
        self.assertTrue(decisions[(0, 1)]['removed'])
        self.assertEqual(decisions[(0, 1)]['triangles'], 4)
        self.assertFalse(decisions[(2, 3)]['removed'])


class GlobalArtifactAudit(base.SelectedSfMAudit):
    @classmethod
    def setUpClass(cls):
        if 'SELECTED_SFM_GLOBAL_OUTPUT' not in os.environ:
            raise unittest.SkipTest('Set SELECTED_SFM_GLOBAL_OUTPUT for actual global result')
        cls.out = Path(os.environ['SELECTED_SFM_GLOBAL_OUTPUT'])
        cls.report = json.loads((cls.out / 'report.json').read_text())
        cls.snapshot = json.loads((cls.out / 'source-snapshot.json').read_text())

    def test_fixed_global_configuration(self):
        opts = global_options(self.out)
        self.assertEqual(opts.num_threads, 2)
        self.assertEqual(opts.mapper.num_threads, 2)
        self.assertFalse(opts.mapper.global_positioning.use_gpu)
        self.assertFalse(opts.mapper.bundle_adjustment.ceres.use_gpu)
        self.assertFalse(opts.mapper.bundle_adjustment.refine_focal_length)
        self.assertFalse(opts.mapper.bundle_adjustment.refine_principal_point)
        self.assertFalse(opts.mapper.bundle_adjustment.refine_extra_params)
        self.assertFalse(opts.decompose_relative_pose)
        self.assertEqual(len(opts.image_names), 272)
        focal = self.report['settings']['common_focal_px']
        for row in self.report['components']:
            cameras = json.loads((self.out / row['path'] / 'cameras.json').read_text())['cameras']
            for camera in cameras:
                np.testing.assert_array_equal(camera['K'], [[focal, 0, 160], [0, focal, 120], [0, 0, 1]])

    def test_all_measured_cycles_and_single_pass_decisions(self):
        graph = json.loads((self.out / 'rotation-graph.json').read_text())
        edges = {tuple(r['image_ids']): np.array(r['R']) for r in graph['edges'] if 'R' in r}
        support = {pair: [] for pair in edges}
        for row in graph['triangles']:
            a, b, c = row['images']
            loop = edges[(b, c)] @ edges[(a, b)] @ edges[(a, c)].T
            error = float(np.degrees(np.arccos(np.clip((np.trace(loop) - 1) / 2, -1, 1))))
            self.assertAlmostEqual(error, row['error_deg'], places=6)
            for pair in ((a, b), (a, c), (b, c)):
                support[pair].append(error)
        kept = 0
        for row in graph['edges']:
            if 'R' not in row:
                self.assertTrue(row['removed'])
                continue
            values = support[tuple(row['image_ids'])]
            expected = len(values) >= 3 and np.median(values) > 5 and np.mean(np.array(values) > 5) >= .6
            self.assertEqual(row['removed'], bool(expected))
            self.assertEqual(len(values), row['triangles'])
            kept += not expected
        self.assertEqual(kept, graph['after_edges'])

    def test_every_model_feature_is_exact_native_source_identity(self):
        with closing(sqlite3.connect(f'file:{self.out / "database.db"}?mode=ro', uri=True)) as db:
            names = dict(db.execute('SELECT image_id,name FROM images'))
            keypoints = {iid: np.frombuffer(data, dtype=np.float32).reshape(rows, cols)[:, :2].astype(float) if rows else np.empty((0, 2))
                         for iid, rows, cols, data in db.execute('SELECT image_id,rows,cols,data FROM keypoints')}
        expected_names = {r['file'] for r in self.snapshot['uniqueImages']}
        self.assertEqual(set(names.values()), expected_names)
        for row in self.report['components']:
            rec = pycolmap.Reconstruction(self.out / row['path'] / 'model')
            identities = set()
            for iid in rec.reg_image_ids():
                image = rec.images[iid]
                self.assertEqual(image.name, names[iid])
                np.testing.assert_array_equal([p.xy for p in image.points2D], keypoints[iid])
            accepted = json.loads((self.out / row['path'] / 'points.json').read_text())
            for p in accepted:
                for ob in p['observations']:
                    iid = rec.find_image_with_name(ob['image']).image_id
                    identity = (iid, ob['keypoint'])
                    self.assertNotIn(identity, identities)
                    identities.add(identity)
                    np.testing.assert_array_equal(ob['xy'], keypoints[iid][ob['keypoint']])

    def test_independent_native_rotation_vs_global_pose_residuals(self):
        graph = json.loads((self.out / 'rotation-graph.json').read_text())
        edges = {tuple(e['image_ids']): np.array(e['R']) for e in graph['edges'] if not e['removed']}
        for row in self.report['components']:
            folder = self.out / row['path']
            cameras = {c['image_id']: c for c in json.loads((folder / 'cameras.json').read_text())['cameras']}
            evidence = json.loads((folder / 'global-native-rotation-agreement.json').read_text())
            values = []
            for edge in evidence['edges']:
                a, b = edge['images']
                relative = np.array(cameras[b]['R']) @ np.array(cameras[a]['R']).T
                difference = relative @ edges[(a, b)].T
                error = float(np.degrees(np.arccos(np.clip((np.trace(difference) - 1) / 2, -1, 1))))
                self.assertAlmostEqual(error, edge['error_deg'], places=6)
                values.append(error)
            if values:
                self.assertAlmostEqual(float(np.median(values)), evidence['rotation_disagreement_deg']['median'])

    def test_old_artifact_unchanged_and_ready_event(self):
        self.assertTrue(self.report['source_artifact_unchanged'])
        for path, digest in json.loads((self.out / 'source-artifact-sha256.json').read_text()).items():
            self.assertEqual(sha256(Path(path)), digest, path)
        ready = json.loads((self.out / 'model-ready.json').read_text())
        self.assertEqual(ready['event'], 'FILTERED_GLOBAL_EXPORT_COMPLETE')
        self.assertEqual(ready['components'], self.report['components'])

    def test_raw_native_features_descriptors_matches_reused_exactly(self):
        source = Path(self.report['source'])
        with tempfile.TemporaryDirectory(prefix='global-source-audit-', dir='/tmp/kilo') as tmp:
            copied = Path(tmp) / 'database.db'
            for suffix in ('', '-wal', '-shm'):
                src = source / ('database.db' + suffix)
                if src.exists():
                    shutil.copy2(src, Path(str(copied) + suffix))
            for table, key in [('keypoints', 'image_id'), ('descriptors', 'image_id'), ('matches', 'pair_id')]:
                self.assertEqual(table_digest(copied, table, key), table_digest(self.out / 'database.db', table, key), table)


if __name__ == '__main__':
    unittest.main()

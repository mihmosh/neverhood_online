"""Native identity and conflict/capture integrity tests; optional real artifact."""
import json
import os
from pathlib import Path
from contextlib import closing
import sqlite3
import unittest

import numpy as np
import pycolmap

from world_selected_sfm_corrected import (
    canonical_features, capture_groups, ConflictUnion, edge_priority, filter_trusted, SOURCE,
)
from world_sparse import sha256


class CorrectedMeasurementsTests(unittest.TestCase):
    def test_orientation_aliases_have_one_exact_native_xy_identity(self):
        k = np.array([[2, 3, 1, 0], [1, 1, 1, 0], [2, 3, 2, 1],
                      [2.0001, 3, 1, 0]], np.float32)
        d = np.arange(4 * 128, dtype=np.uint16).astype(np.uint8).reshape(4, 128)
        keypoints, descriptors, mapping, representatives = canonical_features(k, d)
        self.assertEqual(len(keypoints), 3)
        self.assertEqual(mapping[0], mapping[2])
        self.assertNotEqual(mapping[0], mapping[3])
        np.testing.assert_array_equal(keypoints[mapping, :2], k[:, :2])
        np.testing.assert_array_equal(descriptors, d[representatives])
        np.testing.assert_array_equal(k[:, :2], k.copy()[:, :2])

    def test_conflicting_merge_never_embeds_two_observations_from_one_image(self):
        u = ConflictUnion()
        self.assertTrue(u.add((1, 0), (2, 0)))
        self.assertTrue(u.add((2, 0), (3, 0)))
        self.assertTrue(u.add((1, 1), (4, 1)))
        self.assertFalse(u.add((3, 0), (4, 1)))
        tracks, rejected = u.tracks({1: 1, 2: 2, 3: 3, 4: 4})
        self.assertEqual(tracks, [[(1, 0), (2, 0), (3, 0)]])
        self.assertEqual(len(u.conflicts), 1)
        self.assertEqual(rejected['insufficient_distinct_capture_groups'], 1)

    def test_three_photos_of_one_or_two_captures_are_not_three_view_support(self):
        u = ConflictUnion()
        u.add((1, 0), (2, 0))
        u.add((2, 0), (3, 0))
        self.assertEqual(u.tracks({1: 7, 2: 7, 3: 8})[0], [])
        u.add((3, 0), (4, 0))
        self.assertEqual(len(u.tracks({1: 7, 2: 7, 3: 8, 4: 9})[0]), 1)

    def test_native_capture_identity_does_not_use_old_3d_acceptance(self):
        row = dict(images=['a', 'b'], nativeRGBEquality=.97, visibleFraction=.9,
                   mutualMatches=40, nativeMedianDisplacement=0., nativeBBoxFraction=.8,
                   accepted=False, rotationDegrees=170)
        groups, ties = capture_groups({1: 'a', 2: 'b', 3: 'c'}, {'pairs': [row]})
        self.assertEqual(groups[1], groups[2])
        self.assertNotEqual(groups[1], groups[3])
        self.assertEqual(ties, {(1, 2)})

    def test_native_ties_then_temporal_edges_precede_cross_video_edges(self):
        p = {1: {'aliases': [{'videoId': 'x', 'frame': 0}]},
             2: {'aliases': [{'videoId': 'x', 'frame': 5}]},
             3: {'aliases': [{'videoId': 'y', 'frame': 0}]}}
        self.assertLess(edge_priority(1, 3, 20, p, {(1, 3)}), edge_priority(1, 2, 200, p, set()))
        self.assertLess(edge_priority(1, 2, 20, p, set()), edge_priority(1, 3, 200, p, set()))

    def test_empty_native_features_are_preserved(self):
        k, d, m, r = canonical_features(np.empty((0, 6), np.float32), np.empty((0, 128), np.uint8))
        self.assertEqual(k.shape, (0, 6))
        self.assertEqual(d.shape, (0, 128))
        self.assertEqual(len(m), 0)

    @unittest.skipUnless(os.getenv('CORRECTED_SFM_ARTIFACT'), 'set CORRECTED_SFM_ARTIFACT for persisted audit')
    def test_actual_artifact_native_tracks_lens_and_source_hashes(self):
        out = Path(os.environ['CORRECTED_SFM_ARTIFACT'])
        report = json.loads((out / 'report.json').read_text())
        self.assertEqual(report['unique_images'], 272)
        self.assertEqual(len(report['selectedVideos']), 34)
        self.assertFalse(report['settings']['heldout_training_used'])
        self.assertTrue(report['source_artifact_unchanged'])
        hashes = json.loads((out / 'source-artifact-sha256.json').read_text())
        for p, h in hashes.items():
            path = Path(p)
            if not path.is_absolute():
                path = Path(__file__).resolve().parents[1] / path
            self.assertEqual(sha256(path), h, p)
        maps = json.loads((out / 'feature-lineage.json').read_text())['images']
        self.assertEqual(len(maps), 272)
        with closing(sqlite3.connect(f'file:{out}/database.db?mode=ro', uri=True)) as db:
            with closing(sqlite3.connect(f'file:{SOURCE}/database.db?mode=ro', uri=True)) as original:
                xy_by_name = {}
                for iid, name in db.execute('SELECT image_id,name FROM images'):
                    nr, nc, data = db.execute('SELECT rows,cols,data FROM keypoints WHERE image_id=?', (iid,)).fetchone()
                    keypoints = np.frombuffer(data or b'', np.float32).reshape(nr, nc)
                    nr0, nc0, data0 = original.execute('SELECT rows,cols,data FROM keypoints WHERE image_id=?', (iid,)).fetchone()
                    raw = np.frombuffer(data0 or b'', np.float32).reshape(nr0, nc0)
                    lineage = maps[str(iid)]
                    np.testing.assert_array_equal(keypoints[np.array(lineage['original_to_canonical'], int), :2], raw[:, :2])
                    self.assertEqual(len(np.unique(keypoints[:, :2], axis=0)), len(keypoints))
                    nr, nc, data = db.execute('SELECT rows,cols,data FROM descriptors WHERE image_id=?', (iid,)).fetchone()
                    nr0, nc0, data0 = original.execute('SELECT rows,cols,data FROM descriptors WHERE image_id=?', (iid,)).fetchone()
                    descriptors = np.frombuffer(data or b'', np.uint8).reshape(nr, nc)
                    raw_descriptors = np.frombuffer(data0 or b'', np.uint8).reshape(nr0, nc0)
                    np.testing.assert_array_equal(descriptors, raw_descriptors[np.array(lineage['canonical_to_original_representative'], int)])
                    xy_by_name[name] = keypoints[:, :2].astype(float)
        groups = {int(i): g for i, g in json.loads((out / 'capture-groups.json').read_text())['groups'].items()}
        for t in json.loads((out / 'trusted-tracks.json').read_text()):
            obs = t['observations']
            self.assertEqual(len(obs), len({i for i, k in obs}))
            self.assertGreaterEqual(len({groups[i] for i, k in obs}), 3)
        for comp in report['components']:
            folder = out / comp['path']
            rec = pycolmap.Reconstruction(folder / 'model')
            self.assertEqual(filter_trusted(rec, groups, require_positive=True), {})
            for c in rec.cameras.values():
                np.testing.assert_array_equal(c.params, [report['settings']['common_focal_px'], 160, 120])
            ba = json.loads((folder / 'safe-bundle-report.json').read_text())
            if 'final' in ba:
                self.assertTrue(ba['final']['valid'])
                self.assertEqual(ba['final']['invalid_observations'], 0)
                self.assertEqual(ba['initial']['observations'], ba['final']['observations'])
                self.assertLessEqual(ba['final']['cost'], ba['initial']['cost'])
            cameras = json.loads((folder / 'cameras.json').read_text())['cameras']
            points = json.loads((folder / 'points.json').read_text())
            supported = {o['image'] for p in points for o in p['observations']}
            self.assertTrue(all(c['image'] in supported for c in cameras))
            for point in points:
                self.assertGreaterEqual(len({o['capture_group'] for o in point['observations']}), 3)
                self.assertEqual(len(point['observations']), len({o['image'] for o in point['observations']}))
                for o in point['observations']:
                    np.testing.assert_array_equal(o['xy'], xy_by_name[o['image']][o['canonical_keypoint']])
                    image = rec.find_image_with_name(o['image'])
                    q = image.cam_from_world() * point['xyz']
                    self.assertGreater(q[2], 0)
                    uvw = rec.cameras[image.camera_id].calibration_matrix() @ q
                    error = float(np.linalg.norm(uvw[:2] / uvw[2] - o['xy']))
                    self.assertAlmostEqual(error, o['error_px'], places=8)
                    self.assertLessEqual(error, 3)


if __name__ == '__main__':
    unittest.main()

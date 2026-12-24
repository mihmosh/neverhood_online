"""Blind-safe temporal selection and actual-native LK/feature integrity tests."""
from contextlib import closing
import json
import os
from pathlib import Path
import sqlite3
import tempfile
import unittest

import cv2
import numpy as np

import world_selected_sfm_corrected as corrected
from world_selected_sfm_temporal import (
    FOCAL, RESERVED, SOURCE, exclusions, feature_bank, guided_pairs, lk_pairs,
    midpoint_frames, prioritized_tracks,
)
from world_sparse import sha256
from world_selected_sfm import rgb_digest


class TemporalTests(unittest.TestCase):
    def test_midpoint_selection_excludes_both_identity_and_rgb_before_pixels(self):
        metadata = [dict(frame=f, rgbSHA256=f'rgb{f}') for f in range(11)]
        metadata[4]['rgbSHA256'] = 'blind-alias'
        chosen, rejected = midpoint_frames([0, 5, 10], metadata,
            {('video', 2), ('video', 7)}, {'blind-alias', 'rgb8'}, 'video')
        self.assertEqual([r['frame'] for r in chosen], [3, 6])
        self.assertEqual(rejected, [])
        self.assertTrue(all(a < r['frame'] < b for r in chosen for a, b in [r['gap']]))

    def test_gap_with_no_blind_safe_frame_is_explicitly_unfilled(self):
        metadata = [dict(frame=f, rgbSHA256=f'rgb{f}') for f in range(5)]
        chosen, rejected = midpoint_frames([0, 2, 4], metadata,
            {('v', 1)}, {'rgb3'}, 'v')
        self.assertFalse(chosen)
        self.assertEqual(len(rejected), 2)

    def test_reserved_manifests_are_metadata_only(self):
        with tempfile.TemporaryDirectory(dir='/tmp/kilo') as folder:
            paths = [Path(folder) / f'{i}.json' for i in range(2)]
            for i, p in enumerate(paths):
                p.write_text(json.dumps(dict(observations=[dict(videoId='v', frame=i,
                    rgbSHA256=f'blind{i}', nativePath='/must-never-open/heldout.png')])))
            ids, rgb, rows = exclusions(paths)
            self.assertEqual(ids, {('v', 0), ('v', 1)})
            self.assertEqual(rgb, {'blind0', 'blind1'})
            self.assertEqual(len(rows), 2)

    def test_lk_tracks_land_on_actual_sift_of_same_translated_texture(self):
        rng = np.random.default_rng(42)
        gray = cv2.GaussianBlur(rng.integers(0, 256, (240, 320), np.uint8), (3, 3), .7)
        shift = np.array([4., 3.])
        moved = cv2.warpAffine(gray, np.array([[1., 0., shift[0]], [0., 1., shift[1]]]), (320, 240))
        sift = cv2.SIFT_create(nfeatures=350)
        a, _ = sift.detectAndCompute(gray, None)
        b, _ = sift.detectAndCompute(moved, None)
        xa = np.array([p.pt for p in a], np.float32)
        xb = np.array([p.pt for p in b], np.float32)
        matches, evidence = lk_pairs(gray, moved, xa, xb)
        self.assertGreater(len(matches), 50)
        self.assertEqual(len(set(matches[:, 0])), len(matches))
        self.assertEqual(len(set(matches[:, 1])), len(matches))
        delta = xb[matches[:, 1]] - xa[matches[:, 0]]
        self.assertLess(float(np.percentile(np.linalg.norm(delta - shift, axis=1), 90)), .3)
        self.assertTrue(all(e['fb_px'] <= .5 and e['target_sift_snap_px'] <= 1 for e in evidence))

    def test_empty_features_cannot_invent_flow_correspondence(self):
        gray = np.zeros((40, 40), np.uint8)
        matches, evidence = lk_pairs(gray, gray, np.empty((0, 2)), np.empty((0, 2)))
        self.assertEqual(matches.shape, (0, 2))
        self.assertEqual(evidence, [])

    def test_guided_descriptor_pairs_do_not_add_old_old_exhaustive_pairs(self):
        names = {i: f'{i}.png' for i in range(1, 13)}
        snapshot = dict(uniqueImages=[dict(file=names[i], aliases=[dict(videoId='v', frame=i)]) for i in names])
        appearance = {i: np.array([float(i)]) for i in names}
        guided, adjacent = guided_pairs(names, snapshot, set(range(1, 11)), appearance)
        self.assertTrue(all(a > 10 or b > 10 for a, b in guided))
        self.assertIn((10, 11), adjacent)
        self.assertLessEqual(len(guided), 20)

    def test_geometrically_verified_lk_precedes_conflicting_cross_video_alias(self):
        class Geometry:
            def __init__(self, matches):
                self.inlier_matches = np.array(matches, np.uint32)
        provenance = {i: dict(aliases=[dict(videoId=str(i), frame=0)]) for i in range(1, 5)}
        geometry = [(1, 2, Geometry([(0, 0)])), (2, 3, Geometry([(0, 0)])),
                    (1, 4, Geometry([(1, 0)])), (3, 4, Geometry([(0, 0)]))]
        tracks, lookup, audit = prioritized_tracks(geometry, provenance, set(),
            {i: i for i in provenance}, {(1, 2): {(0, 0)}, (2, 3): {(0, 0)}})
        self.assertEqual(lookup[(1, 0)], lookup[(3, 0)])
        self.assertTrue(all(len(t) == len({i for i, k in t}) for t in tracks))
        self.assertGreater(audit['conflicting_merges_rejected'], 0)
        self.assertEqual(audit['geometrically_verified_lk_matches'], 2)

    @unittest.skipUnless(os.getenv('TEMPORAL_SFM_ARTIFACT'), 'set TEMPORAL_SFM_ARTIFACT for persisted input/model audit')
    def test_actual_native_bank_blind_exclusion_tracks_and_true_cost(self):
        out = Path(os.environ['TEMPORAL_SFM_ARTIFACT'])
        report = json.loads((out / 'report.json').read_text())
        self.assertTrue(report['components'])
        self.assertTrue(report['source_artifact_unchanged'])
        snapshot = json.loads((out / 'source-snapshot.json').read_text())
        ids, rgb, _ = exclusions(RESERVED)
        self.assertLessEqual(len(snapshot['observations']), 510)
        self.assertGreater(len(snapshot['observations']), 272)
        self.assertEqual(len(snapshot['selectedVideos']), 34)
        self.assertTrue(all((a['videoId'], a['frame']) not in ids and a['rgbSHA256'] not in rgb
                            for a in snapshot['observations']))
        before = feature_bank(SOURCE / 'database.db')
        raw = feature_bank(out / 'measurement-source/database.db')
        for i, name in before[0].items():
            self.assertEqual(raw[0][i], name)
            np.testing.assert_array_equal(raw[1][i], before[1][i])
            np.testing.assert_array_equal(raw[2][i], before[2][i])
        for pid, matches in before[3].items():
            self.assertLessEqual(set(map(tuple, matches)), set(map(tuple, raw[3][pid])))
        canonical = feature_bank(out / 'database.db')
        lineage = json.loads((out / 'feature-lineage.json').read_text())['images']
        for i, mapping in lineage.items():
            i = int(i)
            np.testing.assert_array_equal(canonical[1][i][np.array(mapping['original_to_canonical'], int), :2], raw[1][i][:, :2])
        lk = json.loads((out / 'temporal-lk.json').read_text())
        lk_canonical = {}
        for pair in lk['pairs']:
            a, b = pair['image_ids']
            ma, mb = lineage[str(a)]['original_to_canonical'], lineage[str(b)]['original_to_canonical']
            lk_canonical[(a, b)] = {(ma[x], mb[y]) for x, y in pair['matches']}
            self.assertEqual(len(pair['matches']), len(pair['observations']))
            for (x, y), evidence in zip(pair['matches'], pair['observations']):
                self.assertEqual([x, y], [evidence['source_keypoint'], evidence['target_keypoint']])
                self.assertLessEqual(evidence['fb_px'], .5)
                snap = float(np.linalg.norm(raw[1][b][y, :2] - evidence['flow_target']))
                self.assertLessEqual(snap, 1.)
                self.assertAlmostEqual(snap, evidence['target_sift_snap_px'], places=6)
        graph = json.loads((out / 'native-feature-graph.json').read_text())
        verified = sum(len(lk_canonical.get(tuple(e['image_ids']), set()) & set(map(tuple, e['matches']))) for e in graph['edges'])
        audit = json.loads((out / 'track-audit.json').read_text())
        self.assertEqual(verified, audit['final']['geometrically_verified_lk_matches'])
        self.assertGreater(verified, 0)
        for image in snapshot['uniqueImages']:
            image_path = out / 'images' / image['file']
            self.assertEqual(rgb_digest(image_path)[0], image['rgbSHA256'])
            self.assertEqual(sha256(image_path), image['aliases'][0]['pngSHA256'])
        for p, h in json.loads((out / 'source-artifact-sha256.json').read_text()).items():
            self.assertEqual(sha256(Path(p)), h, p)
        groups = {int(i): g for i, g in json.loads((out / 'capture-groups.json').read_text())['groups'].items()}
        for track in json.loads((out / 'trusted-tracks.json').read_text()):
            obs = track['observations']
            self.assertEqual(len(obs), len({i for i, k in obs}))
            self.assertGreaterEqual(len({groups[i] for i, k in obs}), 3)
        self.assertEqual(report['settings']['common_focal_px'], FOCAL)
        for component in report['components']:
            folder = out / component['path']
            bundle = json.loads((folder / 'safe-bundle-report.json').read_text())
            self.assertTrue(bundle['final']['valid'])
            self.assertEqual(bundle['final']['invalid_observations'], 0)
            self.assertEqual(bundle['initial']['observations'], bundle['final']['observations'])
            self.assertLessEqual(bundle['final']['cost'], bundle['initial']['cost'])
            for iteration in bundle['iterations']:
                for trial in iteration['trials']:
                    if not trial['valid']:
                        self.assertIsNone(trial['cost'])
                if 'accepted_alpha' in iteration:
                    accepted = next(t for t in iteration['trials'] if t['alpha'] == iteration['accepted_alpha'])
                    self.assertTrue(accepted['valid'])
                    self.assertLess(accepted['cost'], iteration['before']['cost'])
            rec = corrected.pycolmap.Reconstruction(folder / 'model')
            self.assertFalse(corrected.filter_trusted(rec, groups, require_positive=True))
            for camera in rec.cameras.values():
                np.testing.assert_array_equal(camera.params, [FOCAL, 160, 120])
            exported = json.loads((folder / 'points.json').read_text())
            support = set()
            for point in exported:
                self.assertEqual(len(point['observations']), len({o['image'] for o in point['observations']}))
                self.assertGreaterEqual(len({o['capture_group'] for o in point['observations']}), 3)
                for observation in point['observations']:
                    image = rec.find_image_with_name(observation['image'])
                    support.add(image.name)
                    native = canonical[1][image.image_id][observation['keypoint'], :2]
                    np.testing.assert_array_equal(native, observation['xy'])
                    q = image.cam_from_world() * point['xyz']
                    self.assertGreater(q[2], 0)
                    predicted = rec.cameras[image.camera_id].calibration_matrix() @ q
                    error = float(np.linalg.norm(predicted[:2] / predicted[2] - native))
                    self.assertAlmostEqual(error, observation['error_px'], places=8)
                    self.assertLessEqual(error, 3)
            cameras = json.loads((folder / 'cameras.json').read_text())['cameras']
            self.assertTrue(all(c['image'] in support for c in cameras))


if __name__ == '__main__':
    unittest.main()

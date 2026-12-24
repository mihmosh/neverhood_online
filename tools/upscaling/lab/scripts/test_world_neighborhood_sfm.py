import json
import os
from pathlib import Path
import unittest

import numpy as np

from world_neighborhood_sfm import cycle_counts, deduplicate, native_intrinsics, options, rotation_angle
from world_hybrid_prior import resize_matrix
from world_sparse import sha256, stats


class NeighborhoodTests(unittest.TestCase):
    def test_anisotropic_native_intrinsics_halfpixel_inverse(self):
        K = np.array([[330., 0, 159.2], [0, 360., 120.3], [0, 0, 1.]])
        processed = resize_matrix([320, 240], [336, 252]) @ K
        np.testing.assert_allclose(native_intrinsics(processed, [320, 240], [336, 252]), K, atol=1e-12)
        self.assertNotEqual(K[0, 0], K[1, 1])

    def test_sha_union_excludes_heldout_aliases(self):
        records = [{'clip': '020c1001', 'frame': 0, 'sha256': 'a'},
                   {'clip': 'other', 'frame': 4, 'sha256': 'a'},
                   {'clip': '020c1001', 'frame': 11, 'sha256': 'b'},
                   {'clip': 'other', 'frame': 1, 'sha256': 'held'}]
        union = deduplicate(records, {'held'})
        self.assertEqual(len(union), 1)
        self.assertEqual(len(union[0]['aliases']), 2)

    def test_feature_cycles_are_not_automatically_closed(self):
        edges = {(1, 2): [(0, 1), (2, 3)], (2, 3): [(1, 4), (3, 5)],
                 (1, 3): [(0, 4), (2, 9)]}
        row = cycle_counts(edges)[0]
        self.assertEqual(row['candidate_paths'], 2)
        self.assertEqual(row['closed_feature_cycles'], 1)

    def test_options(self):
        self.assertFalse(options(False).ba_refine_focal_length)
        self.assertTrue(options(True).ba_refine_focal_length)
        self.assertFalse(options(True).ba_refine_principal_point)
        self.assertTrue(options(True).multiple_models)
        self.assertEqual(options(True).num_threads, 2)
        self.assertEqual(rotation_angle(np.eye(3)), 0.)

    @unittest.skipUnless(os.environ.get('NEIGHBORHOOD_SFM_RUN'), 'Set NEIGHBORHOOD_SFM_RUN for artifact audit')
    def test_actual_artifacts(self):
        root = Path(os.environ['NEIGHBORHOOD_SFM_RUN'])
        report = json.loads((root/'report.json').read_text())
        self.assertTrue(report['inputs_unchanged'])
        for path, h in report['input_sha256'].items():
            self.assertEqual(sha256(Path(path)), h)
        union = json.loads((root/'union.json').read_text())
        self.assertEqual(len({r['sha256'] for r in union}), len(union))
        self.assertFalse(any(a['clip'] == '020c1001' and 11 <= a['frame'] <= 15 for r in union for a in r['aliases']))
        prior = report['settings'].get('calibration_prior')
        if prior:
            with np.load(Path(prior['source'])/'predictions.npz', allow_pickle=False) as archive:
                median = np.median(archive['intrinsics'].astype(float), axis=0)
            np.testing.assert_array_equal(median, prior['median_processed_K'])
            np.testing.assert_allclose(np.linalg.solve(np.array(prior['native_to_processed_halfpixel_matrix']), median), prior['native_K'], atol=1e-12)
        for config in report['configurations']:
            if config['status'] == 'failed_no_model':
                self.assertTrue(config['name'].startswith('learned-'))
                self.assertEqual(config['components'], [])
                continue
            self.assertEqual(config['status'], 'completed')
            for row in config['components']:
                folder = Path(row['path'])
                points = json.loads((folder/'points.json').read_text())
                cams = json.loads((folder/'cameras.json').read_text())['cameras']
                byname = {c['image']: c for c in cams}
                byid = {p['id']: p for p in points}
                Ks = [c['K'] for c in cams]
                self.assertTrue(all(np.allclose(K, Ks[0]) for K in Ks))
                if config['name'] == 'fixed-200':
                    self.assertEqual(Ks[0][0][0], 200.)
                if config['name'] == 'neural-prior':
                    np.testing.assert_allclose(Ks[0], report['settings']['calibration_prior']['native_K'], atol=1e-12)
                errors = []
                for p in points:
                    self.assertGreaterEqual(p['max_parallax_deg'], 1.)
                    rays = []
                    for o in p['observations']:
                        c = byname[o['image']]
                        ray = np.array(p['xyz'])-c['center']
                        rays.append(ray/np.linalg.norm(ray))
                        X = np.array(c['R']) @ p['xyz'] + c['t']
                        q = np.array(c['K']) @ X
                        err = np.linalg.norm(q[:2]/q[2]-o['xy'])
                        self.assertGreater(X[2], 0)
                        self.assertLessEqual(err, 3.+1e-8)
                        self.assertAlmostEqual(err, o['error_px'], places=6)
                        errors.append(err)
                    dots = np.array(rays) @ np.array(rays).T
                    parallax = np.degrees(np.arccos(np.clip(dots.min(), -1, 1)))
                    self.assertAlmostEqual(parallax, p['max_parallax_deg'], places=6)
                self.assertAlmostEqual(stats(errors)['rmse'], row['metrics']['reprojection_px']['rmse'])
                for h in json.loads((folder/'heldout.json').read_text()):
                    if h['status'] != 'localized':
                        continue
                    c = byname[h['file']]
                    splits = {'fit': set(), 'test': set()}
                    testerrors = []
                    for o in h['correspondences']:
                        splits[o['split']].add(o['point_id'])
                        X = np.array(c['R']) @ byid[o['point_id']]['xyz'] + c['t']
                        q = np.array(c['K']) @ X
                        err = np.linalg.norm(q[:2]/q[2]-o['xy'])
                        self.assertAlmostEqual(err, o['error_px'], places=6)
                        if o['split'] == 'test':
                            testerrors.append(err)
                    self.assertFalse(splits['fit'] & splits['test'])
                    self.assertAlmostEqual(stats(testerrors)['rmse'], h['test_reprojection_px']['rmse'])
                print(json.dumps({'config': config['name'], 'component': row['id'],
                    'registered': row['registered_cameras'], 'focal': row['common_focal_px'],
                    'points': len(points), 'train_error': row['metrics']['reprojection_px'],
                    'parallax': row['metrics']['max_track_parallax_deg'],
                    'clips': row['per_clip_support'], 'cross_clip_points': row['cross_clip_points'],
                    'closure': row['closure_summary'],
                    'holdout': [{k: v for k, v in h.items() if k in ('sourceFrame', 'status', 'test_reprojection_px', 'test_under_3px', 'test_count')} for h in row['heldout_summary']]}))


if __name__ == '__main__':
    unittest.main()

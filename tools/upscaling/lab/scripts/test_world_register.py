import json
import os
from pathlib import Path
import unittest
import numpy as np
from world_register import accepted, diameter, motion_metrics, rotation_control
from world_sparse import sha256, stats


class RegisterTests(unittest.TestCase):
    def test_diameter(self):
        self.assertEqual(diameter([]), 0.)
        self.assertEqual(diameter([[0, 0, 0], [3, 4, 0]]), 5.)

    def test_motion_normalization(self):
        base = [{'image': str(i), 'R': np.eye(3).tolist(), 'center': [2*i, 0, 0]} for i in range(2)]
        new = [{'image': 'new', 'R': np.eye(3).tolist(), 'center': [4, 0, 0]}]
        m = motion_metrics(base, new)
        self.assertEqual(m['camera_offsets'][0]['distance_over_base_diameter'], 1.)
        self.assertEqual(m['camera_offsets'][0]['rotation_from_nearest_base_deg'], 0.)

    def test_reject_pnp_without_support(self):
        self.assertFalse(accepted({'status': 'failed_pnp'}))
        row = {'status': 'localized', 'fit_inliers': 20, 'test_count': 20,
               'test_positive_depth_fraction': 1., 'test_under_3px': 18,
               'test_reprojection_px': {'median': 1.}}
        self.assertTrue(accepted(row))
        row['test_under_3px'] = 9
        self.assertFalse(accepted(row))

    def test_rotation_control_does_not_select_on_test_errors(self):
        rng = np.random.default_rng(4)
        X = rng.normal(size=(30, 3)) + [0, 0, 8]
        K = np.array([[200., 0, 160], [0, 200., 120], [0, 0, 1]])
        uv = X @ K.T
        uv = uv[:, :2]/uv[:, 2:]
        uv[15:] += [100, 0]
        obs = [{'point_id': i, 'xy': uv[i].tolist(), 'split': 'fit' if i < 15 else 'test'} for i in range(30)]
        row = {'status': 'localized', 'file': 'new', 'fit_count': 15, 'fit_inliers': 15,
               'correspondences': obs, 'test_reprojection_px': stats([100]*15), 'test_under_3px': 0}
        cam = {'image': 'new', 'R': np.eye(3).tolist(), 'K': K.tolist(), 'center': [0, 0, 0]}
        result = rotation_control([{'id': i, 'xyz': x.tolist()} for i, x in enumerate(X)], [row], [cam])
        self.assertEqual(len(result['frames']), 1)
        self.assertAlmostEqual(result['frames'][0]['test_reprojection_px']['median'], 100.)

    @unittest.skipUnless(os.environ.get('WORLD_REGISTER_RUN'), 'Set WORLD_REGISTER_RUN for artifact audit')
    def test_artifacts(self):
        root = Path(os.environ['WORLD_REGISTER_RUN'])
        report = json.loads((root/'report.json').read_text())
        changed = [p for p, h in report['base_files_sha256'].items() if sha256(Path(p)) != h]
        self.assertTrue(report['base_files_unchanged'], changed)
        self.assertTrue(report['clip_inputs_unchanged'])
        for path, digest in report['base_files_sha256'].items():
            self.assertEqual(sha256(Path(path)), digest)
        for clip in report['clips']:
            for row in clip['runs']:
                dest = root/clip['clip']/f"focal-{row['focal_px']}"
                base = Path(report['base'])/f"focal-{row['focal_px']}"
                self.assertEqual(sha256(dest/'points.json'), sha256(base/'points.json'))
                self.assertEqual(sha256(dest/'points.ply'), sha256(base/'points.ply'))
                points = {p['id']: p['xyz'] for p in json.loads((dest/'points.json').read_text())}
                cameras = {c['image']: c for c in json.loads((dest/'all_candidate_cameras.json').read_text())}
                rows = json.loads((dest/'registration.json').read_text())
                self.assertEqual(sum(accepted(r) for r in rows), row['accepted_frames'])
                selected = [r for r in rows if accepted(r)]
                errs = [o['error_px'] for r in selected for o in r['correspondences'] if o['split'] == 'test']
                control = json.loads((dest/'rotation_control.json').read_text())
                names = {r['file'] for r in selected}
                rotation_errors = [e for f in control.get('frames', []) if f['image'] in names for e in f['test_errors_px']]
                print(json.dumps({'clip': clip['clip'], 'focal': row['focal_px'],
                      'pnp_localized': row['pnp_localized_frames'], 'accepted': row['accepted_frames'],
                      'accepted_source_frames': [r['sourceFrame'] for r in selected],
                      'accepted_test_errors': stats(errs),
                      'accepted_under3': sum(r['test_under_3px'] for r in selected),
                      'rotation_only_test_errors_same_frames': stats(rotation_errors),
                      'normalized_diameter': row['motion']['registered_diameter_over_base'],
                      'offsets': [o['distance_over_base_diameter'] for o in row['motion']['camera_offsets']]}))
                for r in rows:
                    if r['status'] != 'localized':
                        continue
                    c = cameras[r['file']]
                    fit, test, errors = set(), set(), []
                    for o in r['correspondences']:
                        (test if o['split'] == 'test' else fit).add(o['point_id'])
                        xyz = np.array(c['R']) @ points[o['point_id']] + c['t']
                        q = np.array(c['K']) @ xyz
                        err = np.linalg.norm(q[:2]/q[2]-o['xy'])
                        self.assertAlmostEqual(err, o['error_px'], places=6)
                        if o['split'] == 'test':
                            errors.append(err)
                    self.assertFalse(fit & test)
                    self.assertAlmostEqual(stats(errors)['rmse'], r['test_reprojection_px']['rmse'])


if __name__ == '__main__':
    unittest.main()

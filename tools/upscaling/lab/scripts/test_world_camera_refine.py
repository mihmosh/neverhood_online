import os
from pathlib import Path
import unittest

import numpy as np

from world_camera_refine import (calibrate_inliers, fit_pose, project, registration_gate,
                                  split_group, plan_sources)
from world_hybrid_prior import digest, read_json, unproject
from world_camera_refine import summarize


class CameraRefineTests(unittest.TestCase):
    def test_gate_retains_outliers(self):
        errors = np.array([1.]*6+[100.]*6)
        self.assertTrue(registration_gate(12, errors, np.ones(12)))
        self.assertFalse(registration_gate(11, errors, np.ones(12)))
        self.assertFalse(registration_gate(12, errors[:11], np.ones(11)))
        self.assertFalse(registration_gate(12, errors, np.r_[-1., np.ones(11)]))

    def test_fit_does_not_use_test_observations(self):
        rng = np.random.default_rng(4)
        points = rng.uniform([-2, -1, 4], [2, 1, 8], (120, 3))
        k = np.array([[210., 0, 168.025], [0, 210., 126.025], [0, 0, 1.]])
        pose = np.eye(4)
        pose[:3, 3] = [.3, .1, -.1]
        pixels, _ = project(points, k, pose)
        test = np.arange(120) % 3 == 0
        first = fit_pose(points, pixels, k, test, np.array([1.05, 1.05]))
        altered = pixels.copy()
        altered[test] += 20
        second = fit_pose(points, altered, k, test, np.array([1.05, 1.05]))
        np.testing.assert_array_equal(first['pose'], second['pose'])
        self.assertTrue(first['accepted'])
        self.assertFalse(second['accepted'])

    def test_depth_calibration_no_outer_test_leak(self):
        raw = np.linspace(1, 4, 400).reshape(20, 20)
        rows = [{'xy_processed': [i % 20, i//20], 'pixel_group': [i, 2*i],
                 'split': 'test' if i % 3 == 0 else 'fit'} for i in range(200)]
        fit = np.array([r['split'] == 'fit' for r in rows])
        depths = raw.ravel()[:200]*2
        _, first = calibrate_inliers(raw, rows, {'fit_inliers': fit, 'depths': depths})
        depths[~fit] *= 100
        calibrated, second = calibrate_inliers(raw, rows, {'fit_inliers': fit, 'depths': depths})
        self.assertEqual(first['selected_method'], second['selected_method'])
        self.assertEqual(first['models'][0]['scale'], second['models'][0]['scale'])
        self.assertTrue(np.isfinite(calibrated).all() and (calibrated > 0).all())
        self.assertFalse(set(first['inner_fit_correspondence_indices']) & set(first['inner_test_correspondence_indices']))

    def test_split_deterministic(self):
        self.assertEqual(split_group((1, 2)), split_group((1, 2)))

    def test_extra_schema_dedup_and_stable_collision_ids(self):
        a = {'file': 'a.png', 'sha256': 'a', 'sourceFrame': 100000,
             'sourceClipHash': 'clip-a', 'sourceVideoFrame': 1}
        b = dict(a, file='b.png', sha256='b', sourceClipHash='clip-b')
        documents = [{'samples': [a]}, {'samples': [dict(a), b]}]
        records, duplicates = plan_sources(documents, [Path('/tmp/a'), Path('/tmp/b')], [])
        self.assertEqual(len(records), 2)
        self.assertEqual(len(duplicates), 1)
        self.assertEqual(records[0]['sample']['sourceFrame'], 100000)
        self.assertNotEqual(records[1]['sample']['sourceFrame'], 100000)
        self.assertEqual(records[1]['sample']['inputSourceFrame'], 100000)
        self.assertEqual(records, plan_sources(documents, [Path('/tmp/a'), Path('/tmp/b')], [])[0])
        self.assertEqual(b['sourceFrame'], 100000)
        with self.assertRaises(ValueError):
            plan_sources([{'samples': [dict(b, sourceVideoFrame=None)]}], [Path('/tmp/a')], [])
        with self.assertRaises(ValueError):
            plan_sources(documents, [Path('/tmp/a'), Path('/tmp/b')], [{'sha256': 'b'}])


@unittest.skipUnless(os.environ.get('CAMERA_REFINE_ARTIFACT'), 'Set CAMERA_REFINE_ARTIFACT for actual candidate audit')
class CameraRefineArtifactTests(unittest.TestCase):
    def test_artifact(self):
        output = Path(os.environ['CAMERA_REFINE_ARTIFACT'])
        run = read_json(output/'run.json')
        report = read_json(output/'refinement.json')
        evaluation = read_json(output/'heldout-evaluation.json')
        self.assertEqual(evaluation['input_run_sha256'], digest(output/'run.json'))
        self.assertLess(report['peak_rss_mib'], 1024)
        for path, expected in run['input_hashes'].items():
            self.assertEqual(digest(path), expected)
        for name, expected in run['artifacts'].items():
            self.assertEqual(digest(output/name), expected['sha256'])
        depth_relative = []
        original_relative = []
        methods = {}
        with np.load(output/'predictions.npz') as result, np.load(Path(run['authoritative_base'])/'predictions.npz') as base:
            for key in ('camera_poses', 'intrinsics', 'depth_z', 'rgb', 'source_frames'):
                np.testing.assert_array_equal(result[key][:20], base[key])
            self.assertTrue(np.isfinite(result['depth_z']).all() and (result['depth_z'] > 0).all())
            references = run['original_array_references']
            for directory in sorted({r['run'] for r in references}):
                with np.load(Path(directory)/'predictions.npz') as original:
                    for i, reference in enumerate(references):
                        if reference['run'] != directory:
                            continue
                        for key in ('rgb', 'intrinsics'):
                            np.testing.assert_array_equal(result[key][i], original[key][reference['input_index']])
                        self.assertEqual(run['samples'][i]['sha256'], reference['original_sample']['sha256'])
            self.assertEqual(len({s['sha256'] for s in run['samples']}), len(run['samples']))
            self.assertEqual(len(set(result['source_frames'].tolist())), len(run['samples']))
            if os.environ.get('CAMERA_REFINE_PREVIOUS'):
                previous = Path(os.environ['CAMERA_REFINE_PREVIOUS'])
                old_report = read_json(previous/'refinement.json')
                old_frames = {r['sample']['sha256']: r for r in old_report['frames']}
                for row in report['frames']:
                    if row['sample']['sha256'] not in old_frames:
                        continue
                    old = old_frames[row['sample']['sha256']]
                    self.assertEqual(row['accepted'], old['accepted'])
                    self.assertEqual(row.get('refined_errors_native'), old.get('refined_errors_native'))
                    self.assertEqual(row.get('depth_calibration'), old.get('depth_calibration'))
                with np.load(previous/'predictions.npz') as old:
                    for key in result.files:
                        np.testing.assert_array_equal(result[key][:len(old[key])], old[key])
            for i, sample in enumerate(run['samples']):
                depth = result['depth_z'][i, ..., 0]
                np.testing.assert_allclose(result['pts3d'][i], unproject(depth, result['intrinsics'][i], result['camera_poses'][i]), atol=1e-6)
                if not sample.get('sourceClipHash'):
                    continue
                row = next(r for r in report['frames'] if r['sample'] == sample)
                self.assertTrue(row['accepted'])
                test = np.array([c['split'] == 'test' for c in row['correspondences']])
                self.assertTrue(registration_gate(len(row['fit_inlier_indices']), np.array(row['refined_errors_native'])[test], np.array(row['refined_point_depths'])[test]))
                points = np.array([c['point3d'] for c in row['correspondences']])
                pixels = np.array([c['xy_processed'] for c in row['correspondences']])
                uv, _ = project(points, result['intrinsics'][i], result['camera_poses'][i])
                np.testing.assert_allclose(np.linalg.norm((uv-pixels)/1.05, axis=1), row['refined_errors_native'], atol=1e-4)
                inner = row['depth_calibration']
                self.assertFalse(set(inner['inner_fit_correspondence_indices']) & set(inner['inner_test_correspondence_indices']))
                self.assertFalse(set(np.flatnonzero(test)) & set(inner['fit_inlier_correspondence_indices']))
                groups = [tuple(c['pixel_group']) for c in row['correspondences']]
                self.assertEqual(len(groups), len(set(groups)))
                self.assertFalse({g for g, t in zip(groups, test) if t} & {g for g, t in zip(groups, test) if not t})
                if not row['initial_pose_in_base_gauge']:
                    self.assertNotIn('initial_errors_native', row)
                    # Recompute solely from source K and image/base point correspondences.
                    # No raw source pose/world array is an input to this fit.
                    independent = fit_pose(points, pixels, result['intrinsics'][i].astype(float), test, np.array([1.05, 1.05]))
                    np.testing.assert_allclose(independent['pose'], row['refined_camera_pose'], atol=1e-10)
                target = np.array(inner['target_sparse_depths_all_correspondences'])
                selected = next(m for m in inner['models'] if m['method'] == inner['selected_method'])
                methods[inner['selected_method']] = methods.get(inner['selected_method'], 0)+1
                positive = test & (target > 0)
                depth_relative.extend(np.abs(np.array(selected['sparse_depth_residuals_all_correspondences'])[positive])/target[positive])
                original_relative.extend(np.abs(np.array(inner['raw_sparse_depths_all_correspondences'])[positive]-target[positive])/target[positive])
            print({'depth_range': [float(result['depth_z'].min()), float(result['depth_z'].max())],
                   'selected_depth_methods': methods,
                   'attempted_extra_clips': sorted({r['sample']['sourceClipHash'] for r in report['frames']}),
                   'duplicate_count': len(report['exact_sha_duplicates']),
                   'original_outer_test_relative_depth': summarize(original_relative),
                   'calibrated_outer_test_relative_depth': summarize(depth_relative)}, flush=True)


if __name__ == '__main__':
    unittest.main()

"""CPU integration tests with known synthetic cameras and native feature tracks."""
import ast
import copy
import itertools
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import numpy as np
from PIL import Image
import pycolmap

import world_game_sfm as sfm


class CameraFoundationTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(dir=sfm.BASE)
        self.root = Path(self.temp.name)

    def tearDown(self):
        self.temp.cleanup()

    def fixture(self):
        rng = np.random.default_rng(42)
        K = np.array([[250., 0, 160], [0, 255., 120], [0, 0, 1]])
        xyz = rng.uniform([-1.6, -.9, 4], [1.6, .9, 9], (160, 3))
        records = []
        for i in range(4):
            key = f'image{i}'
            png, feature = self.root/(key+'.png'), self.root/(key+'.npz')
            rgb = rng.integers(0, 256, (240, 320, 3), dtype=np.uint8)
            Image.fromarray(rgb).save(png)
            camera_xyz = xyz-np.array([(i-1.5)*.45, 0, 0])
            projected = camera_xyz@K.T
            xy = projected[:, :2]/projected[:, 2:]
            np.savez(feature, xy=xy.astype(np.float32), descriptors=rng.uniform(0, 255, (len(xyz), 128)).astype(np.float32))
            aliases = [dict(source_id=f'clip{i//2}', frame=i, list_memberships=['normal', 'shared'])]
            records.append(dict(content_key=key, path=str(png), native_wh=[320, 240],
                png_sha256=sfm.sha(png), rgb_sha256=sfm.hashlib.sha256(rgb.tobytes()).hexdigest(),
                feature_path=str(feature), feature_sha256=sfm.sha(feature), aliases=aliases, scope_aliases=aliases))
        matches = np.c_[np.arange(len(xyz)), np.arange(len(xyz))].tolist()
        job = dict(id='normal', list_id='normal', version_label='NAVLIST:normal@test',
            state='snapshot_scoped_state_unresolved', modules=['module2600'], source_ids=['clip0', 'clip1'],
            images=records, edges=[dict(a=a['content_key'], b=b['content_key'], matches=matches)
                                   for a, b in itertools.combinations(records, 2)],
            cap_deferred=[], feature_missing=[])
        calibration = dict(cameras={'320x240': dict(native_wh=[320, 240], K=K.tolist(), distinct_source_images=4)}, proof=[])
        return job, calibration, K

    def test_half_pixel_inverse_and_invalid_transform(self):
        K = np.array([[250., 0, 160], [0, 260, 120], [0, 0, 1]])
        A = np.array([[1.05, 0, .025], [0, 1.05, .025], [0, 0, 1]])
        np.testing.assert_allclose(sfm.native_K(A@K, [320, 240], [336, 252], A), K)
        with self.assertRaises(ValueError):
            sfm.native_K(K, [320, 240], [336, 252], np.eye(3))

    def test_minimum_distinct_images_and_robust_prior(self):
        job, _, K = self.fixture()
        observation = dict(K=K.tolist(), native_wh=[320, 240])
        observations = {'image0': [observation]*20}
        self.assertIsNone(sfm.calibration_for(job, observations))
        observations['image1'] = [observation]
        calibration = sfm.calibration_for(job, observations)
        self.assertEqual(calibration['cameras']['320x240']['distinct_source_images'], 2)
        np.testing.assert_allclose(calibration['cameras']['320x240']['K'], K)

    def test_import_mapping_full_track_reprojection_and_resume(self):
        job, calibration, K = self.fixture()
        plan = dict(inputs={}, dependencies={str(Path(sfm.__file__)): sfm.sha(sfm.__file__)}, versions={'colmap': pycolmap.__version__})
        output = self.root/'output'
        output.mkdir()
        (output/'jobs').mkdir()
        result = sfm.run_job(job, calibration, output, plan, seconds=20)
        self.assertEqual(result['status'], 'camera_foundation')
        self.assertEqual(result['registered_unique'], 4)
        component = sfm.load_component(result['components'][0]['path'])
        self.assertGreaterEqual(component['metrics']['points'], 150)
        self.assertEqual(component['metrics']['cheirality_positive_fraction'], 1.)
        self.assertLess(component['metrics']['reprojection_px']['max'], .001)
        self.assertGreater(component['metrics']['tracks_cross_clip'], 100)
        self.assertEqual(component['cameras'][0]['provenance']['aliases'][0]['list_memberships'], ['normal', 'shared'])
        for camera in component['cameras']:
            np.testing.assert_allclose(camera['K'], K)
            np.testing.assert_allclose(np.asarray(camera['camera_to_world'])@camera['world_to_camera'], np.eye(4), atol=1e-12)
        dbpath = next((output/'normal').glob('*/features.db'))
        with patch.object(pycolmap, 'incremental_mapping', side_effect=AssertionError('must not rerun')):
            again = sfm.run_job(job, None, output, plan, seconds=20, resume=True)
        self.assertTrue(again['resumed'])
        with pycolmap.Database.open(dbpath) as db:
            self.assertEqual(len(db.read_all_images()), 4)
            self.assertEqual(len(db.read_keypoints(1)), 160)
            self.assertEqual(len(db.read_matches(1, 2)), 160)
            self.assertEqual(db.read_descriptors(1).type, pycolmap.FeatureExtractorType.SIFT)
        # Source and output tampering must both invalidate proofs.
        signature = result['signature']
        source = Path(job['images'][0]['path'])
        old = source.read_bytes()
        source.write_bytes(old+b'drift')
        self.assertFalse(sfm.proof_valid(output/'jobs/normal.json', signature))
        source.write_bytes(old)
        component_path = Path(result['components'][0]['path'])
        component_path.write_text('{}')
        self.assertFalse(sfm.proof_valid(output/'jobs/normal.json', signature))

    def test_list_state_isolation_multiple_membership_and_non_navigation(self):
        frames, overlap = self.root/'frames', self.root/'overlap'
        frames.mkdir()
        overlap.mkdir()
        job, _, _ = self.fixture()
        records = job['images'][:3]
        for i, row in enumerate(records):
            row['aliases'] = [dict(source_id=['shared', 'normal', 'angry'][i], frame=0)]
        def jsonl(path, values):
            path.write_text(''.join(json.dumps(v)+'\n' for v in values))
        groups = {'normal': ['shared', 'normal'], 'angry': ['shared', 'angry']}
        sfm.dump(frames/'navigation-candidate-groups.json', {'groups': groups})
        sfm.dump(frames/'input-snapshot.json', {'snapshot': 1})
        jsonl(frames/'image-cache.jsonl', records)
        jsonl(overlap/'images.jsonl', records)
        jsonl(overlap/'pair-results.jsonl', [dict(a='image0', b='image1', status='accepted_geometric_2d', matches=[[0, 0]])])
        catalog = self.root/'catalog.json'
        sfm.dump(catalog, {'videos': [dict(id=s, role='navigation_motion', navigationReferences=[])
                                     for s in ['shared', 'normal', 'angry', 'cinematic']]})
        plan = sfm.build_plan(frames, overlap, catalog)
        byid = {j['id']: j for j in plan['jobs']}
        self.assertEqual({r['content_key'] for r in byid['normal']['images']}, {'image0', 'image1'})
        self.assertEqual({r['content_key'] for r in byid['angry']['images']}, {'image0', 'image2'})
        shared = next(r for r in byid['normal']['images'] if r['content_key'] == 'image0')
        self.assertEqual(shared['aliases'][0]['list_memberships'], ['angry', 'normal'])
        self.assertEqual(len(byid['angry']['edges']), 0)
        self.assertNotEqual(byid['normal']['version_label'], byid['angry']['version_label'])
        self.assertEqual(plan['navigation_sources'], 3)
        self.assertEqual(plan['non_navigation'][0]['source_id'], 'cinematic')

    def test_empty_gpu_and_no_gpu_imports_or_subprocess_calls(self):
        (self.root/'windows').mkdir()
        self.assertEqual(dict(sfm.collect_calibrations(self.root)), {})
        tree = ast.parse(Path(sfm.__file__).read_text())
        imports = [n.name for node in ast.walk(tree) if isinstance(node, (ast.Import, ast.ImportFrom)) for n in node.names]
        self.assertFalse(set(imports) & {'torch', 'world_gpu', 'world_allgame', 'world_mapanything', 'subprocess'})
        self.assertFalse(sfm.mapping_options().ba_use_gpu)
        self.assertFalse(sfm.mapping_options().ba_refine_focal_length)
        self.assertFalse(sfm.mapping_options().structure_less_registration_fallback)

    def test_missing_calibration_is_waiting_not_fabricated(self):
        job, _, _ = self.fixture()
        (self.root/'jobs').mkdir()
        plan = dict(inputs={}, dependencies={}, versions={})
        result = sfm.run_job(job, None, self.root, plan)
        self.assertEqual(result['status'], 'waiting_calibration')
        self.assertEqual(result['components'], [])
        self.assertFalse((self.root/'normal').exists())

    def test_completed_compact_npz_calibration_mapping(self):
        job, _, K = self.fixture()
        (self.root/'windows').mkdir()
        samples = job['images'][:2]
        A = np.array([[1.05, 0, .025], [0, 1.05, .025], [0, 0, 1]])
        rgb = []
        for row in samples:
            with Image.open(row['path']) as im:
                rgb.append(np.asarray(im.resize((336, 252), Image.Resampling.BICUBIC)))
        artifact = self.root/'predictions.npz'
        np.savez(artifact, intrinsics=np.array([A@K]*2), rgb=np.array(rgb), source_frames=np.array([0, 1]), image_ids=np.array(['image0', 'image1']))
        sfm.dump(self.root/'windows/completed.json', dict(status='completed', window={'samples': samples},
            artifact={'path': str(artifact), 'sha256': sfm.sha(artifact)},
            metrics={'resolution': dict(native_wh=[320, 240], processed_wh=[336, 252], crop=None, pixel_center_matrix=A.tolist())}))
        observations = sfm.collect_calibrations(self.root)
        calibration = sfm.calibration_for(job, observations)
        np.testing.assert_allclose(calibration['cameras']['320x240']['K'], K)
        self.assertEqual(set(observations), {'image0', 'image1'})

    def test_untriangulated_result_has_no_fabricated_camera(self):
        job, calibration, _ = self.fixture()
        output = self.root/'rotation'
        output.mkdir()
        (output/'jobs').mkdir()
        with patch.object(pycolmap, 'incremental_mapping', return_value={}):
            result = sfm.run_job(job, calibration, output, dict(inputs={}, dependencies={}, versions={}), seconds=2)
        self.assertEqual(result['status'], 'fallback_needed')
        self.assertEqual(result['components'], [])
        self.assertEqual(result['registered_unique'], 0)


if __name__ == '__main__':
    unittest.main()

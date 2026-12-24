import json
import os
from pathlib import Path
import tempfile
import types
import unittest
from unittest import mock

import numpy as np
import world_selected_auto as auto


class SelectedAutoTests(unittest.TestCase):
    @unittest.skipUnless(os.environ.get('SELECTED_AUTO_ARTIFACT'), 'opt-in actual artifact audit')
    def test_actual_artifact(self):
        from PIL import Image
        output = Path(os.environ['SELECTED_AUTO_ARTIFACT'])
        manifest = json.loads((output / 'manifest.json').read_text())
        run = json.loads((output / 'run.json').read_text())
        self.assertEqual(run['status'], 'completed')
        self.assertEqual(manifest['scopeFingerprint'], auto.FINGERPRINT)
        self.assertEqual(len(manifest['selectedVideos']), 34)
        self.assertEqual(len(manifest['observations']), 102)
        self.assertEqual(sum(len(s['aliases']) for s in manifest['inputs']), 102)
        self.assertEqual(auto.sha(auto.PROJECT), manifest['projectSHA256'])
        graph = json.loads(auto.GRAPH.read_text())
        sources = {v['id']: v for v in graph['videos']}
        for video in manifest['selectedVideos']:
            self.assertEqual(auto.sha(sources[video]['sourcePath']), sources[video]['sourceSHA256'])
            self.assertEqual(manifest['coverage']['perVideo'][video], auto.frames_for(sources[video]['frameCount']))
        for sample in manifest['inputs']:
            path = output / sample['file']
            with Image.open(path) as im:
                digest = auto.hashlib.sha256(np.asarray(im.convert('RGB')).tobytes()).hexdigest()
            for alias in sample['aliases']:
                self.assertEqual(digest, alias['rgbSHA256'])
        with np.load(output / 'predictions.npz') as raw, np.load(output / 'cloud.npz') as cloud:
            pts, rgb = raw['pts3d'], raw['rgb']
            valid = np.isfinite(pts).all(-1) & np.any(rgb != 0, axis=-1)
            np.testing.assert_array_equal(cloud['vertices'], pts[valid])
            np.testing.assert_array_equal(cloud['colors'], rgb[valid])
            np.testing.assert_array_equal(cloud['input_indices'], np.broadcast_to(
                np.arange(len(pts), dtype=np.uint32)[:, None, None], valid.shape)[valid])
            poses, K = raw['camera_poses'], raw['intrinsics']
            self.assertTrue(np.isfinite(poses).all() and np.isfinite(K).all())
            self.assertTrue((K[:, 0, 0] > 0).all() and (K[:, 1, 1] > 0).all())
            self.assertTrue((raw['depth_z'] > 0).all())
            np.testing.assert_allclose(np.linalg.det(poses[:, :3, :3]), 1, atol=1e-4)
            cameras = json.loads((output / 'cameras.json').read_text())['cameras']
            self.assertEqual(len(cameras), len(manifest['inputs']))
            self.assertEqual(len({c['sample']['sourceFrame'] for c in cameras}), len(cameras))
            for i, camera in enumerate(cameras):
                np.testing.assert_array_equal(camera['cam2world'], poses[i])
                np.testing.assert_array_equal(camera['intrinsics'], K[i])
                self.assertEqual(camera['sample']['aliases'], manifest['inputs'][i]['aliases'])

    def test_native_pixel_centres_bilinear(self):
        field = np.stack(np.meshgrid(np.arange(168), np.arange(126)), axis=-1).astype(float)
        xy = np.array([[10., 20.], [100., 120.]])
        actual, valid = auto.bilinear_native(field, xy, [320, 240])
        np.testing.assert_allclose(actual, (xy+.5)*.525-.5)
        self.assertTrue(valid.all())
        with self.assertRaises(ValueError):
            auto.bilinear_native(field, xy, [320, 200])

    def test_endpoint_sampling(self):
        self.assertEqual(auto.frames_for(40), [0, 19, 39])
        self.assertEqual(auto.frames_for(25), [0, 12, 24])
        with self.assertRaises(ValueError):
            auto.frames_for(2)

    def test_geometry_verdict_rejects_bad_pairs_despite_good_pooled_median(self):
        result = dict(thresholds=dict(median_relative_world_distance=.03,
                                     p90_relative_world_distance=.10),
                      pairs=[dict(inputs=[0, 1], spatiallySupported=True, median=.01, p90=.02),
                             dict(inputs=[1, 2], spatiallySupported=True, median=.22, p90=.30,
                                  sameCaptureEvidence=dict(verified=True))])
        verdict = auto.consistency_verdict(result, 3)
        self.assertEqual(verdict['status'], 'requires_pose_refinement')
        self.assertEqual(verdict['inconsistent_same_capture_pairs'], [[1, 2]])
        self.assertFalse(verdict['accepted_as_world'])
        result['pairs'] = result['pairs'][:1]
        self.assertEqual(auto.consistency_verdict(result, 3)['status'], 'insufficient_evidence')
        result['pairs'].append(dict(inputs=[2, 3], spatiallySupported=True, median=.01, p90=.02))
        self.assertEqual(auto.consistency_verdict(result, 4)['supported_component_sizes'], [2, 2])
        self.assertEqual(auto.consistency_verdict(result, 4)['status'], 'insufficient_evidence')

    def test_worker_runs_geometry_validation_before_cloud_export(self):
        arrays = dict(pts3d=np.ones((1, 2, 2, 3), np.float32),
                      rgb=np.full((1, 2, 2, 3), 123, np.uint8), depth_z=np.ones((1, 2, 2, 1)),
                      camera_poses=np.eye(4)[None], intrinsics=np.eye(3)[None])
        verdict = dict(status='requires_pose_refinement', accepted_as_world=False)
        order = []
        def audit(output):
            self.assertTrue((output/'predictions.npz').exists())
            self.assertFalse((output/'cloud.npz').exists())
            order.append('audit')
            return dict(geometry_verdict=verdict)
        with tempfile.TemporaryDirectory() as tmp:
            output = Path(tmp)
            (output/'manifest.json').write_text(json.dumps(dict(inputs=[dict(sourceFrame=1000, file='unused.png')],
                                                               projectSHA256='unchanged')))
            gpu = types.SimpleNamespace(load_gpu_model=lambda: (None, {}))
            with mock.patch.dict('sys.modules', world_gpu=gpu), mock.patch.object(auto, 'joint_infer', return_value=(arrays, {})), \
                    mock.patch.object(auto, 'audit', side_effect=audit), mock.patch.object(auto, 'sha', return_value='unchanged'):
                self.assertEqual(auto.worker(output, 168), 0)
            self.assertEqual(order, ['audit'])
            self.assertEqual(json.loads((output/'run.json').read_text())['geometry'], verdict)

    def test_camera_metadata_exposes_nonpinhole_rays_without_changing_points(self):
        yy, xx = np.indices((3, 4))
        points = np.stack((xx+.25, yy, np.ones_like(xx)), -1)[None].astype(np.float32)
        arrays = dict(pts3d=points, rgb=np.full(points.shape, 123, np.uint8),
                      camera_poses=np.eye(4)[None], intrinsics=np.eye(3)[None])
        with tempfile.TemporaryDirectory() as tmp:
            output = Path(tmp)
            auto.export(output, arrays, dict(inputs=[dict(sourceFrame=1000)]))
            camera = json.loads((output/'cameras.json').read_text())['cameras'][0]
            self.assertAlmostEqual(camera['pinholeFit']['median_px'], .25)
            self.assertIn('approximation', camera['projectionModel'])
            with np.load(output/'cloud.npz') as cloud:
                np.testing.assert_array_equal(cloud['vertices'], points.reshape(-1, 3))

    def test_exact_selection_validation(self):
        ids = [f'{i:08x}' for i in range(34)]
        project = dict(revision=1, scopeFingerprint=auto.FINGERPRINT, selectedVideos=ids, anchors=[])
        workspace = types.SimpleNamespace(scope_fingerprint=auto.FINGERPRINT,
            graph={'scope': {'module': 2300, 'state': {'V_WALL_BROKEN': 0, 'isDemo': False}}},
            videos={i: {'kind': 'motion'} for i in ids})
        self.assertEqual(auto.validate(project, workspace), ids)
        for patch in ({'revision': 2}, {'selectedVideos': ids[:24]}, {'anchors': [{}]},
                      {'scopeFingerprint': 'wrong'}, {'selectedVideos': ids[:-1]+[ids[0]]}):
            with self.assertRaises(ValueError):
                auto.validate({**project, **patch}, workspace)

    def test_export_raw_world_points_and_aliases(self):
        points = np.arange(24, dtype=np.float32).reshape(2, 2, 2, 3)
        points[1, 1, 1] = np.nan
        rgb = np.full((2, 2, 2, 3), 123, dtype=np.uint8)
        rgb[0, 0, 0] = 0
        arrays = dict(pts3d=points, rgb=rgb,
                      camera_poses=np.tile(np.eye(4), (2, 1, 1)), intrinsics=np.tile(np.eye(3), (2, 1, 1)))
        samples = [dict(sourceFrame=1000+i, sourceClipHash=str(i), sourceVideoFrame=0,
                        aliases=[{'videoId': str(i)}, {'videoId': 'shared'}]) for i in range(2)]
        with tempfile.TemporaryDirectory() as tmp:
            output = Path(tmp)
            result = auto.export(output, arrays, {'inputs': samples})
            self.assertEqual(result['points'], 6)
            with np.load(output / 'cloud.npz') as cloud:
                np.testing.assert_array_equal(cloud['vertices'], points.reshape(-1, 3)[1:7])
                np.testing.assert_array_equal(cloud['input_indices'], [0, 0, 0, 1, 1, 1])
                self.assertEqual(cloud['colors'].dtype, np.uint8)
            cameras = json.loads((output / 'cameras.json').read_text())
            self.assertEqual(cameras['cameras'][0]['sample']['aliases'], samples[0]['aliases'])
            self.assertTrue((output / 'pointcloud.ply').read_bytes().startswith(b'ply\nformat binary_little_endian'))


if __name__ == '__main__':
    unittest.main()

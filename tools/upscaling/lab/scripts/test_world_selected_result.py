import json
import hashlib
from pathlib import Path
import tempfile
import unittest
from unittest import mock

import numpy as np

from world_selected_result import acceptance, publish


class FinalResultTests(unittest.TestCase):
    def fixture(self, root):
        dense = root/'dense'
        dense.mkdir()
        videos = [f'v{i:02}' for i in range(34)]
        cameras, inputs = [], []
        for i, video in enumerate(videos):
            cameras.append(dict(sample=dict(sourceFrame=1000+i, sourceClipHash=video, sourceVideoFrame=0),
                                cam2world=np.eye(4).tolist(), intrinsics=[[190, 0, 160], [0, 190, 120], [0, 0, 1]], image_wh=[320, 240]))
            inputs.append(dict(videoIds=[video], path=str(root/f'{video}.png'),
                               sourcealiases=[dict(videoId=video, frame=0)]))
        model = str(root/'model')
        (dense/'manifest.json').write_text(json.dumps(dict(selectedVideos=videos, inputs=inputs, source=model)))
        (dense/'cameras.json').write_text(json.dumps(dict(cameras=cameras)))
        (dense/'report.json').write_text(json.dumps(dict(views=[dict(index=i, supported_pixels=i) for i in range(34)])))
        np.savez_compressed(dense/'cloud.npz', vertices=np.column_stack((np.arange(34), np.zeros(34), np.ones(34))),
                            colors=np.full((34, 3), 123, np.uint8), point_inputs=np.arange(34, dtype=np.int32))
        check = root/'evaluation.json'
        (check).write_text(json.dumps(dict(model=model, rows=[
            dict(videoId=videos[0], frame=1, accepted=True, status='localized', testNativePx=dict(median=.5, p90=1.5)),
            dict(videoId=videos[1], frame=1, accepted=False, status='localized', testNativePx=dict(median=8, p90=20)),
            dict(videoId=videos[2], frame=1, accepted=False, status='insufficient_correspondences')])) )
        return dense, check

    def test_page_preserves_failures_and_same_cloud_geometry(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            dense, check = self.fixture(root)
            original = (dense/'cloud.npz').read_bytes()
            with mock.patch('world_selected_result.local_url', side_effect=lambda p: '/'+Path(p).name):
                page = publish(dense, check, root/'result')
            data = json.loads((page.parent/'result.json').read_text())
            self.assertEqual((data['passed'], data['failed'], data['unscorable']), (1, 1, 1))
            self.assertFalse(data['acceptance']['passed'])
            self.assertEqual(data['initial'], 33)
            self.assertEqual(len(data['videos']), 34)
            self.assertEqual((dense/'cloud.npz').read_bytes(), original)
            self.assertNotIn('comparison.png', (page.parent/'viewer.html').read_text())
            self.assertIn('Показать всю локацию', page.read_text())

    def test_validation_from_another_model_cannot_be_attached(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            dense, check = self.fixture(root)
            doc = json.loads(check.read_text())
            doc['model'] = str(root/'different-model')
            check.write_text(json.dumps(doc))
            with self.assertRaisesRegex(ValueError, 'same frozen source model'):
                publish(dense, check, root/'result')

    def test_numerical_pass_alone_never_releases_scene(self):
        check = dict(rows=[dict(videoId='video', accepted=True)])
        result = acceptance(Path('/unused'), check, ['video'])
        self.assertFalse(result['passed'])
        self.assertIn('визуальной', ' '.join(result['reasons']))

    def test_visual_review_must_belong_to_exact_geometry(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root/'cloud.npz').write_bytes(b'geometry')
            with self.assertRaisesRegex(ValueError, 'different geometry'):
                acceptance(root, dict(rows=[dict(videoId='video', accepted=True)]), ['video'],
                           dict(denseSHA256='incorrect', verdict='passed', views=list(range(8))))

    def test_stale_dense_validation_cannot_be_attached(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            dense, check = self.fixture(root)
            doc = json.loads(check.read_text())
            doc['denseSHA256'] = 'different-cloud'
            check.write_text(json.dumps(doc))
            with self.assertRaisesRegex(ValueError, 'different dense geometry'):
                publish(dense, check, root/'result')

    def test_inferred_cloud_uses_reference_cameras_without_measured_claims(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            dense, check = self.fixture(root)
            manifest = json.loads((dense/'manifest.json').read_text())
            manifest.update(producer='mapanything-camera-conditioned', geometry_world_frame='source_camera_world')
            for i, item in enumerate(manifest['inputs']):
                item['image'] = f'{i}.png'
            (dense/'manifest.json').write_text(json.dumps(manifest))
            doc = json.loads(check.read_text())
            doc['denseSHA256'] = hashlib.sha256((dense/'cloud.npz').read_bytes()).hexdigest()
            check.write_text(json.dumps(doc))
            cameras = json.loads((dense/'cameras.json').read_text())['cameras']
            refs = [dict(item, image=f'{i}.png') for i, item in enumerate(manifest['inputs'])]
            with mock.patch('world_selected_result.reference_views', return_value=(cameras, refs)), mock.patch('world_selected_result.local_url', side_effect=lambda p: '/'+Path(p).name):
                page = publish(dense, check, root/'result')
            data = json.loads((page.parent/'result.json').read_text())
            self.assertTrue(data['inferredGeometry'])
            self.assertFalse(data['acceptance']['passed'])
            self.assertEqual(data['modelInputImages'], 34)
            self.assertTrue((page.parent/'reference-cameras.json').exists())
            self.assertIn('Не измеренная поверхность', (page.parent/'viewer.html').read_text())


if __name__ == '__main__':
    unittest.main()

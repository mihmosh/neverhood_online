import json
from pathlib import Path
import tempfile
import unittest
from unittest import mock

import numpy as np

from world_selected_pose_compare import build


class PoseComparisonTests(unittest.TestCase):
    def test_before_after_changes_only_pose_not_local_shape_or_point_count(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source, correction = root/'source', root/'correction'
            source.mkdir()
            correction.mkdir()
            local = np.array([[[[0., 0., 2.], [.2, 0, 2.]],
                               [[0., .2, 2.], [.2, .2, 2.]]]]*2, np.float32)
            rgb = np.full(local.shape, 123, np.uint8)
            np.savez_compressed(source/'predictions.npz', pts3d_cam=local, rgb=rgb,
                                intrinsics=np.tile(np.eye(3), (2, 1, 1)), depth_z=local[..., 2:])
            inputs = [dict(file=f'{i}.png', sourceClipHash=f'video{i}', sourceFrame=1000+i,
                           sourceVideoFrame=0, aliases=[dict(videoId=f'video{i}', frame=0)]) for i in range(2)]
            (source/'manifest.json').write_text(json.dumps(dict(inputs=inputs,
                observations=[dict(inputIndex=i) for i in range(2)], selectedVideos=['video0', 'video1'])))
            before = np.tile(np.eye(4), (2, 1, 1))
            before[1, 0, 3] = 3
            after = np.tile(np.eye(4), (2, 1, 1))
            (correction/'poses.json').write_text(json.dumps(dict(before=before.tolist(), after=after.tolist())))
            (correction/'report.json').write_text(json.dumps(dict(source=str(source),
                examples=[dict(inputs=[0, 1], before=dict(median=.5), after=dict(median=.01))],
                components=[dict(path='component-000', originalInputs=[0, 1], views=2, points=8)])))
            with mock.patch('world_selected_pose_compare.export_cloud'):
                index = build(correction)
            self.assertIn('pair-comparisons/pair-000-001/before/viewer.html', index.read_text())
            pair = correction/'pair-comparisons/pair-000-001'
            for phase in ('before', 'after'):
                with np.load(pair/phase/'predictions.npz') as data:
                    np.testing.assert_array_equal(data['pts3d_cam'], local)
                    np.testing.assert_array_equal(data['rgb'], rgb)
                    if phase == 'after':
                        np.testing.assert_array_equal(data['pts3d'], local)
                with np.load(pair/phase/'cloud.npz') as data:
                    self.assertEqual(len(data['vertices']), 8)
            self.assertFalse((source/'cloud.npz').exists())


if __name__ == '__main__':
    unittest.main()

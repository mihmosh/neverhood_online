import json
from pathlib import Path
import tempfile
import unittest
from unittest import mock

import numpy as np

from world_selected_sfm_viewer import load_component, native_state, publish


class SparseViewerTests(unittest.TestCase):
    def fixture(self, folder):
        cameras = [dict(image=f'v{i}.png', aliases=[dict(videoId=f'v{i}', frame=0)],
                        R=[[1, 0, 0], [0, 1, 0], [0, 0, 1]], t=[-i, 0, 0],
                        K=[[100, 0, 160], [0, 100, 120], [0, 0, 1]]) for i in range(2)]
        points = [dict(id=1, xyz=[0, 0, 5], rgb=[100, 120, 130], observations=[
            dict(image='v0.png', xy=[160, 120]), dict(image='v1.png', xy=[140, 120])])]
        (folder/'points.json').write_text(json.dumps(points))
        (folder/'cameras.json').write_text(json.dumps(dict(cameras=cameras)))
        return cameras, points

    def test_actual_native_coverage_all34_and272_frames(self):
        state = native_state()
        self.assertEqual(len(state['selectedVideos']), 34)
        self.assertEqual(state['observations'], 272)
        self.assertTrue(all(len(frames) == 8 for frames in state['sources'].values()))
        self.assertTrue(state['overlaps'])
        self.assertFalse(state['components'])

    def test_camera_and_native_point_observations_recomputed(self):
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            self.fixture(folder)
            with mock.patch('world_selected_sfm_viewer.url', return_value='/points.ply'):
                component = load_component(folder, {'v0', 'v1'})
            self.assertEqual(component['cameras'][1]['center'], [1., 0., 0.])
            self.assertEqual(component['cameras'][1]['observations'][0]['error'], 0.)
            self.assertEqual(component['cameras'][1]['observations'][0]['projected'], [140., 120.])

    def test_bad_reprojection_and_conflicting_track_not_published(self):
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            _, points = self.fixture(folder)
            points[0]['observations'][0]['xy'][0] += 4
            (folder/'points.json').write_text(json.dumps(points))
            with self.assertRaisesRegex(ValueError, 'reprojection'):
                load_component(folder, {'v0', 'v1'})
            _, points = self.fixture(folder)
            points[0]['observations'].append(points[0]['observations'][0])
            (folder/'points.json').write_text(json.dumps(points))
            with self.assertRaisesRegex(ValueError, 'one observation'):
                load_component(folder, {'v0', 'v1'})

    def test_publisher_keeps_independent_components_separate(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            output, live = root/'output', root/'live'
            output.mkdir()
            (output/'report.json').write_text(json.dumps(dict(components=[dict(path=f'component-{i}') for i in range(2)])))
            for name in ('component-0', 'component-1'):
                folder = output/name
                folder.mkdir()
                self.fixture(folder)
            state = dict(selectedVideos=['v0', 'v1'], components=[], version=1,
                         sources={v: [dict(frame=0)] for v in ('v0', 'v1')})
            with mock.patch('world_selected_sfm_viewer.native_state', return_value=state), \
                    mock.patch('world_selected_sfm_viewer.url', return_value='/artifact'):
                page = publish(output, live)
            result = json.loads((live/'state.json').read_text())
            self.assertEqual(len(result['components']), 2)
            self.assertEqual(result['components'][0]['vertices'], [[0., 0., 5.]])
            self.assertIn('Каркас 3D', page.read_text())
            body = (live/'component-0.ply').read_bytes().split(b'end_header\n', 1)[1]
            dtype = [('x', '<f4'), ('y', '<f4'), ('z', '<f4'), ('red', 'u1'), ('green', 'u1'), ('blue', 'u1')]
            rows = np.frombuffer(body, dtype=dtype)
            self.assertEqual(len(rows), 1)
            self.assertEqual(tuple(rows[0]), (0., 0., 5., 100, 120, 130))

    def test_rotation_only_and_reflected_camera_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            cameras, points = self.fixture(folder)
            cameras[1]['t'] = [0, 0, 0]
            points[0]['observations'][1]['xy'] = [160, 120]
            (folder/'cameras.json').write_text(json.dumps(dict(cameras=cameras)))
            (folder/'points.json').write_text(json.dumps(points))
            with self.assertRaisesRegex(ValueError, 'parallax'):
                load_component(folder, {'v0', 'v1'})
            cameras, _ = self.fixture(folder)
            cameras[0]['R'][0][0] = -1
            (folder/'cameras.json').write_text(json.dumps(dict(cameras=cameras)))
            with self.assertRaisesRegex(ValueError, 'camera geometry'):
                load_component(folder, {'v0', 'v1'})

    def test_unshared_calibration_and_out_of_scope_alias_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            cameras, points = self.fixture(folder)
            cameras[1]['K'][0][0] = cameras[1]['K'][1][1] = 110
            points[0]['observations'][1]['xy'] = [138, 120]
            (folder/'cameras.json').write_text(json.dumps(dict(cameras=cameras)))
            (folder/'points.json').write_text(json.dumps(points))
            with self.assertRaisesRegex(ValueError, 'shared physical camera'):
                load_component(folder, {'v0', 'v1'})
            cameras, _ = self.fixture(folder)
            cameras[1]['aliases'][0]['videoId'] = 'outside-selected-zone'
            (folder/'cameras.json').write_text(json.dumps(dict(cameras=cameras)))
            with self.assertRaisesRegex(ValueError, 'in-scope'):
                load_component(folder, {'v0', 'v1'})


if __name__ == '__main__':
    unittest.main()

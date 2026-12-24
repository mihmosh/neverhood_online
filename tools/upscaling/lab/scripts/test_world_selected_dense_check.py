import unittest

import numpy as np

from world_selected_dense_check import project, source_consensus, visible_index


class LiteralDenseChecks(unittest.TestCase):
    def setUp(self):
        self.K = [[100., 0, 160], [0, 100., 120], [0, 0, 1]]
        self.cameras = {name: dict(K=self.K, R=np.eye(3).tolist(), t=[-i, 0., 0.])
                        for i, name in enumerate(('left', 'right'))}
        self.vertices = np.array([[0., 0., 4.], [0., 0., 8.], [1., .5, 4.]])

    def test_native_zbuffer_does_not_attach_hidden_back_layer(self):
        index = visible_index(self.vertices, self.cameras['left'])
        self.assertIn(0, index['ids'])
        self.assertNotIn(1, index['ids'])
        uv, z = project(self.vertices, self.cameras['left'])
        np.testing.assert_allclose(uv[0], [160., 120.])
        self.assertEqual(z[1], 8.)

    def test_actual_vertex_requires_two_independent_source_captures(self):
        indices = {name: visible_index(self.vertices, camera) for name, camera in self.cameras.items()}
        measurements = [dict(image='left', nativeXY=[160., 120.]), dict(image='right', nativeXY=[135., 120.])]
        before = self.vertices.copy()
        result = source_consensus(self.vertices, measurements, self.cameras, indices, {'left': 1, 'right': 2})
        self.assertEqual(result['point'], 0)
        self.assertEqual(result['supportingCaptureGroups'], ['1', '2'])
        self.assertIsNone(source_consensus(self.vertices, measurements, self.cameras, indices, {'left': 1, 'right': 1}))
        np.testing.assert_array_equal(self.vertices, before)

    def test_wrong_native_correspondence_cannot_create_or_move_geometry(self):
        indices = {name: visible_index(self.vertices, camera) for name, camera in self.cameras.items()}
        measurements = [dict(image='left', nativeXY=[160., 120.]), dict(image='right', nativeXY=[100., 120.])]
        self.assertIsNone(source_consensus(self.vertices, measurements, self.cameras, indices, {}))


if __name__ == '__main__':
    unittest.main()

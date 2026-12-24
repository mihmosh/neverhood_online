import unittest

import numpy as np

from world_selected_scale_audit import scale_cuts, scale_witness, support_graph


class ScaleObservabilityTests(unittest.TestCase):
    def fixture(self):
        cameras = [dict(image=str(i), center=[i*.1, 0, 0], R=np.eye(3).tolist(),
                        K=[[190, 0, 160], [0, 190, 120], [0, 0, 1]]) for i in range(5)]
        points = [dict(id=i, xyz=[i*.05, .2, 4.],
                       observations=[dict(image=str(c)) for c in ([0, 1, 2] if i < 30 else [0, 3, 4])]) for i in range(60)]
        return points, cameras

    def test_one_connected_graph_can_have_unmeasured_relative_scales(self):
        points, cameras = self.fixture()
        cuts, components = scale_cuts(support_graph(points, cameras))
        self.assertEqual(len(components), 1)
        self.assertTrue(cuts)
        self.assertEqual(cuts[0]['anchor'], ['c', '0'])
        proof = scale_witness(points, cameras, cuts[0], scale=2.)
        self.assertLess(proof['maxNativeProjectionChange'], 1e-10)
        self.assertGreater(proof['maxCameraDisplacement'], .05)

    def test_second_independent_shared_camera_removes_this_exact_scale_gauge(self):
        points, cameras = self.fixture()
        for point in points[30:]:
            point['observations'].append(dict(image='1'))
        cuts, _ = scale_cuts(support_graph(points, cameras))
        self.assertFalse(cuts)


if __name__ == '__main__':
    unittest.main()

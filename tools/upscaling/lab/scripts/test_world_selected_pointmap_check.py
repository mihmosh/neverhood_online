import contextlib
import io
import json
from pathlib import Path
import tempfile
import unittest

import numpy as np

from world_selected_pointmap_check import audit


class SelectedPointmapChecks(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.manifest = {'inputs': [
            {'sfm_image': 'left.png', 'aliases': [
                {'videoId': 'left-alias', 'frame': 7}]},
            {'sfm_image': 'right.png', 'aliases': [
                {'videoId': 'right-alias', 'frame': 8}]},
        ]}
        y, x = np.indices((24, 32), dtype=float)
        surface = np.stack((x, y, np.full_like(x, 10.)), axis=-1)
        self.world = np.stack((surface, surface))
        self.depth = np.full((2, 24, 32), 10.)
        # Fractional processed pixels exercise bilinear pixel-centre mapping.
        self.xy = np.array([(x, y) for y in (24., 84., 144., 204.)
                            for x in (24., 104., 184., 264.)])
        self.points = [
            {'id': i, 'observations': [
                {'image': image, 'xy': xy.tolist()}
                for image in ('left.png', 'right.png')]}
            for i, xy in enumerate(self.xy)
        ]

    def run_audit(self):
        arrays = self.root / 'arrays.npz'
        manifest = self.root / 'manifest.json'
        points = self.root / 'points.json'
        output = self.root / 'report.json'
        np.savez(arrays, pts3d=self.world, depth_z=self.depth)
        manifest.write_text(json.dumps(self.manifest))
        points.write_text(json.dumps(self.points))
        with contextlib.redirect_stdout(io.StringIO()):
            result = audit(arrays, manifest, points, output)
        self.assertEqual(json.loads(output.read_text()), result)
        return result

    def assert_rejected(self, result):
        self.assertEqual(result['supportedPairs'], 0)
        self.assertEqual(result['pairs'], [])
        for name in ('relativeDepth', 'relativeOverlapExtent'):
            self.assertEqual(result[name], {
                'count': 0, 'median': None, 'p90': None,
                'max': None, 'rmse': None})

    def test_identical_corresponding_geometry_has_zero_error(self):
        result = self.run_audit()
        self.assertEqual(result['supportedPairs'], 1)
        self.assertEqual(result['sourcePointObservations'], 16)
        pair = result['pairs'][0]
        self.assertEqual(pair['inputs'], [0, 1])
        self.assertEqual(pair['matches'], 16)
        self.assertEqual(pair['landmarkIDs'], list(range(16)))
        np.testing.assert_allclose(pair['bboxFractions'], [.5625, .5625])
        expected = np.column_stack(((self.xy + .5) / 10 - .5,
                                    np.full(16, 10.)))
        for name in ('worldXYZ_A', 'worldXYZ_B'):
            np.testing.assert_allclose(pair[name], expected)
        for record in (result, pair):
            for name in ('relativeDepth', 'relativeOverlapExtent'):
                self.assertEqual(record[name], {
                    'count': 16, 'median': 0., 'p90': 0.,
                    'max': 0., 'rmse': 0.})

    def test_separated_geometry_has_positive_normalized_error(self):
        self.world[1] += [3., 4., 0.]
        # Exercise the supported singleton-channel depth layout as well.
        self.depth = self.depth[..., None]
        result = self.run_audit()
        self.assertEqual(result['supportedPairs'], 1)
        pair = result['pairs'][0]
        a = np.asarray(pair['worldXYZ_A'])
        b = np.asarray(pair['worldXYZ_B'])
        np.testing.assert_allclose(b - a, np.tile([3., 4., 0.], (16, 1)))
        extent = np.linalg.norm(np.quantile(a, .95, axis=0)
                                - np.quantile(a, .05, axis=0))
        self.assertGreater(extent, 0.)
        for record in (result, pair):
            for name, expected in (('relativeDepth', .5),
                                   ('relativeOverlapExtent', 5. / extent)):
                self.assertEqual(record[name]['count'], 16)
                for metric in ('median', 'p90', 'max', 'rmse'):
                    self.assertAlmostEqual(record[name][metric], expected)

    def test_aliases_are_deduplicated_and_first_observation_wins(self):
        for point in self.points:
            point['observations'].extend([
                {'image': 'left-alias-00007.png', 'xy': [150., 110.]},
                {'image': 'right-alias-00008.png', 'xy': [160., 120.]},
            ])
        result = self.run_audit()
        self.assertEqual(result['supportedPairs'], 1)
        pair = result['pairs'][0]
        self.assertEqual(pair['matches'], 16)
        self.assertEqual(pair['landmarkIDs'], list(range(16)))
        self.assertEqual(pair['relativeDepth']['max'], 0.)
        np.testing.assert_allclose(pair['bboxFractions'], [.5625, .5625])
        # Two names for one input must not supply a second view.
        for point in self.points:
            point['observations'] = [point['observations'][0],
                                     point['observations'][2]]
        result = self.run_audit()
        self.assertEqual(result['sourcePointObservations'], 16)
        self.assert_rejected(result)

    def test_insufficient_spatial_overlap_in_either_view_is_rejected(self):
        for view in (0, 1):
            with self.subTest(view=view):
                for point, xy in zip(self.points, self.xy):
                    for ob in point['observations']:
                        ob['xy'] = xy.tolist()
                    point['observations'][view]['xy'] = (
                        100. + xy / 20.).tolist()
                result = self.run_audit()
                self.assertEqual(result['sourcePointObservations'], 16)
                self.assert_rejected(result)

    def test_fewer_than_fifteen_correspondences_is_rejected(self):
        self.points = self.points[:14]
        result = self.run_audit()
        self.assertEqual(result['sourcePointObservations'], 14)
        self.assert_rejected(result)

    def test_mixed_depth_footprint_cannot_supply_fifteenth_match(self):
        # The first native point maps to (1.95, 1.95), using this corner.
        self.depth[1, 1, 1] = 20.
        self.points = self.points[:15]
        result = self.run_audit()
        self.assertEqual(result['sourcePointObservations'], 15)
        self.assert_rejected(result)


if __name__ == '__main__':
    unittest.main()

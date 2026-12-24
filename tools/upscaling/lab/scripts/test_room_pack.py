"""Synthetic room-pack raster and bounded-memory inference checks."""
import unittest

import numpy as np
from PIL import Image
import torch

from room_pack import raster, tiled_rgb


class NearestModel(torch.nn.Module):
    def forward(self, x):
        return torch.nn.functional.interpolate(x, scale_factor=4, mode='nearest')


class RoomPackTests(unittest.TestCase):
    def test_runtime_padding_and_flip_use_frame_not_capacity(self):
        pixels = bytes([1, 2, 3, 4, 5, 6])
        actual = raster(pixels, 3, 2, [7, 4], True)
        self.assertEqual(actual.shape, (4, 8))
        np.testing.assert_array_equal(actual[:2, :3], [[3, 2, 1], [6, 5, 4]])
        self.assertEqual(int(actual[:, 3:].sum()), 0)
        self.assertEqual(int(actual[2:, :].sum()), 0)

    def test_klaymen_capacity_does_not_use_small_frame_bounds(self):
        result = raster(bytes([4] * 12), 3, 4, [320, 200], False)
        self.assertEqual(result.shape, (200, 320))

    def test_overflow_rejected(self):
        with self.assertRaises(ValueError):
            raster(bytes([1] * 18), 9, 2, [7, 4], False)

    def test_tile_crops_have_no_coordinate_or_color_shift(self):
        y, x = np.mgrid[:109, :103]
        source = Image.fromarray(np.stack((x % 255, y % 255, (x+y) % 255), axis=-1).astype(np.uint8))
        tiles = []
        output = tiled_rgb(NearestModel(), source, tiles)
        expected = source.resize((412, 436), Image.Resampling.NEAREST).convert('RGBA')
        self.assertEqual(output.tobytes(), expected.tobytes())
        self.assertEqual(len(tiles), 4)


if __name__ == '__main__':
    unittest.main()

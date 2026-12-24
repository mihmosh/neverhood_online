"""Tiny deterministic stand-in model checks the complete-frame processing contract."""
import unittest

import numpy as np
from PIL import Image
import torch

from animation_benchmark import neural_frame


class NearestModel(torch.nn.Module):
    def forward(self, x):
        return torch.nn.functional.interpolate(x, scale_factor=4, mode='nearest')


class AnimationTests(unittest.TestCase):
    def test_tiny_frame_survives_context_padding(self):
        image = Image.new('RGBA', (1, 3), (120, 30, 20, 255))
        result = neural_frame(NearestModel(), image)
        self.assertEqual(result.size, (4, 12))
        self.assertEqual(result.tobytes(), image.resize((4, 12), Image.Resampling.NEAREST).tobytes())

    def test_empty_frame_is_retained(self):
        result = neural_frame(NearestModel(), Image.new('RGBA', (3, 7)))
        self.assertEqual(result.size, (12, 28))
        self.assertEqual(result.getchannel('A').getextrema(), (0, 0))

    def test_hidden_rgb_does_not_bleed_into_object(self):
        image = Image.new('RGBA', (16, 20), (0, 255, 0, 0))
        image.paste((180, 100, 60, 255), (4, 3, 12, 17))
        result = np.asarray(neural_frame(NearestModel(), image))
        visible = result[:, :, 3] > 0
        self.assertTrue(np.all(result[visible, :3] == [180, 100, 60]))
        self.assertEqual(int(visible.sum()), 8 * 14 * 16)


if __name__ == '__main__':
    unittest.main()

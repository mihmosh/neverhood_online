"""Synthetic tests only; no game assets are needed."""
import unittest

import numpy as np
from PIL import Image

from room_baselines import VARIANTS, mask_metrics, upscale


class BaselineTests(unittest.TestCase):
    def setUp(self):
        self.pixels = np.zeros((12, 14, 4), dtype=np.uint8)
        self.pixels[:, :, :3] = [255, 0, 255]
        self.pixels[2:10, 3:11] = [180, 130, 60, 255]
        self.image = Image.fromarray(self.pixels)

    def test_dimensions_and_no_source_mutation(self):
        original = self.image.tobytes()
        for variant in VARIANTS:
            result = upscale(self.image, variant)
            self.assertEqual(result.size, (56, 48))
            self.assertEqual(result.mode, 'RGBA')
        self.assertEqual(self.image.tobytes(), original)

    def test_nearest_is_exact_replication(self):
        expected = np.repeat(np.repeat(self.pixels, 4, axis=0), 4, axis=1)
        np.testing.assert_array_equal(np.asarray(upscale(self.image, 'nearest')), expected)

    def test_preserved_mask(self):
        expected = upscale(self.image, 'nearest').getchannel('A')
        candidate = upscale(self.image, 'bicubic-mask-nearest').getchannel('A')
        self.assertEqual(expected.tobytes(), candidate.tobytes())

    def test_foreground_extension_prevents_transparent_rgb_bleed(self):
        for variant in VARIANTS[1:]:
            result = np.asarray(upscale(self.image, variant))
            visible = result[:, :, 3] > 0
            np.testing.assert_array_equal(result[visible, :3], np.tile([180, 130, 60], (visible.sum(), 1)))

    def test_smoothed_masks_have_coverage(self):
        reference = upscale(self.image, 'nearest')
        for variant in VARIANTS[2:]:
            result = upscale(self.image, variant)
            metrics = mask_metrics(reference, result)
            self.assertGreater(metrics['soft_alpha_pixels'], 0)
            self.assertEqual(metrics['candidate_topology'], {'components': 1, 'holes': 0})

    def test_opaque_and_empty(self):
        for color in [(30, 70, 100, 255), (255, 0, 255, 0)]:
            image = Image.new('RGBA', (8, 8), color)
            for variant in VARIANTS:
                self.assertEqual(upscale(image, variant).getchannel('A').getextrema(), (color[3], color[3]))

    def test_sdf_rejects_fractional_alpha(self):
        self.image.putpixel((4, 4), (180, 130, 60, 128))
        with self.assertRaises(ValueError):
            upscale(self.image, 'bicubic-mask-sdf')
        with self.assertRaises(ValueError):
            upscale(Image.new('RGBA', (8, 8), (100, 100, 100, 128)), 'bicubic-mask-sdf')

    def test_diagnostics_detect_lost_hole(self):
        ring = Image.new('RGBA', (12, 12), (10, 10, 10, 255))
        ring.putpixel((6, 6), (10, 10, 10, 0))
        solid = Image.new('RGBA', (12, 12), (10, 10, 10, 255))
        metrics = mask_metrics(ring, solid)
        self.assertEqual(metrics['reference_topology']['holes'], 1)
        self.assertEqual(metrics['candidate_topology']['holes'], 0)
        self.assertLess(metrics['iou_vs_nearest'], 1)

    def test_deterministic(self):
        for variant in VARIANTS:
            self.assertEqual(upscale(self.image, variant).tobytes(), upscale(self.image, variant).tobytes())


if __name__ == '__main__':
    unittest.main()

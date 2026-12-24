"""CPU-only contract tests for the bounded CUDA smoke harness."""
import unittest
from unittest.mock import patch

import numpy as np
from PIL import Image
import torch
from torch import nn
from torch.nn import functional as F

from animation_benchmark import neural_frame
from gpu_sprite_smoke import check_process_budget, cuda_frame, differences, select_jobs


class NearestModel(nn.Module):
    def __init__(self):
        super().__init__()
        self.marker = nn.Parameter(torch.zeros(1))

    def forward(self, tensor):
        return F.interpolate(tensor, scale_factor=4, mode='nearest')


class SmokeTests(unittest.TestCase):
    def test_selection_is_three_bounded_raw_jobs(self):
        jobs = [{'resource': '04a98c36', 'size': [49, 49]},
                {'resource': '5a38c110', 'size': [157, 49]},
                {'resource': '527ac970', 'size': [83, 171]},
                {'resource': '527ac970', 'size': [190, 200]}]
        self.assertEqual(select_jobs({'jobs': jobs}), jobs[:3])

    def test_preprocessing_matches_existing_cpu_path(self):
        model = NearestModel()
        original_to = torch.Tensor.to

        def cpu_to(tensor, *args, **kwargs):
            if kwargs.get('device') == 'cuda:0':
                kwargs['device'] = 'cpu'
            return original_to(tensor, *args, **kwargs)

        for size in [(1, 1), (7, 4), (13, 17)]:
            with self.subTest(size=size):
                rgba = np.zeros((size[1], size[0], 4), dtype=np.uint8)
                rgba[0, 0] = [40, 80, 120, 255]
                rgba[-1, -1] = [150, 20, 60, 255]
                source = Image.fromarray(rgba)
                expected = neural_frame(model, source)
                with patch.object(torch.Tensor, 'to', cpu_to):
                    actual = cuda_frame(model, source)
                np.testing.assert_array_equal(np.asarray(actual), np.asarray(expected))

    def test_empty_input_preserves_transparent_x4(self):
        result = cuda_frame(NearestModel(), Image.new('RGBA', (3, 2)))
        self.assertEqual(result.size, (12, 8))
        self.assertFalse(np.asarray(result).any())

    def test_metrics_keep_alpha_separate(self):
        a = Image.new('RGBA', (1, 1), (10, 20, 30, 255))
        b = Image.new('RGBA', (1, 1), (11, 22, 30, 254))
        result = differences(a, b)
        self.assertEqual(result['rgb']['mae255'], 1)
        self.assertEqual(result['rgb']['max255'], 2)
        self.assertEqual(result['rgb']['channelsAbove1of255'], 1)
        self.assertEqual(result['alpha']['max255'], 1)
        self.assertFalse(result['alphaExact'])

    def test_metrics_reject_dimension_mismatch(self):
        with self.assertRaises(ValueError):
            differences(Image.new('RGBA', (1, 1)), Image.new('RGBA', (2, 1)))

    def test_external_memory_budget_guard(self):
        with patch('gpu_sprite_smoke.os.getpid', return_value=42):
            with patch('gpu_sprite_smoke.subprocess.check_output', return_value='42, 426\n'):
                self.assertEqual(check_process_budget(), 426)
            with patch('gpu_sprite_smoke.subprocess.check_output', return_value='42, 1025\n'):
                with self.assertRaisesRegex(RuntimeError, 'exceeds 1GiB'):
                    check_process_budget()


if __name__ == '__main__':
    unittest.main()

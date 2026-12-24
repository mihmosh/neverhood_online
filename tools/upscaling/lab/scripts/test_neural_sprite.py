"""CPU experiment tests; pretrained equivalence runs when public artifacts exist."""
import ast
from pathlib import Path
import unittest

import numpy as np
from PIL import Image, ImageDraw
import torch

from neural_sprite import RRDBNet
from structural_sprite import lever_mask
from verify_neural_sprites import edge_waviness

ROOT = Path(__file__).resolve().parents[1]


class StructuralTests(unittest.TestCase):
    def test_straight_capsule_removes_staircase(self):
        image = Image.new('RGBA', (72, 73))
        draw = ImageDraw.Draw(image)
        draw.line([(5, 62), (57, 10)], fill=(120, 85, 65, 255), width=3)
        draw.ellipse((52, 5, 62, 15), fill=(150, 25, 25, 255))
        alpha, fit = lever_mask(image)
        self.assertEqual(alpha.size, (288, 292))
        self.assertGreater(np.count_nonzero((np.asarray(alpha) > 0) & (np.asarray(alpha) < 255)), 0)
        result = Image.new('RGBA', alpha.size)
        result.putalpha(alpha)
        self.assertLess(edge_waviness(result, fit)['rmsOutputPx'], .3)

    def test_nonlever_is_rejected(self):
        with self.assertRaises(ValueError):
            lever_mask(Image.new('RGBA', (72, 73), (80, 80, 80, 255)))


class ModelTests(unittest.TestCase):
    def test_official_architecture_and_checkpoint_equivalence(self):
        directory = ROOT / 'data/room-baselines/models'
        if not (directory / 'official-rrdbnet_arch.py').exists():
            self.skipTest('Download the public model artifacts to run equivalence')
        torch.set_num_threads(2)
        # Only the reviewed class definitions are executed, without package imports.
        tree = ast.parse((directory / 'official-rrdbnet_arch.py').read_text())
        classes = [n for n in tree.body if isinstance(n, ast.ClassDef)]
        for node in classes:
            node.decorator_list = []
        module = ast.fix_missing_locations(ast.Module(body=classes, type_ignores=[]))
        scope = {'torch': torch, 'nn': torch.nn, 'F': torch.nn.functional,
                 'default_init_weights': lambda *a, **k: None,
                 'make_layer': lambda block, count, **kw: torch.nn.Sequential(*(block(**kw) for _ in range(count))),
                 'pixel_unshuffle': torch.nn.functional.pixel_unshuffle}
        exec(compile(module, 'reviewed-official-rrdbnet', 'exec'), scope)
        official = scope['RRDBNet'](3, 3, scale=4, num_feat=64, num_block=23, num_grow_ch=32).eval()
        adapted = RRDBNet().eval()
        for name in ['RealESRNet_x4plus', 'RealESRGAN_x4plus']:
            checkpoint = torch.load(directory / (name + '.pth'), map_location='cpu', weights_only=True)
            weights = checkpoint.get('params_ema', checkpoint.get('params'))
            official.load_state_dict(weights, strict=True)
            adapted.load_state_dict(weights, strict=True)
            torch.manual_seed(3)
            sample = torch.rand(1, 3, 12, 12)
            with torch.inference_mode():
                expected = official(sample)
                actual = adapted(sample)
            self.assertEqual(actual.shape, (1, 3, 48, 48))
            self.assertEqual((expected - actual).abs().max().item(), 0)


if __name__ == '__main__':
    unittest.main()

"""Second-room preparation contracts, independent of original assets and CUDA."""
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from PIL import Image

from room2_sprites import COMMON, SPECIFIC, digest, fingerprint, gallery, prepare_background, specification


class RoomTwoTests(unittest.TestCase):
    def test_reuse_ignores_only_fully_transparent_rgb(self):
        first = Image.new('RGBA', (4, 4), (255, 0, 0, 0))
        second = Image.new('RGBA', (4, 4), (0, 255, 0, 0))
        first.putpixel((1, 1), (120, 80, 30, 255))
        second.putpixel((1, 1), (120, 80, 30, 255))
        original = first.tobytes()
        self.assertEqual(fingerprint(first), fingerprint(second))
        self.assertEqual(first.tobytes(), original)
        second.putpixel((1, 1), (121, 80, 30, 255))
        self.assertNotEqual(fingerprint(first), fingerprint(second))
        self.assertNotEqual(fingerprint(first), fingerprint(first.resize((8, 8))))

    def test_exact_reachable_main_character_subset(self):
        self.assertEqual(len(set(COMMON + SPECIFIC)), 35)
        self.assertTrue(set(['b8699832', 'f229c003', 'ca221107', '11a8e012', '9308c132']).isdisjoint(COMMON + SPECIFIC))
        specs = specification()
        for item in specs:
            if item['actor'] == 'Klaymen':
                self.assertEqual(item['capacity'], [320, 200])
                self.assertEqual(item['replacements'], [False, True])
            else:
                self.assertEqual(item['replacements'], [False])

    def test_ring_capacity_and_outside_door_identity(self):
        specs = specification()
        for resource in ['a85c4011', '8258a030']:
            self.assertEqual({tuple(s['capacity']) for s in specs if s['resource'] == resource}, {(68, 138), (68, 314)})
        outside = next(s for s in specs if s['actor'] == 'outside-door')
        self.assertEqual(outside['selectedFrames'], [19])

    def test_background_derivative_preserves_source(self):
        with tempfile.TemporaryDirectory(dir='/tmp/kilo') as temp:
            root = Path(temp)
            source = root / 'data/source.jpeg'
            source.parent.mkdir()
            Image.new('RGB', (40, 30), '#34678f').save(source)
            before = digest(source)
            output = root / 'data/output'
            output.mkdir()
            with patch('room2_sprites.ROOT', root), patch('room2_sprites.BASE', output):
                prepare_background(source)
            self.assertEqual(digest(source), before)
            with Image.open(output / 'backgrounds/gemini.png') as image:
                self.assertEqual(image.size, (2560, 1920))

    def test_gallery_distinguishes_static_holds_from_original_animation_counters(self):
        with tempfile.TemporaryDirectory(dir='/tmp/kilo') as temp:
            base = Path(temp)
            manifest = {'jobs': [{'id': 'a', 'size': [2, 2]}, {'id': 'b', 'size': [2, 2]}],
                        'cases': [{'id': 'static', 'resource': '06149428', 'actor': 'static', 'remove64': False,
                                   'frames': [{'index': 0, 'job': 'a', 'metadata': {'x': 0, 'y': 0}}]},
                                  {'id': 'animation', 'resource': 'c4080034', 'actor': 'flytrap', 'remove64': False,
                                   'frames': [{'index': 0, 'job': 'b', 'metadata': {'x': 0, 'y': 0, 'durationTicks': 3}}]}]}
            with patch('room2_sprites.BASE', base):
                gallery(manifest)
            page = (base / 'index.html').read_text()
            self.assertIn('"ms": 1000', page)
            self.assertIn('"ms": 123', page)
            self.assertIn('p.cache.size>4', page)
            self.assertNotIn('durationTicks', manifest['cases'][0]['frames'][0]['metadata'])


if __name__ == '__main__':
    unittest.main()

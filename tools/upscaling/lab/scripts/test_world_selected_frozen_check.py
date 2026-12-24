import json
from pathlib import Path
import tempfile
import unittest
from unittest import mock

from world_selected_frozen_check import make_bank, point_lookup
from world_sparse import sha256


class FrozenMeasurementsTests(unittest.TestCase):
    def test_canonical_feature_renumbering_does_not_change_native_measurements(self):
        original = [dict(id=10, observations=[dict(image='clip.png', keypoint=200, xy=[12.5, 38.25])])]
        canonical = [dict(id=29, observations=[dict(image='clip.png', keypoint=3, xy=[12.5, 38.25])])]
        first, _ = point_lookup(original)
        second, _ = point_lookup(canonical)
        self.assertEqual(set(first), set(second))
        self.assertEqual(first[('clip.png', (12.5, 38.25))], 10)
        self.assertEqual(second[('clip.png', (12.5, 38.25))], 29)

    def test_multiple_landmarks_at_one_native_pixel_are_not_cherry_picked(self):
        points = [dict(id=i, observations=[dict(image='clip.png', xy=[12.5, 38.25])]) for i in (10, 20)]
        lookup, ambiguous = point_lookup(points)
        self.assertFalse(lookup)
        self.assertEqual(ambiguous, {('clip.png', (12.5, 38.25))})

    def test_cached_bank_rejects_manifest_or_source_identity_changes(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            train = root/'train'
            train.mkdir()
            (train/'source-snapshot.json').write_text('{}')
            (root/'manifest.json').write_text(json.dumps(dict(observations=[])))
            bank = dict(testManifestSHA256=sha256(root/'manifest.json'),
                        trainingManifestSHA256=sha256(train/'source-snapshot.json'), frames=[])
            (root/'frozen-native-matches.json').write_text(json.dumps(bank))
            with mock.patch('world_selected_frozen_check.TRAIN', train):
                self.assertEqual(make_bank(root), bank)
                (train/'source-snapshot.json').write_text('{"modified": true}')
                with self.assertRaisesRegex(ValueError, 'training identity'):
                    make_bank(root)
                (train/'source-snapshot.json').write_text('{}')
                (root/'manifest.json').write_text(json.dumps(dict(observations=[], modified=True)))
                with self.assertRaisesRegex(ValueError, 'test frames'):
                    make_bank(root)

    def test_reserved_pixel_bytes_are_checked_even_with_cached_bank(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root/'images').mkdir()
            (root/'images/source.png').write_bytes(b'original-png')
            (root/'manifest.json').write_text(json.dumps(dict(observations=[
                dict(file='source.png', pngSHA256=sha256(root/'images/source.png'))])))
            (root/'frozen-native-matches.json').write_text('{}')
            (root/'images/source.png').write_bytes(b'changed-png')
            with self.assertRaisesRegex(ValueError, 'native PNG changed'):
                make_bank(root)


if __name__ == '__main__':
    unittest.main()

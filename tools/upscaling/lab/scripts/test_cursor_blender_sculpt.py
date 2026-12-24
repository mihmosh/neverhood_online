"""Artifact checks for the private round cone-and-sausage Blender experiment."""
import hashlib
import json
import unittest
from pathlib import Path

from PIL import Image

ROOT = Path(__file__).resolve().parents[1]
STUDY = ROOT / 'data/cursor-study'
OUT = STUDY / 'blender-sculpt'


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


class SculptArtifacts(unittest.TestCase):
    def test_originals_unchanged(self):
        inventory = {item['file']: item['sha256'] for item in json.loads((STUDY / 'checksums.json').read_text())}
        for name in ['contract.json', 'engine-map.json'] + [f'sheets/6520a400/r4-f{i}-native.png' for i in range(3)]:
            self.assertEqual(digest(STUDY / name), inventory[name], name)

    def test_closed_round_geometry_not_a_relief(self):
        report = json.loads((OUT / 'scene-check.json').read_text())
        self.assertEqual(report['nonManifoldEdges'], 0)
        self.assertGreater(report['volume'], 0)
        self.assertEqual(report['imageTextureNodes'], [])
        self.assertEqual(report['frameShapeKeys'], [[0, 0], [1, 0], [0, 1]])
        self.assertEqual(len(report['crossSections']), 6)
        for section in report['crossSections']:
            self.assertGreater(section['depth'], 4)
            self.assertTrue(.85 < section['ratio'] < 1.15)

    def test_shaft_is_narrow_at_arrowhead_and_broad_at_free_end(self):
        report = json.loads((OUT / 'scene-check.json').read_text())
        self.assertGreater(report['shaftTaper']['farDiameter'], report['shaftTaper']['nearDiameter']*1.2)
        metadata = json.loads((OUT / 'model-metadata.json').read_text())
        self.assertLess(metadata['shaftRadii']['nearArrowhead'], metadata['shaftRadii']['freeEnd'])

    def test_private_local_configuration(self):
        report = json.loads((OUT / 'scene-check.json').read_text())
        self.assertFalse(report['telemetryConsent'])
        self.assertFalse(any(report['optionalIntegrations'].values()))
        log = json.loads((OUT / 'build-mcp.json').read_text())
        self.assertTrue(log['telemetryDisabled'])
        self.assertIn('execute_blender_code', log['tools'])
        self.assertEqual(log['scriptSHA256'], digest(ROOT / 'scripts/cursor_blender_sculpt.py'))
        self.assertFalse(log['execution']['isError'])

    def test_transparent_exports_and_contract(self):
        report = json.loads((OUT / 'validation.json').read_text())
        self.assertEqual(report['hotspot'], [3, 7])
        self.assertEqual(report['exportHotspot'], [12, 28])
        self.assertEqual(report['logicalSize'], [32, 32])
        self.assertEqual(report['originalOrdinals'], [0, 1, 2])
        fingerprints = []
        for ordinal, record in enumerate(report['frames']):
            source = STUDY / f'sheets/6520a400/r4-f{ordinal}-native.png'
            export = OUT / f'r4-f{ordinal}-sculpt-128.png'
            self.assertEqual(record['sourceSHA256'], digest(source))
            self.assertEqual(record['candidateSHA256'], digest(export))
            with Image.open(OUT / f'r4-f{ordinal}-sculpt-512.png') as master, Image.open(export) as candidate:
                self.assertEqual(master.size, (512, 512))
                self.assertEqual(candidate.size, (128, 128))
                self.assertEqual(candidate.mode, 'RGBA')
                self.assertEqual(candidate.getpixel((0, 0))[3], 0)
                self.assertEqual(candidate.getchannel('A').getextrema(), (0, 255))
            self.assertEqual(record['mask']['candidate_topology'], {'components': 1, 'holes': 0})
            fingerprints.append(digest(export))
        self.assertEqual(len(set(fingerprints)), 3)
        with Image.open(OUT / 'sprite-sheet-128.png') as sheet:
            self.assertEqual(sheet.size, (384, 128))

    def test_exact_animation_ordinals_and_duration(self):
        for name in ('cursor-animation.webp', 'comparison-animation.webp'):
            with Image.open(OUT / name) as image:
                self.assertEqual(image.n_frames, 3)
                durations = []
                for i in range(3):
                    image.seek(i)
                    image.load()
                    durations.append(image.info['duration'])
                self.assertEqual(durations, [82, 82, 82])
                self.assertEqual(sum(durations), 246)

    def test_scene_and_multiangle_proof_exist(self):
        scene = OUT / 'cursor-sculpt.blend'
        with scene.open('rb') as stream:
            self.assertEqual(stream.read(7), b'BLENDER')
        self.assertGreater(scene.stat().st_size, 100000)
        with Image.open(OUT / 'volume-check.png') as proof:
            self.assertEqual(proof.size, (1024, 1080))
        self.assertTrue((OUT / 'RESULTS.md').is_file())


if __name__ == '__main__':
    unittest.main()

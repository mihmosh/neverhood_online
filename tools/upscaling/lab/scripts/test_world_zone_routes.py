import json
import os
from pathlib import Path
import unittest

from PIL import Image
import hashlib
from world_zone_routes import (SOURCE, LISTS, build_graph, destination, nid,
                               read_navigation, sha, turn_index)


class RoutesTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tables = read_navigation(SOURCE / 'web/public/runtime/neverhood.dat')
        cls.graph, cls.refs = build_graph(cls.tables)

    def test_exact_registry_and_initial(self):
        self.assertEqual(len(self.refs), 47)
        self.assertEqual(len(self.graph['nodes']), 19)
        self.assertEqual(self.graph['initialNode'], 's0-i1')
        self.assertEqual(next(n for n in self.graph['nodes'] if n['id'] == 's0-i1')['heldVideoId'], '2028a041')
        held = {h for h, refs in self.refs.items() if refs[0]['field'] == 'fileHash'}
        self.assertEqual(len(held), 13)
        self.assertNotIn('20080a0b', self.refs)
        self.assertEqual(set(self.graph['scope']['listIds']), set(LISTS))

    def test_turn_wrap_and_skips(self):
        for scene, lid in enumerate(LISTS):
            rows = self.tables[lid]
            for row in rows:
                for action, step in [('left', -1), ('right', 1)]:
                    edge = next(e for e in self.graph['edges'] if e['id'] == f's{scene}-i{row["index"]}-{action}')
                    self.assertEqual(edge['to'], nid(scene, (row['index'] + step) % len(rows)))
                    self.assertEqual(edge['videoId'], row[action])
                    self.assertIsNone(next(n for n in self.graph['nodes'] if n['id'] == edge['to'])['sameOpticalCenter'])
        self.assertEqual(turn_index([{'interactive': 1}, {'interactive': 0}, {'interactive': 1}], 0, 1), 2)
        self.assertEqual(turn_index([{'interactive': 1}, {'interactive': 0}, {'interactive': 1}], 0, -1), 2)

    def test_all_forward_results(self):
        expected = {'s0-i0': 'external-1000', 's0-i1': 's1-i4', 's1-i0': 'external-3000',
                    's1-i1': 's0-i0', 's1-i2': 's2-i1', 's1-i4': 's3-i1', 's1-i5': 'external-2400',
                    's2-i0': 's1-i5', 's2-i1': 'external-2200', 's3-i0': 's1-i1', 's3-i1': 'external-1200'}
        forward = {e['from']: e for e in self.graph['edges'] if e.get('action') == 'forward'}
        self.assertEqual(set(forward), set(expected))
        self.assertEqual(sum(e['kind'] == 'walk' for e in forward.values()), 8)
        self.assertEqual(sum(e['kind'] == 'instant' for e in forward.values()), 3)
        for source, target in expected.items():
            edge = forward[source]
            self.assertEqual(edge['to'], target)
            self.assertEqual(edge['moduleResult'], int(source.split('-i')[1]))
            self.assertEqual(edge['navigationIndexAfterClick'], edge['moduleResult'])
            self.assertTrue(any(p['file'].endswith('module2300.cpp') for p in edge['evidence']))
        self.assertIsNone(forward['s0-i0']['videoId'])
        self.assertTrue(forward['s2-i1']['middleFlag'])
        self.assertEqual(destination(1, 3)[0], 's1-i3')

    def test_destinations_and_evidence(self):
        nodes = {n['id'] for n in self.graph['nodes']}
        self.assertEqual(len(nodes), len(self.graph['nodes']))
        self.assertEqual(len({e['id'] for e in self.graph['edges']}), len(self.graph['edges']))
        for edge in self.graph['edges']:
            self.assertIn(edge['from'], nodes)
            self.assertIn(edge['to'], nodes)
            self.assertTrue(edge['evidence'])
            for proof in edge['evidence']:
                self.assertLessEqual(proof['lineStart'], proof['lineEnd'])
        self.assertEqual({e['videoId'] for e in self.graph['edges'] if e.get('videoId')},
                         {h for h, refs in self.refs.items() if refs[0]['field'] != 'fileHash'})

    def test_engine_line_contract(self):
        (SOURCE / 'scummvm/AI-GUIDELINES.md').read_text()
        from world_zone_routes import MODULE, NAV, GAME
        expected = {
            MODULE: {61: 'createScene(0, 1);', 75: 'createNavigationScene(0x004B67B8, which);',
                     79: 'createNavigationScene(0x004B67E8, which);', 87: 'createNavigationScene(0x004B6878, which);',
                     91: 'if (getGlobalVar(V_WALL_BROKEN))', 95: 'createNavigationScene(0x004B68A8, which);',
                     121: 'if (_moduleResult == 1)', 122: 'createScene(1, 4);', 124: 'leaveModule(0);',
                     127: 'if (_moduleResult == 1)', 128: 'createScene(0, 0);',
                     129: 'else if (_vm->isDemo() && !(_vm->isBigDemo() && _moduleResult == 4))',
                     131: 'else if (_moduleResult == 2)', 132: 'createScene(2, 1);',
                     133: 'else if (_moduleResult == 3)', 134: 'createScene(1, 3);',
                     135: 'else if (_moduleResult == 4)', 136: 'createScene(3, 1);',
                     137: 'else if (_moduleResult == 5)', 138: 'leaveModule(3);', 140: 'leaveModule(4);',
                     143: 'if (_moduleResult == 1)', 144: 'leaveModule(1);', 146: 'createScene(1, 5);',
                     149: 'if (_moduleResult == 1)', 150: 'leaveModule(2);', 152: 'createScene(1, 1);',
                     156: 'createScene(1, 2);'},
            NAV: {86: 'sendMessage(_parentModule, 0x1009, _navigationIndex);',
                  97: '_smackerPlayer->open(navigationItem.fileHash, true);',
                  166: '_navigationIndex--;', 168: '_navigationIndex = _navigationList->size() - 1;',
                  169: '} while (!(*_navigationList)[_navigationIndex].interactive);',
                  183: '_navigationIndex++;', 185: '_navigationIndex = 0;',
                  186: '} while (!(*_navigationList)[_navigationIndex].interactive);',
                  196: 'if (navigationItem.middleFlag) {',
                  198: 'sendMessage(_parentModule, 0x1009, _navigationIndex);',
                  200: '_smackerFileHash = navigationItem.middleSmackerFileHash;', 204: '_leaveSceneAfter = true;'},
            GAME: {635: 'createModule(2300, 0);', 707: 'createModule(1200, 0);',
                   709: 'createModule(1000, 1);', 713: 'createModule(2200, 0);',
                   715: 'createModule(2400, 0);', 717: 'createModule(3000, 0);',
                   702: 'createModule(2300, 1);', 641: 'createModule(2300, 2);',
                   720: 'createModule(2300, 3);', 802: 'createModule(2300, 4);'}}
        for file, statements in expected.items():
            lines = (SOURCE / file).read_text().splitlines()
            for line, text in statements.items():
                self.assertEqual(lines[line - 1].strip(), text, f'{file}:{line}')

    def test_generated_artifact(self):
        path = os.environ.get('WORLD_ZONE_GRAPH')
        if not path:
            self.skipTest('Set WORLD_ZONE_GRAPH to audit a generated artifact')
        path = Path(path)
        graph = json.loads(path.read_text())
        self.assertEqual({v['id'] for v in graph['videos']}, set(self.refs))
        self.assertEqual(graph['counts']['mediaClips'], 34)
        self.assertTrue(graph['inputsUnchanged'])
        for video in graph['videos']:
            self.assertEqual(sha(video['sourcePath']), video['sourceSHA256'])
            self.assertEqual(len(video['fullFrameIndex']), video['frameCount'])
            self.assertEqual(len(video['frames']), min(8, video['frameCount']))
            self.assertEqual([f['frame'] for f in video['fullFrameIndex']], list(range(video['frameCount'])))
            for frame in video['frames']:
                file = path.parent / frame['path']
                self.assertEqual(sha(file), frame['pngSHA256'])
                with Image.open(file) as image:
                    self.assertEqual(image.size, (video['nativeWidth'], video['nativeHeight']))
                    self.assertEqual(hashlib.sha256(image.convert('RGB').tobytes()).hexdigest(), frame['rgbSHA256'])
                self.assertEqual(frame['rgbSHA256'], video['fullFrameIndex'][frame['frame']]['rgbSHA256'])
                self.assertEqual(frame['sourceClipTime'], video['fullFrameIndex'][frame['frame']]['sourceClipTime'])
            if video['mediaProvenance']:
                self.assertEqual(sha(path.parent / 'media' / (video['id'] + '.mp4')), video['mediaProvenance']['sha256'])
        from fractions import Fraction
        from world_zone_routes import ROOT, load
        exports = {v['source']['sha256']: v for v in load(ROOT / 'data/locations/manifest.json')['videos']}
        for video in graph['videos']:
            if not video['mediaUrl']:
                continue
            output = next(o for o in exports[video['sourceSHA256']]['outputs'] if o['path'] == 'preview.mp4')
            stream = next(s for s in output['streams'] if s['codec_type'] == 'video')
            self.assertEqual(Fraction(stream['r_frame_rate']), Fraction(video['fps']))
            self.assertEqual(int(stream['nb_read_frames']), video['frameCount'])
            self.assertEqual(float(stream['start_time']), 0)


if __name__ == '__main__':
    unittest.main()

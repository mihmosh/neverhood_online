import unittest

from world_neighborhood import LISTS, ROOT, SOURCE, build, read_navigation


class NeighborhoodTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.result = build()

    def test_all_module_lists_and_fields(self):
        tables = read_navigation(SOURCE / 'web/public/runtime/neverhood.dat')
        actual = set()
        for video in self.result['videos'] + self.result['heldNavigationVideos']:
            for ref in video['references']:
                actual.add((ref['listId'], ref['orientation'], ref['field'], video['resourceHash']))
        expected = {(list_id, row['index'], field, row[field]) for list_id in LISTS
                    for row in tables[list_id] for field in ('fileHash', 'left', 'right', 'middle')
                    if row[field] != '00000000'}
        self.assertEqual(actual, expected)
        self.assertEqual(len(self.result['videos']), 47)
        self.assertEqual(len(self.result['heldNavigationVideos']), 17)

    def test_manifest_references_independent(self):
        import json
        master = json.loads((ROOT / 'data/locations/manifest.json').read_text())
        expected = set()
        for video in master['videos']:
            for ref in video['categoryProvenance']:
                if ref.get('listId') in LISTS:
                    expected.add(video['source']['selectedResourceHash'])
        self.assertEqual({v['resourceHash'] for v in self.result['videos']}, expected)

    def test_current_and_reverse_transition(self):
        edge = self.result['currentTransition']
        self.assertEqual((edge['sourceScene'], edge['sourceOrientation'], edge['destinationScene'], edge['destinationOrientation']), (1, 2, 2, 1))
        reverse = next(e for e in self.result['edges'] if e['videoHash'] == '020020c1')
        self.assertEqual((reverse['sourceScene'], reverse['sourceOrientation'], reverse['destinationScene'], reverse['destinationOrientation']), (2, 0, 1, 0))

    def test_mushroom_all_directions(self):
        hashes = {v['resourceHash'] for v in self.result['videos'] if any(r['scene'] == 2 for r in v['references'])}
        self.assertEqual(hashes, {'80005041', '00140061', '80020061', '00800861', '020020c1'})
        held = {v['resourceHash'] for v in self.result['heldNavigationVideos'] if any(r['scene'] == 2 for r in v['references'])}
        self.assertEqual(held, {'082000c1', '00200055'})

    def test_scope_and_state_variants(self):
        self.assertEqual(sum(v['nearby'] for v in self.result['videos']), 42)
        self.assertEqual(sum(v['nearby'] for v in self.result['heldNavigationVideos']), 15)
        self.assertEqual(len(self.result['cutscenes']), 9)
        scene3 = [n for n in self.result['nodes'] if n['scene'] == 3]
        self.assertEqual({n['condition'] for n in scene3}, {'V_CREATURE_ANGRY == 0', 'V_CREATURE_ANGRY != 0'})
        for video in self.result['videos']:
            self.assertEqual(video['nearby'], any(r['scene'] != 4 for r in video['references']))


if __name__ == '__main__':
    unittest.main()

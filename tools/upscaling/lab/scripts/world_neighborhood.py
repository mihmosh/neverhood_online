#!/usr/bin/env python3
"""Inventory Module2600 navigation from local engine tables, without media changes."""
import argparse
import hashlib
import json
from pathlib import Path
import struct
import time
import uuid

ROOT = Path(__file__).resolve().parents[1]
SOURCE = ROOT.parents[2]


def original_source(folder, relative, source=SOURCE):
    """Hash-pinned manifests predate the move into this repository: they name a sibling 'neverhood/'."""
    marker = '../neverhood/'
    if marker in relative:
        return (Path(source) / relative.split(marker, 1)[1]).resolve()
    return (Path(folder) / relative).resolve()
MODULE = 'scummvm/engines/neverhood/modules/module2600.cpp'
NAV = 'scummvm/engines/neverhood/navigationscene.cpp'
LISTS = {
    '004b8608': (0, 'courtyard_adjacent', 'always', 62, 570),
    '004b8638': (1, 'direct_neighbor_courtyard', 'always', 66, 571),
    '004b86c8': (2, 'same_area_mushroom', 'always', 70, 573),
    '004b86f8': (3, 'courtyard_adjacent', 'V_CREATURE_ANGRY == 0', 77, 575),
    '004b8758': (3, 'courtyard_adjacent_state_variant', 'V_CREATURE_ANGRY != 0', 75, 574),
    '004b8698': (6, 'courtyard_adjacent', 'always', 85, 572),
    '004b87b8': (4, 'boundary_not_nearby', 'always', 81, 576),
}
VISIBLE_SAMPLES = {
    '00140061': ['end'], '00800861': ['first'], '008c0451': ['end'],
    '010c0451': ['first'], '02080181': ['first'], '020c1001': ['first', 'middle', 'end'],
    '04080141': ['end'], '04291000': ['end'], '10184105': ['first', 'middle', 'end'],
    '400c8051': ['first'], '400e0051': ['end'], '80005041': ['end'],
    '80020061': ['first'], '84182101': ['first'],
    '018c0404': ['first', 'middle', 'end'], '018c0407': ['first', 'middle', 'end'],
    '818c0405': ['first', 'middle', 'end'], '30090001': ['middle'],
    '00200055': ['first', 'middle', 'end'], '041c00c1': ['first', 'middle', 'end'],
    '10190501': ['first', 'middle', 'end'],
}


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def read_navigation(path):
    data = path.read_bytes()
    assert struct.unpack_from('<II', data) == (0x11223344, 0)
    offset = 8

    def u32():
        nonlocal offset
        value, = struct.unpack_from('<I', data, offset)
        offset += 4
        return value

    for kind in ('messages', 'rects', 'hits'):
        for _ in range(u32()):
            u32()
            for _ in range(u32()):
                if kind == 'rects':
                    offset += 8
                    count = u32()
                    offset += count * 12
                else:
                    offset += 6 if kind == 'messages' else 10
    lists = {}
    for _ in range(u32()):
        list_id = f'{u32():08x}'
        rows = []
        for index in range(u32()):
            start = offset
            hashes = [f'{u32():08x}' for _ in range(4)]
            interactive, middle_flag = data[offset:offset + 2]
            offset += 2
            cursor = f'{u32():08x}'
            rows.append(dict(index=index, fileHash=hashes[0], left=hashes[1],
                             right=hashes[2], middle=hashes[3], interactive=interactive,
                             middleFlag=middle_flag, cursor=cursor, byteOffset=start))
        lists[list_id] = rows
    assert len(lists) == 51 and sum(map(len, lists.values())) == 145
    return lists


def exits(scene, index):
    # Each tuple is destination scene, entry orientation, condition, source lines.
    return {
        (0, 0): [(None, None, 'leaveModule(0)', [143, 144])],
        (0, 1): [(1, 3, 'always', [141, 142])],
        (1, 0): [(6, 0, 'always', [147, 148])],
        (1, 1): [(0, 0, 'always', [149, 150])],
        (1, 2): [(2, 1, 'always', [151, 152])],
        (1, 3): [(3, 0, 'always', [153, 154])],
        (2, 0): [(1, 0, 'always', [157, 158])],
        (2, 1): [(1002, None, 'not demo', [159, 163]), (9999, None, 'demo', [160, 161])],
        (3, 0): [(4, 0, 'V_CREATURE_ANGRY != 0', [167, 169]),
                 (1003, None, 'V_CREATURE_ANGRY == 0', [170, 171])],
        (3, 2): [(1, 1, 'always', [172, 173])],
        (3, 3): [(4, 0, 'V_CREATURE_ANGRY != 0', [174, 176]),
                 (7, None, 'V_CREATURE_ANGRY == 0; set V_CREATURE_ANGRY=1', [177, 179])],
        (4, 0): [(None, None, 'leaveModule(1)', [184, 185])],
        (4, 1): [(3, 1, 'always', [186, 187])],
        (6, 0): [(1006, None, 'not demo', [190, 194]), (9999, None, 'demo', [191, 192])],
        (6, 1): [(1, 2, 'always', [196, 197])],
    }.get((scene, index), [])


def build(root=ROOT, source=SOURCE):
    locations = root / 'data/locations'
    master_path = locations / 'manifest.json'
    master = json.loads(master_path.read_text())
    videos = {v['source']['selectedResourceHash']: v for v in master['videos']}
    candidates_path = source / 'private-research/inputs/video-candidates.json'
    candidates = {v['requestedHash']: v for v in json.loads(candidates_path.read_text())['videos']}
    tables = read_navigation(source / 'web/public/runtime/neverhood.dat')
    result = dict(version=1, private=True, currentResourceHash='020c1001',
                  scope='Mushroom scene2, immediate courtyard scene1, courtyard-adjacent scenes0/3/6; scene4 boundary only. No recursive world expansion.',
                  orientationConvention='Integer navlist index, not compass direction. Left decrements and right increments cyclically, skipping noninteractive entries.',
                  playbackEvidence={'path': NAV, 'leftLines': [159, 174], 'rightLines': [176, 191],
                                    'middleLines': [193, 205], 'completionLines': [83, 100]},
                  nodes=[], edges=[], videos=[], heldNavigationVideos=[], cutscenes=[],
                  inputs=[{'path': str(p), 'sha256': digest(p)} for p in
                          [master_path, candidates_path, source / MODULE, source / NAV,
                           source / 'web/public/runtime/neverhood.dat',
                           source / 'scummvm/devtools/create_neverhood/tables.h',
                           source / 'scummvm/engines/neverhood/staticdata.cpp']])
    refs = {}
    for list_id, (scene, classification, condition, line, table_line) in LISTS.items():
        rows = tables[list_id]
        result['nodes'].append(dict(scene=scene, listId=list_id, classification=classification,
                                    condition=condition, orientations=rows,
                                    evidence=[{'path': MODULE, 'line': line},
                                              {'path': 'scummvm/devtools/create_neverhood/tables.h', 'line': table_line}]))
        for row in rows:
            for field in ('fileHash', 'left', 'right', 'middle'):
                h = row[field]
                if h == '00000000':
                    continue
                playable = field != 'middle' or not row['middleFlag']
                ref = dict(scene=scene, listId=list_id, orientation=row['index'], field=field,
                           classification=classification, condition=condition, playable=playable,
                           tableByteOffset=row['byteOffset'], moduleLine=line)
                refs.setdefault(h, []).append(ref)
            for direction in ('left', 'right', 'middle'):
                h = row[direction]
                edge = dict(sourceScene=scene, sourceList=list_id, sourceOrientation=row['index'],
                            action=direction, stateCondition=condition,
                            videoHash=h if h != '00000000' and (direction != 'middle' or not row['middleFlag']) else None)
                if direction in ('left', 'right') and h != '00000000':
                    delta = -1 if direction == 'left' else 1
                    dest = (row['index'] + delta) % len(rows)
                    while not rows[dest]['interactive']:
                        dest = (dest + delta) % len(rows)
                    edge.update(destinationScene=scene, destinationOrientation=dest, transition='turn',
                                evidence={'path': NAV, 'lines': [159, 170] if delta == -1 else [176, 187]})
                    result['edges'].append(edge)
                elif direction != 'middle' or row['middleFlag'] or h != '00000000':
                    for dst, entry, state, lines in exits(scene, row['index']):
                        result['edges'].append(dict(edge, destinationScene=dst, destinationOrientation=entry,
                                                   transition='scene_exit', transitionCondition=state,
                                                   evidence={'path': MODULE, 'lines': lines}))
    for h, references in sorted(refs.items()):
        if h not in videos:
            v = candidates[h]
            path = source / 'private-assets' / v['relativeAssetPath']
            assert path.is_file() and digest(path) == v['sourceSHA256']
            assert all(r['field'] == 'fileHash' for r in references)
            result['heldNavigationVideos'].append(dict(resourceHash=h, references=references,
                sourcePath=str(path), originalPath=str(path), ffv1Path=None,
                sourceSHA256=v['sourceSHA256'], frameCount=v['frameCount'],
                nearby=any(r['classification'] != 'boundary_not_nearby' for r in references),
                note='Initial/held navigation SMK. Excluded from existing390-video export, NOT a non-video resource.',
                visualMushroomOverlap=None, visualVerification='not_yet_reviewed'))
            continue
        v = videos[h]
        folder = locations / v['directory']
        manifest = folder / Path(v['manifest']).name
        entry = dict(resourceHash=h, references=references,
                     nearby=any(r['classification'] != 'boundary_not_nearby' for r in references),
                     manifestPath=str(manifest), sourcePath=str(original_source(folder, v['source']['originalPath'], source)),
                     originalPath=str(folder / v['original']['path']),
                     ffv1Path=str(folder / 'original.ffv1.mkv'),
                     previewPath=str(folder / 'preview.mp4'),
                     sourceSHA256=v['source']['sha256'], frameCount=v['source']['frameCount'],
                     visualMushroomOverlap=None, visualVerification='not_yet_reviewed')
        assert all(Path(entry[k]).is_file() for k in ('manifestPath', 'sourcePath', 'originalPath', 'ffv1Path', 'previewPath'))
        assert digest(manifest) == v['manifestSHA256']
        entry['manifestSHA256'] = v['manifestSHA256']
        entry['verifiedMedia'] = []
        ffv1 = next(o for o in v['outputs'] if o['path'] == 'original.ffv1.mkv')
        for path, expected in [(Path(entry['sourcePath']), v['source']['sha256']),
                               (Path(entry['originalPath']), v['original']['sha256']),
                               (Path(entry['ffv1Path']), ffv1['sha256'])]:
            actual = digest(path)
            assert actual == expected, str(path)
            entry['verifiedMedia'].append(dict(path=str(path), sha256=actual))
        result['videos'].append(entry)
    for scene, hashes, conditions, lines, label in [
        (1002, ['018c0404', '018c0407', '818c0405'],
         ['V_FRUIT_COUNTING_INDEX == 1', 'V_FRUIT_COUNTING_INDEX == 2', 'otherwise'], [96, 107], 'mushroom_interaction_state_variants'),
        (1003, ['001c0007'], ['V_CREATURE_ANGRY == 0'], [109, 111], 'adjacent_creature_interaction_not_nav'),
        (7, ['30090001'], ['sets V_CREATURE_ANGRY=1 before playback; then leaveModule(0)'], [87, 90], 'creature_cutscene_not_nav'),
        (1006, ['049a1181', '04981181'], ['V_WATER_RUNNING != 0', 'V_WATER_RUNNING == 0'], [113, 118], 'adjacent_water_approach_state_variants_not_nav'),
        (1008, ['42b80941', '42980941'], ['V_WATER_RUNNING != 0', 'V_WATER_RUNNING == 0'], [120, 125], 'water_return_state_variants_not_nav'),
    ]:
        for h, state in zip(hashes, conditions):
            v = videos[h]
            folder = locations / v['directory']
            result['cutscenes'].append(dict(resourceHash=h, scene=scene, classification=label,
                condition=state, ffv1Path=str(folder / 'original.ffv1.mkv'),
                originalPath=str(folder / v['original']['path']),
                manifestPath=str(folder / Path(v['manifest']).name),
                sourceSHA256=v['source']['sha256'], frameCount=v['source']['frameCount'],
                evidence={'path': MODULE, 'lines': lines}, visualMushroomOverlap=None))
    result['currentTransition'] = next(e for e in result['edges'] if e['videoHash'] == '020c1001')
    result['stateTransitions'] = [
        dict(sourceScene=1002, destinationScene=2, destinationOrientation=1, evidence={'path': MODULE, 'lines': [205, 206]},
             effect='V_FRUIT_COUNTING_INDEX >=2 resets to0; otherwise increments (104-107)'),
        dict(sourceScene=1003, destinationScene=3, destinationOrientation=0, evidence={'path': MODULE, 'lines': [208, 209]}),
        dict(sourceScene=1006, destinationScene=8, destinationOrientation=-1, evidence={'path': MODULE, 'lines': [211, 212]}),
        dict(sourceScene=8, destinationScene=1008, evidence={'path': MODULE, 'lines': [202, 203]},
             note='Scene2609 water/button puzzle, not a nav video; background51409a16 lines226-239'),
        dict(sourceScene=1008, destinationScene=6, destinationOrientation=0, evidence={'path': MODULE, 'lines': [214, 215]}),
        dict(sourceScene=7, destinationModule=1200, evidence={'path': MODULE, 'lines': [199, 200]},
             note='leaveModule(0), gamemodule.cpp725-733'),
    ]
    result['counts'] = dict(navigationLists=len(LISTS), navigationVideos=len(result['videos']),
                           nearbyNavigationVideos=sum(v['nearby'] for v in result['videos']),
                           cutsceneStateVideos=len(result['cutscenes']), heldNavigationVideos=len(result['heldNavigationVideos']),
                           nearbyHeldNavigationVideos=sum(v['nearby'] for v in result['heldNavigationVideos']))
    result['completeness'] = dict(
        everyModule2600NavigationListIncluded=True,
        everyNonzeroLeftRightMiddleFieldIncluded=True,
        everyInitialHeldFileHashIncluded=True,
        scopeBoundary='Scene4 is listed for Module2600 audit completeness but excluded from nearby selection.',
        initialHeldPlaybackEvidence={'path': NAV, 'lines': [49, 49]},
        staticTableFormatEvidence={'path': 'scummvm/engines/neverhood/staticdata.cpp', 'lines': [151, 167]},
        interpretation='Nearby is topological, not a claim of common visible surfaces or calibrated camera compatibility.')
    return result


def annotate_reviewed_samples(result):
    """Record the human-readable native sheets reviewed for this inventory."""
    for item in result['videos'] + result['heldNavigationVideos'] + result['cutscenes']:
        visible = VISIBLE_SAMPLES.get(item['resourceHash'], [])
        item['visualMushroomOverlap'] = bool(visible)
        item['visualMushroomVisibleSamples'] = visible
        item['visualVerification'] = 'native_first_middle_end_contact_sheet_review'
        item['visualCaveat'] = 'Yes means mushroom visibly identifiable in sampled frame(s); no means not confirmed in these samples, not proof of absence in the entire clip. No feature registration implied.'
    result['visualReview'] = dict(
        basis='Local native320x240 first/mid/end samples, no resized or inferred media.',
        movementNavigationYes=sorted(h for h in VISIBLE_SAMPLES if any(v['resourceHash'] == h for v in result['videos'])),
        note='Small distant red edge fragments in scene3 are not counted as confirmed mushroom identity.')


def contact_sheets(out, result):
    import cv2
    import numpy as np
    cv2.setNumThreads(1)
    entries = result['videos'] + result['cutscenes'] + result['heldNavigationVideos']
    for page in range((len(entries) + 11) // 12):
        chunk = entries[page * 12:(page + 1) * 12]
        canvas = np.full((len(chunk) * 264, 960, 3), 24, np.uint8)
        for row, item in enumerate(chunk):
            cap = cv2.VideoCapture(item['ffv1Path'] or item['sourcePath'])
            count = int(cap.get(cv2.CAP_PROP_FRAME_COUNT))
            indices = [0, count // 2, count - 1]
            for col, frame in enumerate(indices):
                cap.set(cv2.CAP_PROP_POS_FRAMES, frame)
                ok, image = cap.read()
                assert ok, (item['resourceHash'], frame)
                assert image.shape[:2] == (240, 320)
                canvas[row * 264:row * 264 + 240, col * 320:(col + 1) * 320] = image
                cv2.putText(canvas, f"{item['resourceHash']} f{frame}",
                            (col * 320 + 5, row * 264 + 257), cv2.FONT_HERSHEY_SIMPLEX, .45, (240, 240, 240), 1)
            cap.release()
            item['visualSampleFrames'] = indices
            item['contactSheetPath'] = str(out / f'contact-{page:02}.jpg')
        assert cv2.imwrite(str(out / f'contact-{page:02}.jpg'), canvas)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--contact-sheets', action='store_true')
    parser.add_argument('--annotate-reviewed-samples', action='store_true')
    args = parser.parse_args()
    result = build()
    out = ROOT / 'data/world-reconstruction' / ('neighborhood-' + time.strftime('%Y%m%dT%H%M%SZ', time.gmtime()) + '-' + uuid.uuid4().hex[:8])
    out.mkdir()
    result['scriptSHA256'] = digest(Path(__file__))
    if args.contact_sheets:
        contact_sheets(out, result)
    if args.annotate_reviewed_samples:
        annotate_reviewed_samples(result)
    (out / 'inventory.json').write_text(json.dumps(result, indent=2) + '\n')
    print(out / 'inventory.json', flush=True)
    print(json.dumps(result['counts']), flush=True)
    for node in result['nodes']:
        print(node['scene'], node['listId'], node['condition'], json.dumps(node['orientations']), flush=True)


if __name__ == '__main__':
    main()

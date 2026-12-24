#!/usr/bin/env python3
"""Read-only engine/DAT/catalog study; write only cursor-study/engine-map.json."""
import hashlib
import json
import re
import sqlite3
import struct
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
ENGINE = ROOT.parents[2] / 'scummvm/engines/neverhood'
GENERATOR = ENGINE.parents[1] / 'devtools/create_neverhood/create_neverhood.cpp'
DAT = ROOT.parents[2] / 'web/public/runtime/neverhood.dat'
CATALOG = ROOT.parents[2] / 'private-assets/catalog.sqlite'
OUT = ROOT / 'data/cursor-study/engine-map.json'
HEX = r'0x[0-9a-fA-F]+'


def hx(value):
    return f'{value:08x}'


def digest(data):
    return hashlib.sha256(data).hexdigest()


class Reader:
    def __init__(self, data):
        self.data, self.pos = data, 0

    def take(self, fmt):
        fmt = '<' + fmt
        result = struct.unpack_from(fmt, self.data, self.pos)
        self.pos += struct.calcsize(fmt)
        return result[0] if len(result) == 1 else result


def parse_dat(data):
    r = Reader(data)
    magic, version = r.take('II')
    sections, offsets, counts = {}, {}, {}
    for name in ('messages', 'rects', 'hitRects', 'navigation', 'hall', 'tracks'):
        offsets[name] = r.pos
        count = r.take('I')
        counts[name] = count
        records = []
        for _ in range(count):
            offset = r.pos
            identity = hx(r.take('I'))
            record = {'id': identity, 'datOffset': offset}
            if name in ('messages', 'rects', 'hitRects', 'navigation'):
                items = []
                for index in range(r.take('I')):
                    item = {'index': index, 'datOffset': r.pos}
                    if name == 'messages':
                        number, value = r.take('HI')
                        item.update(messageNum=f'{number:04x}', messageValue=hx(value))
                    elif name == 'hitRects':
                        values = r.take('hhhhH')
                        item.update(rect=list(values[:4]), type=values[4])
                    elif name == 'rects':
                        item['rect'] = list(r.take('hhhh'))
                        item['subRects'] = []
                        for subindex in range(r.take('I')):
                            rect = list(r.take('hhhh'))
                            item['subRects'].append({'index': subindex, 'rect': rect,
                                                     'messageListId': hx(r.take('I'))})
                    else:
                        fields = ('fileHash', 'leftSmackerFileHash', 'rightSmackerFileHash',
                                  'middleSmackerFileHash')
                        item.update(zip(fields, map(hx, r.take('IIII'))))
                        item['interactive'], item['middleFlag'] = r.take('BB')
                        item['mouseCursorFileHash'] = hx(r.take('I'))
                    items.append(item)
                record['items'] = items
            elif name == 'hall':
                record['fields'] = list(r.take('IIIIBB'))
            else:
                fields = ('bgFilename', 'bgShadowFilename', 'dataResourceFilename',
                          'trackPointsName', 'rectListName', 'exPaletteFilename2',
                          'exPaletteFilename1', 'mouseCursorFilename')
                record.update(zip(fields, map(hx, r.take('IIIIIIII'))))
                record['which1'], record['which2'] = r.take('hh')
            records.append(record)
        sections[name] = records
    assert r.pos == len(data), (r.pos, len(data))
    assert version == 0, version
    return sections, {'magic': hx(magic), 'version': version, 'bytes': len(data),
                      'consumedBytes': r.pos, 'counts': counts, 'sectionOffsets': offsets,
                      'sha256': digest(data)}


def mask_cpp(text):
    # Preserve offsets and newlines while excluding comments and string literals.
    return re.sub(r'//[^\n]*|/\*[\s\S]*?\*/|"(?:\\.|[^"\\])*"',
                  lambda m: ''.join('\n' if c == '\n' else ' ' for c in m[0]), text)


def calls(code, names):
    for match in re.finditer(r'\b(' + '|'.join(names) + r')\s*\(', code):
        start = match.end()
        depth, args, mark = 1, [], start
        for pos in range(start, len(code)):
            char = code[pos]
            if char in '([':
                depth += 1
            elif char in ')]':
                depth -= 1
            if (char == ',' and depth == 1) or depth == 0:
                args.append(code[mark:pos].strip())
                mark = pos + 1
            if depth == 0:
                yield match, args
                break


def main():
    sections, dat_meta = parse_dat(DAT.read_bytes())
    manifest = json.loads((OUT.parent / 'manifest.json').read_text())
    sheets = {hx(s['requested_hash']): s for s in manifest['sheets']}
    directories = sorted(p.name for p in (OUT.parent / 'sheets').iterdir() if p.is_dir())
    assert sorted(sheets) == directories
    sources = {}
    for path in sorted(ENGINE.rglob('*')):
        if path.suffix in ('.cpp', '.h'):
            text = path.read_text()
            sources[str(path.relative_to(ENGINE))] = (text, mask_cpp(text))
    evidence_files = {str(ENGINE / name): digest(text.encode())
                      for name, (text, _) in sources.items()}
    evidence_files[str(GENERATOR)] = digest(GENERATOR.read_bytes())

    def evidence(name, pos):
        text, code = sources[name]
        functions = list(re.finditer(r'(?m)^[\w:*&<> ]*\b(\w+::~?\w+)\s*\(', code[:pos]))
        function = functions[-1][1] if functions else None
        line = text.count('\n', 0, pos) + 1
        lines = text.splitlines()
        cases = list(re.finditer(r'(?m)^\s*case\s+([^:\n]+):',
                                 code[functions[-1].start() if functions else 0:pos]))
        return {'file': name, 'line': line, 'function': function,
                'nearestPrecedingCase': cases[-1][1] if cases else None,
                'source': lines[line - 1].strip(),
                'context': '\n'.join(lines[max(0, line - 4):line + 2])}

    arrays = {}
    for name, (_, code) in sources.items():
        for match in re.finditer(r'\b(\w+)\s*\[\s*\]\s*=\s*\{([^}]+)\}', code):
            tokens = [x.strip() for x in match[2].split(',') if x.strip()]
            if all(re.fullmatch(r'0x[\da-fA-F]+|\d+', x) for x in tokens):
                arrays[(name, match[1])] = {'values': [int(x, 0) for x in tokens],
                                           'evidence': evidence(name, match.start())}

    call_records, nav_callers, track_callers, references = [], [], [], {}
    names = ('insertScreenMouse', 'insertPuzzleMouse', 'insertNavigationMouse',
             'changeMouseCursor', 'createStaticScene', 'StaticScene',
             'createNavigationScene', 'getTrackInfo', 'getNavigationList',
             'statueCloseup', 'GameStateMenu', 'createScene2703', 'createScene2704')
    for name, (text, code) in sources.items():
        for match in re.finditer(HEX, code):
            key = hx(int(match[0], 16))
            if key in sheets:
                references.setdefault(key, []).append(evidence(name, match.start()))
        for match, args in calls(code, names):
            ev = evidence(name, match.start())
            # Definitions/declarations have typed first parameters, not expressions.
            if not args or re.match(r'(?:uint32|NeverhoodEngine|int)\b', args[0]):
                continue
            if match[1] == 'statueCloseup' and args[0] == 'backgroundFileHash':
                continue  # Macro definition, not an invocation.
            record = {'api': match[1], 'arguments': args, 'evidence': ev}
            if match[1] in ('createNavigationScene', 'getNavigationList'):
                record['ids'] = [hx(int(x, 16)) for x in re.findall(HEX, args[0])]
                if len(args) > 2:
                    record['typesOverride'] = arrays.get((name, args[2]))
                nav_callers.append(record)
                continue
            if match[1] in ('getTrackInfo', 'createScene2703', 'createScene2704'):
                arg = args[0 if match[1] == 'getTrackInfo' else 1]
                record['ids'] = [hx(int(x, 16)) for x in re.findall(HEX, arg)]
                track_callers.append(record)
                continue
            if match[1] in ('createStaticScene', 'StaticScene', 'statueCloseup'):
                cursor_index = 3 if match[1] == 'StaticScene' else 1
            elif match[1] == 'GameStateMenu':
                cursor_index = 7
            else:
                cursor_index = 0
            if len(args) <= cursor_index:
                continue
            expression = args[cursor_index]
            record['cursorExpression'] = expression
            hashes = []
            if re.fullmatch(HEX, expression):
                hashes = [hx(int(expression, 16))]
                record['resolution'] = 'literal'
            else:
                array = re.match(r'(\w+)\[', expression)
                binding = arrays.get((name, array[1])) if array else None
                if binding:
                    hashes = [hx(x) for x in binding['values']]
                    record.update(resolution='array-all-entries', array=binding)
                else:
                    record['resolution'] = 'unresolved-dynamic-expression'
            record['cursorHashes'] = hashes
            record['mode'] = {'insertScreenMouse': 'S', 'insertPuzzleMouse': 'P',
                              'insertNavigationMouse': 'N', 'createStaticScene': 'P',
                              'StaticScene': 'P', 'statueCloseup': 'P',
                              'GameStateMenu': 'S'}.get(match[1], 'preserve-existing-mode')
            if match[1] in ('createStaticScene', 'StaticScene', 'statueCloseup', 'GameStateMenu'):
                bg_index = {'StaticScene': 2, 'GameStateMenu': 5}.get(match[1], 0)
                bg = args[bg_index]
                record['paletteContext'] = {'kind': 'StaticScene background palette',
                                            'expression': bg, 'evidence': 'scene.cpp:610-617'}
                if match[1] == 'statueCloseup':
                    record['wrapperEvidence'] = 'modules/module2800.cpp:62-64'
                if match[1] == 'GameStateMenu':
                    record['paletteContext'].update(kind='GameStateMenu background palette',
                                                    evidence='menumodule.cpp:982-984')
                    record['mouseRectExpression'] = args[8]
                    record['activationCondition'] = 'originalsaveload enabled (menumodule.cpp:959-975)'
            else:
                function = ev['function']
                prefix = function.split('::')[0] if function else None
                palettes = []
                for pm, pa in calls(code, ('setPalette',)):
                    pe = evidence(name, pm.start())
                    if prefix and pe['function'] and pe['function'].split('::')[0] == prefix:
                        palettes.append({'expression': pa[0], 'evidence': pe})
                record['paletteContext'] = {
                    'kind': 'lexical same-class setPalette candidates; not control-flow resolved',
                    'candidates': palettes,
                    'unresolved': 'Branch selection, palette patches/fades and inherited state not evaluated'}
                cursor_array = re.fullmatch(r'(\w+)\[([^]]+)\]', expression)
                if cursor_array and record['resolution'] == 'array-all-entries':
                    for palette in palettes:
                        palette_array = re.fullmatch(r'(\w+)\[([^]]+)\]', palette['expression'])
                        if palette_array and palette_array[2] == cursor_array[2]:
                            binding = arrays.get((name, palette_array[1]))
                            if binding:
                                record['paletteContext']['sameIndexArrayBindings'] = [
                                    {'index': index, 'cursorHash': hx(cursor), 'basePalette': hx(base)}
                                    for index, (cursor, base) in enumerate(zip(
                                        record['array']['values'], binding['values'], strict=True))]
                                record['paletteContext']['arrayEvidence'] = binding['evidence']
            call_records.append(record)
        # Mouse resource replacement bypassing the Scene wrapper.
        for match in re.finditer(r'_mouseCursor\s*->\s*load\s*\(\s*(' + HEX + r')\s*\)', code):
            call_records.append({'api': '_mouseCursor->load', 'cursorExpression': match[1],
                                 'cursorHashes': [hx(int(match[1], 16))], 'resolution': 'literal',
                                 'mode': 'preserve-existing-mode', 'evidence': evidence(name, match.start())})

    navigation = sections['navigation']
    for record in navigation:
        record['sourceCallers'] = [c for c in nav_callers if record['id'] in c['ids']]
        for item in record['items']:
            item['effectiveCursorHash'] = (item['mouseCursorFileHash']
                                           if item['mouseCursorFileHash'] != '00000000' else '63a40028')
            item['mode'] = 'N'
            default = 0 if item['middleSmackerFileHash'] != '00000000' or item['middleFlag'] else 1
            item['defaultAreaType'] = default
            item['areaTypeContexts'] = []
            for caller in record['sourceCallers']:
                override = caller.get('typesOverride')
                area = override['values'][item['index']] if override else default
                item['areaTypeContexts'].append({'areaType': area, 'evidence': caller['evidence'],
                                                'overrideEvidence': override['evidence'] if override else None})
            item['paletteContext'] = {'kind': 'active Smacker video palette',
                                      'videoHash': item['fileHash'],
                                      'evidence': 'navigationscene.cpp:49-54,97-99',
                                      'unresolved': 'Palette bytes/frame timing not decoded'}
    tracks = sections['tracks']
    for track in tracks:
        track['sourceCallers'] = [c for c in track_callers if track['id'] in c['ids']]
        track['sourceIdReferences'] = []
        for name, (_, code) in sources.items():
            for match in re.finditer(r'0x' + track['id'] + r'\b', code, re.I):
                track['sourceIdReferences'].append(evidence(name, match.start()))
        track['mode'] = 'S when consumed by Scene2703/Scene2704'
        track['cursorFieldStatus'] = ('zero; not assumed to request a resource'
                                      if track['mouseCursorFilename'] == '00000000' else 'nonzero resource hash')
        track['paletteContext'] = {'base': track['bgFilename'],
                                  'exPaletteFilename1': track['exPaletteFilename1'],
                                  'exPaletteFilename2': track['exPaletteFilename2'],
                                  'evidence': 'modules/module2700.cpp:818-823,934-946',
                                  'unresolved': 'Consumer/entry-state selection and dynamic palette patches; Scene2703 uses named shade/black palettes'}

    db = sqlite3.connect(CATALOG.as_uri() + '?mode=ro', uri=True)
    db.execute('PRAGMA query_only=ON')
    db.row_factory = sqlite3.Row
    catalog_rows = [dict(row) for row in db.execute('SELECT * FROM resources')]
    aliases = [dict(row) for row in db.execute('SELECT * FROM aliases')]
    palette_rows = [dict(row) for row in db.execute('SELECT * FROM palettes')]
    db.close()
    resources = {}
    for key, sheet in sorted(sheets.items()):
        direct = [i for i, c in enumerate(call_records) if key in c.get('cursorHashes', [])]
        nav = [{'listId': n['id'], 'index': i['index'], 'sourceHash': i['mouseCursorFileHash']}
               for n in navigation for i in n['items'] if i['effectiveCursorHash'] == key]
        track_refs = [t['id'] for t in tracks if t['mouseCursorFilename'] == key]
        resources[key] = {'directCallIndices': direct, 'navigation': nav, 'tracks': track_refs,
                          'sourceHashReferences': references.get(key, []),
                          'usageStatus': 'mapped' if direct or nav or track_refs else 'unresolved',
                          'catalog': [r for r in catalog_rows if r.get('hash') == int(key, 16)],
                          'resolvedHash': hx(sheet['resolved_hash']),
                          'indexedBlob': sheet['indexed_blob']}

    focus = {
        '6520a400': {'scene': 'Scene1001', 'mode': 'S', 'basePalette': '4086520e',
                     'evidence': 'modules/module1000.cpp:134-137'},
        '41108c00': {'scene': 'Module1000 sceneNum=2 / StaticScene', 'mode': 'P',
                     'thresholds': [20, 620], 'basePalette': 'c084110c',
                     'evidence': ['modules/module1000.cpp:64-67', 'scene.cpp:610-617']},
        '23303124': {'scene': 'Scene1002', 'mode': 'S', 'basePalette': '12c23307',
                     'evidence': 'modules/module1000.cpp:246-248,308'}}
    for binding in focus.values():
        ids = [r['id'] for r in catalog_rows if r.get('hash') == int(binding['basePalette'], 16)]
        binding['catalogPalettes'] = [p for p in palette_rows if p['resource_id'] in ids]
    focus_rects = {}
    for scene, hit, rect_ids in (('Scene1001', '004b4860', ['004b49f0', '004b4a00']),
                                 ('Scene1002', '004b4138', ['004b43a0', '004b4418'])):
        rects = [r for r in sections['rects'] if r['id'] in rect_ids]
        message_ids = {s['messageListId'] for r in rects for i in r['items'] for s in i['subRects']}
        focus_rects[scene] = {'hitRects': [r for r in sections['hitRects'] if r['id'] == hit],
                              'rectLists': rects,
                              'referencedMessageLists': [m for m in sections['messages'] if m['id'] in message_ids]}
    mapped = [k for k, v in resources.items() if v['usageStatus'] == 'mapped']
    used = {h for c in call_records for h in c.get('cursorHashes', [])}
    used.update(i['effectiveCursorHash'] for n in navigation for i in n['items'])
    used.update(t['mouseCursorFilename'] for t in tracks if t['mouseCursorFilename'] != '00000000')
    result = {'schemaVersion': 1, 'inputs': {'engine': str(ENGINE), 'dat': str(DAT),
                'catalog': str(CATALOG), 'catalogAccess': 'mode=ro; PRAGMA query_only=ON',
                'sourceBinding': manifest['sourceBinding'], 'sourceSHA256': evidence_files},
              'dat': dat_meta, 'navigation': navigation, 'tracks': tracks,
              'directCalls': call_records, 'navigationCallers': nav_callers,
              'trackCallers': track_callers, 'resources': resources, 'focus': focus,
              'focusRectangles': focus_rects, 'catalogAliases': aliases,
              'coverage': {'sheetCount': len(sheets), 'expectedSheets': 338,
                  'mappedSheetCount': len(mapped), 'mappedSheets': mapped,
                  'unresolvedSheets': sorted(set(sheets) - set(mapped)),
                  'sourceReferenceOnlySheets': sorted(k for k, v in resources.items()
                                                     if v['sourceHashReferences'] and v['usageStatus'] == 'unresolved'),
                  'cursorHashesWithoutSheet': sorted(used - set(sheets)),
                  'directCallCount': len(call_records),
                  'directUniqueCursorHashes': sorted({h for c in call_records for h in c.get('cursorHashes', [])}),
                  'directResolutionCounts': dict(Counter(c['resolution'] for c in call_records)),
                  'navigationListsWithoutSourceCallers': [n['id'] for n in navigation if not n['sourceCallers']],
                  'tracksWithoutSourceIdReferences': [t['id'] for t in tracks if not t['sourceIdReferences']],
                  'zeroCursorTrackIds': [t['id'] for t in tracks if t['mouseCursorFilename'] == '00000000'],
                  'navigationItems': sum(len(n['items']) for n in navigation),
                  'navigationUniqueSourceCursorHashes': sorted({i['mouseCursorFileHash'] for n in navigation for i in n['items']}),
                  'trackUniqueCursorHashes': sorted({t['mouseCursorFilename'] for t in tracks})},
              'semantics': {'hotspotsByRow': [[15, 5], [17, 25], [17, 30], [14, 1], [3, 7], [30, 18], [1, 18]],
                  'S': 'inclusive rectangle => row1; outside => row4; absent rectangle [-1,-1,-1,-1] (scene.cpp:221-225), so visible-screen positions select row4',
                  'P': 'x<=left => row6; x>=right => row5; otherwise row4',
                  'N': {'0/default/2': 'x<100 row6; x>540 row5; else row0',
                        '1': 'x>=320 row5; else row6',
                        '3': 'x<100 or x>540 row1; center retains previous row (initial row0)',
                        '4': 'x<100 row6; x>540 row5; else y>=150 row0; else row3',
                        '5': 'y>=240 row2; else row3'},
                  'animation': '3 columns; frameNum/2; six-tick cycle; transparent index0',
                  'navigationFallback': 'zero hash => 63a40028 (navigationscene.cpp:137-139)',
                  'generator': 'navigation original stride24 cursor+20 -> packed DAT22; track original stride36 cursor filename pointer+28 hashed -> DAT id+36 bytes',
                  'trackFilenameLimit': 'DAT stores hashes, not original filename strings'},
              'limitations': ['Static lexical analysis, not a C++ interpreter or runtime reachability proof.',
                  'nearestPrecedingCase is lexical evidence only; nested switches may differ from module scene numbers.',
                  'Same-class palette candidates are not asserted as per-call bindings. Focus and StaticScene bindings have direct evidence.',
                  'All navigation and track records are parsed even when no source caller is found.',
                  'Catalog aliases retained separately; original requested/source hashes are never silently rewritten.',
                  'Unmapped exported sheets are not classified unused; indirect wrappers, strings, variants or dead data may explain them.']}
    assert len(sheets) == 338, len(sheets)
    OUT.write_text(json.dumps(result, indent=2) + '\n')
    print(json.dumps({'output': str(OUT), 'sheets': len(sheets), 'mapped': len(mapped),
                      'unresolved': len(sheets) - len(mapped), 'directCalls': len(call_records),
                      'navigationLists': len(navigation),
                      'navigationItems': result['coverage']['navigationItems'],
                      'tracks': len(tracks), 'datConsumedBytes': dat_meta['consumedBytes']}, indent=2))


if __name__ == '__main__':
    main()

#!/usr/bin/env python3
"""Extract only the initial Module2300 actor routes and bounded native media."""
import argparse
from collections import Counter, defaultdict
import hashlib
import json
from pathlib import Path
import shutil
import subprocess
import time
from urllib.parse import quote
import uuid

from PIL import Image
from world_neighborhood import read_navigation

ROOT = Path(__file__).resolve().parents[1]
SOURCE = ROOT.parents[2]
WORLD = ROOT / 'data/world-reconstruction'
CACHE = WORLD / 'game-frames-20261024T101550Z-ce37b38c'
LISTS = ['004b67b8', '004b67e8', '004b6878', '004b68a8']
MODULE = 'scummvm/engines/neverhood/modules/module2300.cpp'
NAV = 'scummvm/engines/neverhood/navigationscene.cpp'
GAME = 'scummvm/engines/neverhood/gamemodule.cpp'


def sha(path):
    h = hashlib.sha256()
    with Path(path).open('rb') as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b''):
            h.update(block)
    return h.hexdigest()


def load(path):
    return json.loads(Path(path).read_text())


def evidence(file, start, end):
    return dict(file=file, lineStart=start, lineEnd=end)


def nid(scene, index):
    return f's{scene}-i{index}'


def destination(scene, result):
    """Full-game updateScene mapping, not navigation index arithmetic."""
    if scene == 0:
        return (nid(1, 4), 120, 125) if result == 1 else ('external-1000', 120, 125)
    if scene == 1:
        return {1: (nid(0, 0), 126, 128), 2: (nid(2, 1), 129, 132),
                3: (nid(1, 3), 133, 134), 4: (nid(3, 1), 135, 136),
                5: ('external-2400', 137, 138)}.get(result, ('external-3000', 139, 140))
    if scene == 2:
        return ('external-2200', 142, 147) if result == 1 else (nid(1, 5), 142, 147)
    if scene == 3:
        return ('external-1200', 148, 153) if result == 1 else (nid(1, 1), 148, 153)
    raise ValueError(scene)


def turn_index(rows, index, step):
    for _ in rows:
        index = (index + step) % len(rows)
        if rows[index]['interactive']:
            return index
    raise ValueError('Navigation list has no interactive destination')


def build_graph(tables):
    nodes, edges, refs = [], [], defaultdict(list)
    for scene, lid in enumerate(LISTS):
        rows = tables[lid]
        for row in rows:
            index = row['index']
            node = dict(id=nid(scene, index), scene=scene, index=index,
                        label=f'Position {scene} / view {index}', heldVideoId=row['fileHash'],
                        listId=lid, interactive=bool(row['interactive']), middleFlag=bool(row['middleFlag']),
                        cursorHash=row['cursor'], initial=(scene, index) == (0, 1),
                        positionKind='logical-view', measuredXYZ=None, sameOpticalCenter=None,
                        evidence=[evidence(MODULE, [73, 77, 85, 89][scene], [76, 84, 88, 100][scene]),
                                  evidence(NAV, 32, 56)], tableByteOffset=row['byteOffset'])
            nodes.append(node)
            for field in ('fileHash', 'left', 'right', 'middle'):
                if row[field] != '00000000':
                    refs[row[field]].append(dict(nodeId=node['id'], scene=scene, index=index,
                                                listId=lid, field=field, tableByteOffset=row['byteOffset'],
                                                interactive=row['interactive'], middleFlag=row['middleFlag']))
            for action, step, lines in [('left', -1, (159, 175)), ('right', 1, (176, 192)),
                                        ('middle', 0, (193, 205))]:
                video = row[action]
                if action == 'middle' and not row['middleFlag'] and video == '00000000':
                    continue
                exiting = action == 'middle' or video == '00000000'
                proof = [evidence(NAV, *lines)]
                if exiting:
                    target, start, end = destination(scene, index)
                    proof += [evidence(NAV, 83, 100), evidence(MODULE, start, end)]
                    if target.startswith('external'):
                        proof.append(evidence(GAME, 704, 717))
                else:
                    target = nid(scene, turn_index(rows, index, step))
                    proof.append(evidence(NAV, 87, 100))
                playable = video != '00000000' and not (action == 'middle' and row['middleFlag'])
                kind = ('walk' if playable else 'instant') if action == 'middle' else action
                edge = dict(id=f'{node["id"]}-{action}', **{'from': node['id'], 'to': target},
                            kind=kind, action='forward' if action == 'middle' else action,
                            triggerDirections=[2, 3, 4] if action == 'middle' else [0 if action == 'left' else 1],
                            videoId=video if playable else None, boundary=target.startswith('external'),
                            fromHeldVideoId=row['fileHash'], moduleResult=index if exiting else None,
                            navigationIndexAfterClick=index if exiting else int(target.split('-i')[1]),
                            leaveSceneAfter=playable and action == 'middle',
                            interactiveDuringVideo=False if playable else None,
                            middleFlag=bool(row['middleFlag']), evidence=proof,
                            motionClaim='engine actor navigation; translation and optical center unmeasured',
                            entryPoint=dict(nodeId=node['id'], heldVideoId=row['fileHash'], videoFrame=0 if playable else None),
                            exitPoint=dict(nodeId=target, videoFrame='last' if playable else None))
                edges.append(edge)
    returns = [(1000, nid(0, 1), 634, 636, 0), (2200, nid(2, 0), 701, 703, 1),
               (1200, nid(3, 0), 637, 642, 2), (2400, 'boundary-cutscene-20080a0b', 719, 721, 3),
               (3000, nid(1, 3), 792, 803, 4)]
    for module, target, start, end, which in returns:
        nodes.append(dict(id=f'external-{module}', scene=None, index=None, label=f'External Module{module}',
                          boundary=True, placeholder=True, color='#808080', heldVideoId=None,
                          positionKind='external-placeholder', measuredXYZ=None))
        edges.append(dict(id=f'return-{module}', **{'from': f'external-{module}', 'to': target},
                          kind='boundary', action='module-return', videoId=None, boundary=True,
                          condition='Module1200 result != 1' if module == 1200 else
                          'Module3000 result not in {1,3,4}' if module == 3000 else 'module completes',
                          moduleEntryWhich=which, evidence=[evidence(GAME, start, end), evidence(MODULE, 50, 61)],
                          scopeNote='External gameplay omitted; return route only, not an immediate traversable reversal'))
    nodes.append(dict(id='boundary-cutscene-20080a0b', scene=4, index=None,
                      label='Excluded dynamic cutscene 20080a0b', heldVideoId=None, boundary=True,
                      placeholder=True, color='#808080', excludedVideoId='20080a0b', positionKind='dynamic-placeholder'))
    edges.append(dict(id='cutscene-complete', **{'from': 'boundary-cutscene-20080a0b', 'to': nid(1, 2)},
                      kind='boundary', action='cutscene-complete', videoId=None, boundary=True,
                      evidence=[evidence(MODULE, 102, 106), evidence(MODULE, 154, 157)]))
    by_id = {node['id']: node for node in nodes}
    for edge in edges:
        edge['toHeldVideoId'] = by_id[edge['to']].get('heldVideoId')
        if 'exitPoint' in edge:
            edge['exitPoint']['heldVideoId'] = edge['toHeldVideoId']
    return dict(version=1, private=True,
                scope=dict(module=2300, scenes=[0, 1, 2, 3], listIds=LISTS,
                           state={'V_WALL_BROKEN': 0, 'isDemo': False}, excluded=['004b68f0', '20080a0b'],
                           evidence=[evidence(MODULE, 89, 105)]), initialNode=nid(0, 1),
                initialEvidence=[evidence('scummvm/engines/neverhood/modules/module1000.cpp', 59, 62),
                                 evidence('scummvm/engines/neverhood/modules/module1000.cpp', 96, 98),
                                 evidence(GAME, 634, 636), evidence(MODULE, 50, 61)],
                coordinateContract=dict(graph='logical actor routes, NOT XYZ or optical-center equivalence',
                                        anchors='native decoder RGB pixels; x right, y down; zero-based frame indices',
                                        timing='per-frame cached packet PTS; do not assume 15 FPS',
                                        previews='lossy UI only; native PNGs are anchor truth'),
                nodes=nodes, edges=edges), refs


def package(output, graph, refs):
    for name in ('media', 'thumbs', 'frames', 'contacts'):
        (output / name).mkdir()
    prefix = '/' + quote(output.name) + '/'
    url = lambda path: prefix + quote(path, safe='/')
    locations = ROOT / 'data/locations'
    exports = load(locations / 'manifest.json')['videos']
    by_resource = {h: record for record in exports for h in record['source']['resourceHashes']}
    queue = [json.loads(line) for line in (CACHE / 'ready-queue.jsonl').open()]
    selected = {h: entry for entry in queue for h in entry['resourceHashes'] if h in refs}
    if set(selected) != set(refs) or len(refs) != 47:
        raise ValueError('Expected exact 47-resource coverage in cache')
    images = {r['content_key']: r for r in map(json.loads, (CACHE / 'image-cache.jsonl').open())}
    videos = []
    for h in sorted(refs):
        entry = selected[h]
        report = load(entry['report'])
        source = Path(report['sourcePath'])
        if sha(source) != report['source_sha256_before']:
            raise ValueError(f'Source hash mismatch: {h}')
        full = report['frames']
        chosen = {s['frame'] for s in entry['samples']}
        # Preserve every original cache sample, adding only two native frames for 6-sample movies.
        while len(chosen) < min(8, len(full)):
            gaps = sorted(chosen)
            a, b = max(zip(gaps, gaps[1:]), key=lambda pair: pair[1] - pair[0])
            chosen.add((a + b) // 2)
        missing = [i for i in sorted(chosen) if full[i]['content_key'] not in images]
        if missing:
            select = '+'.join(f'eq(n\\,{i})' for i in missing)
            subprocess.run(['ffmpeg', '-v', 'error', '-threads', '2', '-i', str(source), '-an',
                            '-vf', 'select=' + select, '-fps_mode', 'vfr', '-threads', '2',
                            str(output / 'frames' / (h + '-extra-%02d.png'))], check=True)
        frames = []
        for i in sorted(chosen):
            info = full[i]
            cached = images.get(info['content_key'])
            path = Path(cached['path']) if cached else output / 'frames' / f'{h}-extra-{missing.index(i)+1:02d}.png'
            with Image.open(path) as image:
                rgb = image.convert('RGB')
                digest = hashlib.sha256(rgb.tobytes()).hexdigest()
                if list(rgb.size) != report['native_wh'] or digest != info['rgb_sha256']:
                    raise ValueError(f'Native RGB mismatch {h}:{i}')
            if cached and sha(path) != cached['png_sha256']:
                raise ValueError('Cache PNG hash mismatch')
            relative = f'frames/{h}-{i:05d}.png'
            dest = output / relative
            if cached:
                shutil.copyfile(path, dest)
            else:
                path.rename(dest)
            frames.append(dict(frame=i, path=relative, pngUrl=url(relative), pngSHA256=sha(dest),
                               rgbSHA256=digest, contentKey=info['content_key'],
                               sourceClipTime=float(info['pts_time']), ptsSource=info['pts_source'],
                               cachePath=str(path) if cached else None, native=True))
        thumbnail = f'thumbs/{h}.png'
        shutil.copyfile(output / frames[0]['path'], output / thumbnail)
        w, height = report['native_wh']
        contact = Image.new('RGB', (w * 4, height * 2), '#202020')
        for j, frame in enumerate(frames):
            with Image.open(output / frame['path']) as image:
                contact.paste(image.convert('RGB'), ((j % 4) * w, (j // 4) * height))
        contact.save(output / 'contacts' / f'{h}.png')
        held = all(ref['field'] == 'fileHash' for ref in refs[h])
        media = None
        provenance = None
        if not held:
            record = by_resource[h]
            preview = locations / record['directory'] / 'preview.mp4'
            if record['source']['sha256'] != report['source_sha256_before']:
                raise ValueError('Preview original-source binding mismatch')
            metadata = next(m for m in record['outputs'] if m['path'] == 'preview.mp4')
            if sha(preview) != metadata['sha256']:
                raise ValueError('Preview hash mismatch')
            media = f'media/{h}.mp4'
            shutil.copyfile(preview, output / media)
            provenance = dict(path=str(preview), sha256=metadata['sha256'], copiedByteIdentical=True,
                              masterManifest=str(locations / 'manifest.json'), directory=record['directory'],
                              purpose='lossy UI playback only, not native anchor pixels')
        video = dict(id=h, sourceSHA256=report['source_sha256_before'], sourcePath=str(source),
                     aliasFilenames=[str(source), *([str(locations / by_resource[h]['directory'])] if h in by_resource else [])],
                     resourceAliases=entry['resourceHashes'], nativeWidth=w, nativeHeight=height,
                     frameCount=report['actual_frame_count'], fps=report['probe']['r_frame_rate'],
                     probe=report['probe'], mediaUrl=url(media) if media else None,
                     mediaProvenance=provenance, thumbnailUrl=url(thumbnail), contactUrl=url(f'contacts/{h}.png'),
                     frames=frames, fullFrameIndex=[dict(frame=f['frame'], sourceClipTime=float(f['pts_time']),
                                                       rgbSHA256=f['rgb_sha256'], contentKey=f['content_key']) for f in full],
                     refs=refs[h], role='held-still' if held and len(full) == 3 else 'held' if held else 'navigation-movie',
                     heldUniqueDecodedFrames=report.get('held_unique_decoded_frames'),
                     cacheReport=entry['report'], cacheReportSHA256=sha(entry['report']),
                     sourceVerifiedAfter=sha(source) == report['source_sha256_before'])
        videos.append(video)
    graph['videos'] = videos
    lookup = {v['id']: v for v in videos}
    for node in graph['nodes']:
        node['thumbnailUrl'] = lookup[node['heldVideoId']]['thumbnailUrl'] if node.get('heldVideoId') else None
    for edge in graph['edges']:
        if edge.get('videoId'):
            video = lookup[edge['videoId']]
            edge['exitPoint']['videoFrame'] = video['frameCount'] - 1
            edge['entryPoint']['sourceClipTime'] = video['fullFrameIndex'][0]['sourceClipTime']
            edge['exitPoint']['sourceClipTime'] = video['fullFrameIndex'][-1]['sourceClipTime']
    graph['counts'] = dict(resources=len(videos), logicalViews=sum(not n.get('boundary') for n in graph['nodes']),
                           placeholders=sum(bool(n.get('boundary')) for n in graph['nodes']),
                           edgeKinds=dict(Counter(e['kind'] for e in graph['edges'])),
                           nativePNGs=sum(len(v['frames']) for v in videos),
                           mediaClips=sum(bool(v['mediaUrl']) for v in videos))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.parse_args()
    # Policy must precede all source-code reads, including evidence snapshots.
    (SOURCE / 'scummvm/AI-GUIDELINES.md').read_text()
    table_path = SOURCE / 'web/public/runtime/neverhood.dat'
    tables = read_navigation(table_path)
    graph, refs = build_graph(tables)
    inputs = [SOURCE / p for p in (MODULE, NAV, GAME, 'scummvm/engines/neverhood/modules/module1000.cpp')]
    inputs += [table_path, CACHE / 'ready-queue.jsonl', CACHE / 'image-cache.jsonl', ROOT / 'data/locations/manifest.json']
    graph['sources'] = [dict(path=str(p), sha256=sha(p)) for p in inputs]
    graph['sourceExcerpts'] = {p: (SOURCE / p).read_text().splitlines() for p in (MODULE, NAV, GAME)}
    output = WORLD / ('opening-routes-' + time.strftime('%Y%m%dT%H%M%SZ', time.gmtime()) + '-' + uuid.uuid4().hex[:8])
    output.mkdir(mode=0o700)
    package(output, graph, refs)
    if any(sha(s['path']) != s['sha256'] for s in graph['sources']):
        raise ValueError('Input modified during extraction')
    graph['inputsUnchanged'] = True
    (output / 'graph.json').write_text(json.dumps(graph, indent=2, allow_nan=False) + '\n')
    print(json.dumps(dict(output=str(output), graphUrl='/' + output.name + '/graph.json', counts=graph['counts']), indent=2))


if __name__ == '__main__':
    main()

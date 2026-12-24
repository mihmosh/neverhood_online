#!/usr/bin/env python3
"""Package existing Scene1002 predictions for the read-only runtime adapter; no inference."""
import argparse
import hashlib
import json
from pathlib import Path
import shutil
import sqlite3
import zlib

import numpy as np
from PIL import Image

from export_sprite_set import load_blob
from room_pack import raster, save
from room2_sprites import BASE, ROOT, SOURCE, digest

PACK = ROOT / 'data/room2-hd/pack-v1'
INDEX = ROOT / 'data/room2-hd/runtime-map-v1.json'


def plan():
    manifest_file = BASE / 'manifest.json'
    source = json.loads(manifest_file.read_text())
    run = json.loads((BASE / 'run.json').read_text())
    if run['status'] != 'complete' or run['sourceManifestSHA256'] != digest(manifest_file):
        raise ValueError('The complete prediction set must match its frozen source manifest')
    jobs = {job['id']: job for job in source['jobs']}
    entries, following = {}, {}
    with sqlite3.connect(f'file:{SOURCE / "catalog.sqlite"}?mode=ro', uri=True) as db:
        db.row_factory = sqlite3.Row
        palette, _ = load_blob(db, SOURCE, source['paletteSHA256'])
        palette_crc = f'{zlib.crc32(palette):08x}'
        for case in source['cases']:
            sequences = {flip: [] for flip in case['flips']}
            for frame in case['frames']:
                job = jobs[frame['job']]
                indexed, _ = load_blob(db, SOURCE, frame['sourceIndexedSHA256'])
                pixels = np.frombuffer(indexed, np.uint8).copy()
                if case['remove64']:
                    pixels[pixels == 64] = 0
                if hashlib.sha256(pixels.tobytes()).hexdigest() != frame['derivedIndexedSHA256']:
                    raise ValueError('Source replacement policy changed')
                for variant in frame['rasterVariants']:
                    flip = variant['flipX']
                    image = raster(pixels.tobytes(), *job['size'], case['capacity'], flip)
                    source_sha = hashlib.sha256(image.tobytes()).hexdigest()
                    if source_sha != variant['indexedSHA256']:
                        raise ValueError('Source allocation/flip differs from audited preparation')
                    width, height = image.shape[1], image.shape[0]
                    key = f'{width}x{height}-{width}-{zlib.crc32(image.tobytes()):08x}-p{palette_crc}-0'
                    previous = entries.get(key)
                    if previous and previous['sourceSHA256'] != source_sha:
                        raise ValueError('Runtime CRC collision')
                    resources = set(previous.get('sourceResources', [previous['resource']])) if previous else set()
                    resources.add(case['resource'])
                    entry = {'key': key, 'kind': 'layer' if case['actor']=='static' else 'sprite',
                        'resource': case['resource'], 'frameId': frame['frameId'], 'sourceSHA256': source_sha,
                        'width': width*4, 'height': height*4, 'scale': 4,
                        'file': 'images/' + hashlib.sha256(key.encode()).hexdigest() + '.png',
                        'job': frame['job'], 'flipX': flip, 'nativeSize': job['size'], 'case': case['id'], 'frame': frame['index']}
                    if len(resources)>1:
                        entry['sourceResources'] = sorted(resources)
                    if job['size'] != [width,height]:
                        entry['crop'] = {'x':0,'y':0,'width':job['size'][0]*4,'height':job['size'][1]*4}
                    entries[key] = entry
                    sequences[flip].append(key)
            if case['actor'] != 'static':
                for sequence in sequences.values():
                    for index, key in enumerate(sequence):
                        hints = following.setdefault(key, [])
                        for next_key in sequence[index+1:index+3]:
                            if next_key != key and next_key not in hints:
                                hints.append(next_key)
        for key, entry in entries.items():
            if 0 < len(following.get(key, [])) <= 4:
                entry['nextKeys'] = following[key]
        background = db.execute('SELECT * FROM decodedframes WHERE requested_hash=?', (0x12c23307,)).fetchone()
        indexed, _ = load_blob(db, SOURCE, background['indexed_blob'])
        if [background['width'], background['height']] != [640,480]:
            raise ValueError('Unexpected room-two background dimensions')
        background_key = f'640x480-640-{zlib.crc32(indexed):08x}-p{palette_crc}-opaque'
        binding = db.execute("SELECT value FROM catalogmeta WHERE key='source-binding'").fetchone()[0]
    runtime_sha = digest(ROOT.parents[2] / 'web/public/runtime/scummvm.wasm')
    prepared = {'version':1,'private':True,'room':'Scene1002','scale':4,'runtimeSHA256':runtime_sha,
                'sourceBinding':binding,'sourceManifestSHA256':digest(manifest_file),'paletteCRC32':palette_crc,
                'backgroundKey':background_key,'entries':list(entries.values())}
    save(INDEX, prepared)
    print(json.dumps({'runtimeMap':str(INDEX),'entries':len(entries),'backgroundKey':background_key,
                      'compactDescriptorEstimateBytes':len(json.dumps(prepared,separators=(',',':')).encode())},indent=2))


def build():
    plan = json.loads(INDEX.read_text())
    if plan['sourceManifestSHA256'] != digest(BASE / 'manifest.json'):
        raise ValueError('Source manifest changed')
    PACK.mkdir(mode=0o700, exist_ok=True)
    (PACK / 'images').mkdir(exist_ok=True)
    (PACK / 'backgrounds').mkdir(exist_ok=True)
    manifest = {key:plan[key] for key in ['version','private','room','scale','runtimeSHA256','sourceBinding']}
    manifest['entries'] = []
    image_cache = {}
    for index, raw in enumerate(plan['entries']):
        source = BASE / 'neural' / (raw['job']+'.png')
        origin = json.loads((BASE / 'origins' / (raw['job']+'.json')).read_text())
        if digest(source) != origin['outputSHA256']:
            raise ValueError('Prediction hash changed')
        if raw['job'] not in image_cache:
            image_cache.clear()
            image_cache[raw['job']] = Image.open(source).convert('RGBA')
        image = image_cache[raw['job']]
        if list(image.size) != [v*4 for v in raw['nativeSize']]:
            raise ValueError('Prediction dimensions changed')
        if raw['flipX']:
            image = image.transpose(Image.Transpose.FLIP_LEFT_RIGHT)
        destination = PACK / raw['file']
        if not destination.exists():
            canvas = Image.new('RGBA',(raw['width'],raw['height']))
            canvas.paste(image,(0,0))
            temporary = destination.with_suffix('.tmp.png')
            canvas.save(temporary); temporary.replace(destination)
        entry = {key:raw[key] for key in ['key','kind','resource','frameId','sourceSHA256','width','height','scale','file']}
        for key in ['crop','sourceResources','nextKeys']:
            if key in raw: entry[key]=raw[key]
        entry['sha256']=digest(destination)
        manifest['entries'].append(entry)
        if index%100==0:print(f'Runtime PNGs {index+1}/{len(plan["entries"])}',flush=True)
    background = json.loads((BASE / 'backgrounds.json').read_text())['gemini']
    source = BASE / background['file']
    if digest(source) != background['sha256']:
        raise ValueError('Background changed')
    shutil.copyfile(source,PACK / 'backgrounds/gemini.png')
    manifest['backgrounds']=[{'id':'gemini','label':'Gemini remaster','key':plan['backgroundKey'],
                             'file':'backgrounds/gemini.png','sha256':background['sha256'],
                             'width':2560,'height':1920,'scale':4}]
    manifest['coverage']={'complete':True,'preparedResources':69,'expectedRasterEntries':len(plan['entries']),
                          'readyRasterEntries':len(plan['entries']),
                          'note':'Experimental frame-wise candidates for manual testing; native cursor and unknown states fall back.'}
    bytes_out=(json.dumps(manifest,separators=(',',':'))+'\n').encode()
    if len(manifest['entries'])>8192 or len(bytes_out)>4*1024**2:
        raise ValueError(f'Pack exceeds current bounded loader: {len(manifest["entries"])} entries, {len(bytes_out)} bytes')
    temporary=PACK / 'room-pack.json.tmp';temporary.write_bytes(bytes_out);temporary.replace(PACK / 'room-pack.json')
    print(json.dumps({'pack':str(PACK),'entries':len(manifest['entries']),'manifestBytes':len(bytes_out),
                      'encodedPNGBytes':sum((PACK/e['file']).stat().st_size for e in manifest['entries'])},indent=2))


def verify():
    planned=json.loads(INDEX.read_text());manifest=json.loads((PACK/'room-pack.json').read_text())
    originals={entry['key']:entry for entry in planned['entries']}
    assert len(manifest['entries'])==len(originals)
    assert manifest['room']=='Scene1002' and manifest['runtimeSHA256']==digest(ROOT.parents[2] / 'web/public/runtime/scummvm.wasm')
    for entry in manifest['entries']:
        expected=originals[entry['key']]
        file=(PACK/entry['file']).resolve()
        assert file.is_relative_to(PACK.resolve()) and digest(file)==entry['sha256']
        with Image.open(BASE/'neural'/(expected['job']+'.png')) as image:
            image=image.convert('RGBA')
            if expected['flipX']:image=image.transpose(Image.Transpose.FLIP_LEFT_RIGHT)
            canvas=Image.new('RGBA',(entry['width'],entry['height']));canvas.paste(image,(0,0))
        with Image.open(file) as image:
            assert image.mode=='RGBA' and image.tobytes()==canvas.tobytes()
        assert entry['sourceSHA256']==expected['sourceSHA256']
    for entry in manifest['backgrounds']:
        assert digest(PACK/entry['file'])==entry['sha256']
        with Image.open(PACK/entry['file']) as image:assert image.size==(2560,1920)
    result={'room':'Scene1002','verifiedRuntimeEntries':len(originals),'verifiedBackgrounds':len(manifest['backgrounds']),
            'sourceManifestSHA256':planned['sourceManifestSHA256']}
    save(ROOT/'data/room2-hd/runtime-verification.json',result);print(json.dumps(result,indent=2))


if __name__=='__main__':
    parser=argparse.ArgumentParser();action=parser.add_mutually_exclusive_group(required=True)
    action.add_argument('--plan',action='store_true');action.add_argument('--build',action='store_true');action.add_argument('--verify',action='store_true')
    args=parser.parse_args()
    if args.plan:plan()
    elif args.build:build()
    else:verify()

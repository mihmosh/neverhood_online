#!/usr/bin/env python3
"""Prepare scene-bound first-room replacements without changing the game engine."""
import argparse
import hashlib
import json
from pathlib import Path
import sqlite3
import time
import zlib

import numpy as np
from PIL import Image
import torch

from animation_benchmark import get_model, neural_frame
from export_sprite_set import load_blob
from neural_sprite import infer

ROOT = Path(__file__).resolve().parents[1]
REPO = ROOT.parents[2]
BASE = ROOT / 'data/room1-hd'
WORK = BASE / 'work-v1'
PACK = BASE / 'pack-v1'
KLAYMEN = ['5a38c110', '5420e254', '5900c41e', '527ac970', '00648953',
           '242c0198', '1a249001', '5c48c506', 'f234ee31', 'f135cc21', '8604a152',
           'a246a132', '08b28116', '5c7080d4', '9a7020b8', 'd820a114', '9b250ad2',
           '98f88391', '1c02b03d', '5b20c814', 'd122c137', '543cd054', '40a0c034', '5120e137']
RESOURCES = [
    ('4086520e', 'background', [640, 480], [False]),
    ('2080a3a8', 'layer', [9, 262], [False]),
    ('809861a6', 'layer', [25, 31], [False]),
    ('89c03848', 'layer', [32, 64], [False]),
    ('15288120', 'layer', [24, 24], [False]),
    ('8c066150', 'layer', [64, 127], [False]),
    ('624c0498', 'sprite', [137, 242], [False]),
    ('022c90d4', 'sprite', [177, 192], [False]),
    ('c68c2299', 'sprite', [66, 129], [False]),
    ('04a98c36', 'sprite', [71, 73], [True]),
] + [(r, 'sprite', [320, 200], [False, True]) for r in KLAYMEN]


def sha(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def save(path, value):
    temporary = path.with_suffix(path.suffix + '.tmp')
    temporary.write_text(json.dumps(value, indent=2) + '\n')
    temporary.replace(path)


def raster(indices, width, height, capacity, flip):
    pitch = (capacity[0] + 3) & ~3
    if width > pitch or height > capacity[1]:
        raise ValueError(f'Frame {width}x{height} exceeds aligned engine allocation {pitch}x{capacity[1]}')
    out = np.zeros((capacity[1], pitch), np.uint8)
    array = np.frombuffer(indices, np.uint8).reshape(height, width)
    out[:height, :width] = array[:, ::-1] if flip else array
    return out


def prepare():
    if (WORK / 'manifest.json').exists():
        raise FileExistsError('Source manifest already prepared; preserve it')
    WORK.mkdir(parents=True, exist_ok=True, mode=0o700)
    PACK.mkdir(exist_ok=True, mode=0o700)
    (WORK / 'inputs').mkdir(exist_ok=True)
    (WORK / 'cache').mkdir(exist_ok=True)
    (PACK / 'images').mkdir(exist_ok=True)
    (PACK / 'backgrounds').mkdir(exist_ok=True)
    asset_root = REPO / 'private-assets'
    jobs = {}
    entries = []
    with sqlite3.connect(f'file:{asset_root / "catalog.sqlite"}?mode=ro', uri=True) as db:
        db.row_factory = sqlite3.Row
        palettes = db.execute('''SELECT DISTINCT p.blob FROM palettes p JOIN aliases a ON a.resolved_id=p.resource_id
            WHERE a.requested_hash=? AND a.status='resolved' ''', (0x4086520e,)).fetchall()
        if len(palettes) != 1:
            raise ValueError('Ambiguous scene palette')
        palette, _ = load_blob(db, asset_root, palettes[0][0])
        colors = np.frombuffer(palette, np.uint8).reshape(256, 4)
        palette_crc = f'{zlib.crc32(palette):08x}'
        for resource, kind, capacity, flips in RESOURCES:
            rows = db.execute('SELECT * FROM decodedframes WHERE requested_hash=? ORDER BY frame_index',
                              (int(resource, 16),)).fetchall()
            if not rows or [r['frame_index'] for r in rows] != list(range(len(rows))):
                raise ValueError(f'Missing/ambiguous source list {resource}')
            for row in rows:
                indexed, _ = load_blob(db, asset_root, row['indexed_blob'])
                width, height = row['width'], row['height']
                indices = np.frombuffer(indexed, np.uint8).reshape(height, width)
                rgba = np.empty((height, width, 4), np.uint8)
                rgba[:, :, :3] = colors[indices, :3]
                alpha = 'opaque' if kind == 'background' else 0
                rgba[:, :, 3] = 255 if alpha == 'opaque' else np.where(indices == 0, 0, 255)
                image = Image.fromarray(rgba)
                # Include kind: opaque background inference does not restore alpha.
                job = hashlib.sha256(image.tobytes() + str(image.size).encode() + str(alpha).encode()).hexdigest()
                file = WORK / 'inputs' / (job + '.png')
                if job not in jobs:
                    image.save(file)
                    jobs[job] = {'id': job, 'file': str(file.relative_to(WORK)), 'sha256': sha(file),
                                 'size': [width, height], 'opaque': alpha == 'opaque',
                                 'resource': resource, 'frame': row['frame_index']}
                for flip in flips:
                    try:
                        pixels = raster(indexed, width, height, capacity, flip)
                    except ValueError as error:
                        raise ValueError(f'{resource} frame {row["frame_index"]}: {error}') from error
                    source_hash = hashlib.sha256(pixels.tobytes()).hexdigest()
                    surface_w, surface_h = pixels.shape[1], pixels.shape[0]
                    key = f'{surface_w}x{surface_h}-{surface_w}-{zlib.crc32(pixels.tobytes()):08x}-p{palette_crc}-{alpha}'
                    entries.append({'key': key, 'job': job, 'kind': kind, 'resource': resource,
                        'frame': row['frame_index'], 'frameId': row['id'], 'sourceSHA256': source_hash,
                        'sourceIndexedSHA256': row['indexed_blob'], 'nativeSize': [width, height],
                        'surfaceSize': [surface_w, surface_h], 'width': surface_w * 4, 'height': surface_h * 4,
                        'flipX': flip, 'alpha': alpha, 'metadata': json.loads(row['metadata_json'])})
        binding = db.execute("SELECT value FROM catalogmeta WHERE key='source-binding'").fetchone()[0]
    gemini = ROOT / 'data/room-baselines/background_gemini/first_room.jpeg'
    with Image.open(gemini) as image:
        original_size = image.size
        image.convert('RGB').resize((2560, 1920), Image.Resampling.LANCZOS).save(PACK / 'backgrounds/gemini.png')
    manifest = {'version': 1, 'private': True, 'room': 'Scene1001', 'scale': 4,
                'runtimeSHA256': sha(REPO / 'web/public/runtime/scummvm.wasm'), 'sourceBinding': binding,
                'paletteSHA256': palettes[0][0], 'paletteCRC32': palette_crc,
                'paletteZeroRGB': colors[0, :3].tolist(), 'jobs': list(jobs.values()), 'entries': entries,
                'evidence': ['module1000.cpp:127-188 first-room construction and palette',
                             'module1000_sprites.cpp object and KmScene1001 behaviors',
                             'klaymen.cpp:51-66 explicit 320x200 surface; graphics.cpp four-byte width alignment',
                             'neverhood.dat first-room message/rect lists decoded read-only'],
                'gemini': {'source': str(gemini.relative_to(ROOT)), 'sourceSHA256': sha(gemini),
                           'sourceSize': list(original_size), 'targetSize': [2560, 1920],
                           'resize': 'Lanczos, no crop; aspect adjusted slightly to exact game canvas'},
                'scope': 'Main Scene1001 only. Window-look static Scene2, menus, cutscenes and native cursor use original renderer.',
                'colorReplacement': 'No Scene1001 index64 removal; raw scene-colored ground/shadow pixels retained.'}
    save(WORK / 'manifest.json', manifest)
    publish(manifest)
    print(json.dumps({'resources': len(RESOURCES), 'uniqueNeuralJobs': len(jobs),
                      'rasterEntries': len(entries), 'manifest': str(WORK / 'manifest.json'),
                      'gemini': str(PACK / 'backgrounds/gemini.png')}, indent=2))


def tiled_rgb(model, image, log):
    image = image.convert('RGB')
    output = Image.new('RGB', (image.width * 4, image.height * 4))
    tile, halo = 96, 24
    for y in range(0, image.height, tile):
        for x in range(0, image.width, tile):
            right, bottom = min(image.width, x + tile), min(image.height, y + tile)
            left, top = max(0, x - halo), max(0, y - halo)
            outer_right, outer_bottom = min(image.width, right + halo), min(image.height, bottom + halo)
            prediction = infer(model, image.crop((left, top, outer_right, outer_bottom)))
            prediction = prediction.crop(((x-left)*4, (y-top)*4, (right-left)*4, (bottom-top)*4))
            output.paste(prediction, (x*4, y*4))
            log.append([x, y, right, bottom])
            print(f'Background tile {len(log)}: {x},{y}', flush=True)
    return output.convert('RGBA')


def publish(manifest):
    entries = {}
    backgrounds = []
    sequences = {}
    for item in manifest['entries']:
        if item['kind'] == 'sprite':
            sequences.setdefault((item['resource'], item['flipX']), []).append(item)
    following = {}
    for sequence in sequences.values():
        sequence.sort(key=lambda item: item['frame'])
        for index, item in enumerate(sequence):
            hints = following.setdefault(item['key'], [])
            for next_item in sequence[index+1:index+3]:
                if next_item['key'] != item['key'] and next_item['key'] not in hints:
                    hints.append(next_item['key'])
    for item in manifest['entries']:
        if item['kind'] == 'background':
            for variant, label in [('gemini', 'Gemini remaster'), ('realesrnet', 'RealESRNet x4')]:
                file = PACK / f'backgrounds/{variant}.png'
                if file.exists():
                    backgrounds.append({'id': variant, 'label': label, 'key': item['key'],
                        'file': str(file.relative_to(PACK)), 'sha256': sha(file), 'width': 2560, 'height': 1920, 'scale': 4})
            continue
        file = PACK / 'images' / (hashlib.sha256(item['key'].encode()).hexdigest() + '.png')
        if file.exists():
            previous = entries.get(item['key'])
            if previous and previous['sourceSHA256'] != item['sourceSHA256']:
                raise ValueError('Different source pixels share a runtime CRC key')
            resources = set(previous.get('sourceResources', [previous['resource']])) if previous else set()
            resources.add(item['resource'])
            entries[item['key']] = {k: item[k] for k in ['key', 'width', 'height', 'kind', 'resource', 'frameId', 'sourceSHA256']}
            entries[item['key']].update({'file': str(file.relative_to(PACK)), 'sha256': sha(file), 'scale': 4})
            crop_width, crop_height = (v * 4 for v in item['nativeSize'])
            if crop_width < item['width'] or crop_height < item['height']:
                entries[item['key']]['crop'] = {'x': 0, 'y': 0, 'width': crop_width, 'height': crop_height}
            if len(resources) > 1:
                entries[item['key']]['sourceResources'] = sorted(resources)
    for key, entry in entries.items():
        hints = following.get(key, [])
        # A shared standing pose can belong to many unrelated sequences. Do not
        # turn that ambiguity into a speculative decode storm.
        if 0 < len(hints) <= 4:
            entry['nextKeys'] = [hint for hint in hints if hint in entries]
    pack = {k: manifest[k] for k in ['version', 'private', 'room', 'scale', 'runtimeSHA256', 'sourceBinding']}
    pack.update({'entries': list(entries.values()), 'backgrounds': backgrounds,
                 'coverage': {'preparedResources': len(RESOURCES), 'expectedRasterEntries': len({i['key'] for i in manifest['entries'] if i['kind'] != 'background'}),
                              'readyRasterEntries': len(entries), 'complete': len(entries) == len({i['key'] for i in manifest['entries'] if i['kind'] != 'background'}),
                              'note': 'Candidate pack, not visual approval. Unknown raster/palette uses original. Cursor and other scenes remain original.'}})
    save(PACK / 'room-pack.json', pack)


def run(background_only=False):
    manifest = json.loads((WORK / 'manifest.json').read_text())
    torch.set_num_threads(4)
    torch.set_num_interop_threads(1)
    torch.use_deterministic_algorithms(True)
    model, model_info = get_model('RealESRNet_x4plus')
    started = time.monotonic()
    save(WORK / 'model.json', model_info)
    for index, job in enumerate(manifest['jobs']):
        if background_only and not job['opaque']:
            continue
        source = WORK / job['file']
        if sha(source) != job['sha256']:
            raise ValueError('Source job changed')
        cache = WORK / 'cache' / (job['id'] + '.png')
        if cache.exists():
            neural = Image.open(cache).convert('RGBA')
        else:
            original = Image.open(source).convert('RGBA')
            if job['opaque']:
                tiles = []
                neural = tiled_rgb(model, original, tiles)
                save(WORK / 'background-tiling.json', {'tile': 96, 'halo': 24, 'scale': 4, 'tiles': tiles,
                    'note': 'Bounded-memory tiled inference; no assertion of full-frame equivalence.'})
            else:
                neural = neural_frame(model, original)
            neural.save(cache)
        if neural.size != (job['size'][0] * 4, job['size'][1] * 4):
            raise ValueError('Cached neural size mismatch')
        for entry in (e for e in manifest['entries'] if e['job'] == job['id']):
            if entry['kind'] == 'background':
                neural.convert('RGB').save(PACK / 'backgrounds/realesrnet.png')
            else:
                sprite = neural.transpose(Image.Transpose.FLIP_LEFT_RIGHT) if entry['flipX'] else neural
                canvas = Image.new('RGBA', (entry['width'], entry['height']))
                canvas.paste(sprite, (0, 0))
                canvas.save(PACK / 'images' / (hashlib.sha256(entry['key'].encode()).hexdigest() + '.png'))
        if index % 10 == 0 or job['opaque']:
            publish(manifest)
            print(f'Room jobs {index+1}/{len(manifest["jobs"])}: {job["resource"]} frame {job["frame"]}', flush=True)
    publish(manifest)
    save(WORK / ('background-run.json' if background_only else 'run.json'),
         {'model': model_info, 'seconds': round(time.monotonic() - started, 3),
          'backgroundOnly': background_only, 'mediaUploaded': False, 'device': 'cpu'})
    print(json.dumps({'pack': str(PACK), 'seconds': round(time.monotonic() - started, 3)}, indent=2))


def verify():
    manifest = json.loads((WORK / 'manifest.json').read_text())
    pack = json.loads((PACK / 'room-pack.json').read_text())
    assert pack['coverage']['complete'] and {b['id'] for b in pack['backgrounds']} == {'gemini', 'realesrnet'}
    assert pack['runtimeSHA256'] == sha(REPO / 'web/public/runtime/scummvm.wasm')
    assert len({e['key'] for e in pack['entries']}) == len(pack['entries'])
    originals = {e['key']: e for e in manifest['entries']}
    cache = {}
    for entry in pack['entries']:
        original = originals[entry['key']]
        assert entry['sourceSHA256'] == original['sourceSHA256'] and entry['frameId'] == original['frameId']
        if 'crop' in entry:
            assert entry['crop'] == {'x': 0, 'y': 0, 'width': original['nativeSize'][0] * 4,
                                     'height': original['nativeSize'][1] * 4}
        file = (PACK / entry['file']).resolve()
        assert file.is_relative_to(PACK.resolve()) and sha(file) == entry['sha256']
        image = Image.open(file).convert('RGBA')
        assert image.size == (original['width'], original['height'])
        source = WORK / 'cache' / (original['job'] + '.png')
        assert source.exists()
        # Keep only one native prediction at a time; shared padded outputs can be large.
        if source not in cache:
            cache.clear()
            cache[source] = Image.open(source).convert('RGBA')
        expected = cache[source]
        if original['flipX']:
            expected = expected.transpose(Image.Transpose.FLIP_LEFT_RIGHT)
        canvas = Image.new('RGBA', image.size)
        canvas.paste(expected, (0, 0))
        assert image.tobytes() == canvas.tobytes()
    for entry in pack['backgrounds']:
        file = PACK / entry['file']
        assert sha(file) == entry['sha256']
        with Image.open(file) as image:
            assert image.size == (2560, 1920)
    for job in manifest['jobs']:
        assert sha(WORK / job['file']) == job['sha256']
    result = {'verifiedResources': len(RESOURCES), 'verifiedNeuralJobs': len(manifest['jobs']),
              'verifiedRasterEntries': len(pack['entries']), 'verifiedBackgrounds': 2,
              'runtimeBound': True, 'note': 'Pixel/file contract verification, not artistic approval or full interaction coverage.'}
    save(WORK / 'verification.json', result)
    print(json.dumps(result, indent=2))


def main():
    parser = argparse.ArgumentParser()
    action = parser.add_mutually_exclusive_group(required=True)
    action.add_argument('--prepare', action='store_true')
    action.add_argument('--backgrounds', action='store_true')
    action.add_argument('--run', action='store_true')
    action.add_argument('--verify', action='store_true')
    action.add_argument('--publish', action='store_true')
    args = parser.parse_args()
    if args.prepare:
        prepare()
    elif args.verify:
        verify()
    elif args.publish:
        publish(json.loads((WORK / 'manifest.json').read_text()))
    else:
        run(background_only=args.backgrounds)


if __name__ == '__main__':
    main()

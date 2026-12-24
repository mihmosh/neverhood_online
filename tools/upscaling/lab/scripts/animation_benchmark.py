#!/usr/bin/env python3
"""Complete sprite sequences, CPU neural x4, and an offline animated review gallery."""
import argparse
import hashlib
import html
import json
from pathlib import Path
import sqlite3
import time

import numpy as np
from PIL import Image, ImageDraw
from scipy import ndimage
import torch
from torch import nn
from torch.nn import functional as F

from export_sprite_set import load_blob, source_rgba
from neural_sprite import RRDBNet, infer

ROOT = Path(__file__).resolve().parents[1]
BASE = ROOT / 'data/animation-tests'


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def save(path, value):
    path.write_text(json.dumps(value, indent=2) + '\n')


def prepare():
    source = ROOT.parents[2] / 'private-assets'
    selection_file = ROOT / 'data/sprite-tests/sprites-20-v1/manifest.json'
    selection = json.loads(selection_file.read_text())
    destination = BASE / 'inputs-v1'
    destination.mkdir(parents=True, mode=0o700, exist_ok=False)
    report = {'private': True, 'sourceBinding': selection['sourceBinding'],
              'selectionSHA256': digest(selection_file), 'cases': [],
              'palettePolicy': selection['palettePolicy'], 'alphaPolicy': selection['alphaPolicy'],
              'timingPolicy': 'Raw durationTicks retained. Preview uses nominal 41 ms/tick, minimum one tick for zero counters; no scene event/stick pauses.',
              'previewPlacement': 'Unflipped frame drawOffset around a fixed anchor; entity movement scripts/delta application are not simulated.'}
    with sqlite3.connect(f'file:{source / "catalog.sqlite"}?mode=ro', uri=True) as db:
        db.row_factory = sqlite3.Row
        for case in selection['cases']:
            rows = db.execute('''SELECT f.*,p.blob AS palette_blob FROM decodedframes f
                JOIN palettes p ON p.id=f.palette_id
                WHERE f.resource_id=? AND f.list_index=? AND f.requested_hash=? ORDER BY f.frame_index''',
                (case['resourceId'], case['listIndex'], int(case['resource'], 16))).fetchall()
            if len(rows) != case['sequenceFrameCount'] or [r['frame_index'] for r in rows] != list(range(len(rows))):
                raise ValueError('Incomplete source sequence')
            directory = destination / case['resource']
            directory.mkdir()
            record = {k: case[k] for k in ['label', 'resource', 'resourceId', 'listIndex', 'transparentIndices', 'features']}
            record['frames'] = []
            for row in rows:
                if row['palette_status'] != 'known-embedded':
                    raise ValueError('Missing palette')
                image, _ = source_rgba(db, source, row, case['transparentIndices'])
                file = directory / f"{row['frame_index']:04d}.png"
                image.save(file)
                record['frames'].append({'index': row['frame_index'], 'frameId': row['id'],
                    'file': str(file.relative_to(destination)), 'sha256': digest(file),
                    'indexedSHA256': row['indexed_blob'], 'paletteSHA256': row['palette_blob'],
                    'size': [image.width, image.height], 'metadata': json.loads(row['metadata_json'])})
            frames = record['frames']
            x0 = min(f['metadata']['x'] for f in frames)
            y0 = min(f['metadata']['y'] for f in frames)
            x1 = max(f['metadata']['x'] + f['size'][0] for f in frames)
            y1 = max(f['metadata']['y'] + f['size'][1] for f in frames)
            record['canvas'] = {'origin': [x0, y0], 'size': [x1-x0, y1-y0]}
            report['cases'].append(record)
    report['totalFrames'] = sum(len(c['frames']) for c in report['cases'])
    report['totalNativePixels'] = sum(f['size'][0] * f['size'][1] for c in report['cases'] for f in c['frames'])
    report['uniqueRGBAInputs'] = len({f['sha256'] for c in report['cases'] for f in c['frames']})
    save(destination / 'manifest.json', report)
    print(json.dumps({'directory': str(destination), 'sequences': len(report['cases']),
                      'frames': report['totalFrames'], 'nativePixels': report['totalNativePixels'],
                      'uniqueRGBAInputs': report['uniqueRGBAInputs']}, indent=2))


def get_model(name):
    directory = ROOT / 'data/room-baselines/models'
    checkpoint = directory / (name + '.pth')
    model = RRDBNet()
    provenance = json.loads((directory / 'provenance.json').read_text())
    expected = next(a['sha256'] for a in provenance['artifacts'] if a['file'] == checkpoint.name)
    if digest(checkpoint) != expected:
        raise ValueError('Model hash mismatch')
    weights = torch.load(checkpoint, map_location='cpu', weights_only=True)
    model.load_state_dict(weights.get('params_ema', weights.get('params')), strict=True)
    return model.eval().cpu(), {'name': name, 'sha256': digest(checkpoint), 'torch': torch.__version__,
                              'device': 'cpu', 'precision': 'float32', 'threads': 4, 'scale': 4,
                              'rgb': 'nearest foreground color extension, reflect pad 8 source pixels',
                              'alpha': 'same neural network applied separately to grayscale source alpha, no original staircase mask imposed'}


def neural_frame(model, image):
    image = image.convert('RGBA')
    rgba = np.asarray(image)
    visible = rgba[:, :, 3] > 0
    if not visible.any():
        return Image.new('RGBA', (image.width * 4, image.height * 4))
    # Padding also supports tiny or one-pixel source frames without illegal reflection.
    width, height = image.size
    extended = Image.new('RGBA', (max(9, width), max(9, height)))
    extended.paste(image, (0, 0))
    rgba = np.asarray(extended)
    visible = rgba[:, :, 3] > 0
    indices = ndimage.distance_transform_edt(~visible, return_distances=False, return_indices=True)
    rgb = rgba[:, :, :3].copy()
    rgb[~visible] = rgb[tuple(indices[:, ~visible])]
    color = infer(model, Image.fromarray(rgb)).convert('RGBA')
    alpha = extended.getchannel('A')
    alpha = infer(model, Image.merge('RGB', (alpha,) * 3)).convert('L')
    color.putalpha(alpha)
    return color.crop((0, 0, width * 4, height * 4))


def write_gallery(output, manifest, model_info, completed):
    title = html.escape(model_info['name'])
    page = f'''<!doctype html><html lang="en"><meta charset="utf-8"><meta name="viewport" content="width=device-width"><title>20 neural animation tests</title><style>body{{background:#22252b;color:#eee;font:16px sans-serif;margin:24px}}a{{color:#9cf}}.grid{{display:grid;grid-template-columns:repeat(auto-fit,minmax(460px,1fr));gap:20px}}article{{background:#30343b;padding:16px;border-radius:8px}}canvas{{max-width:100%;height:auto;background:repeating-conic-gradient(#555961 0 25%,#656971 0 50%) 0/24px 24px}}button,input{{margin:8px;min-height:36px}}@media(max-width:520px){{.grid{{display:block}}article{{margin-bottom:16px}}}}</style><h1>20 complete animations: source versus neural x4</h1><p>{title}, CPU. Completed {len(completed)}/20. Left: original pixels enlarged for comparison. Right: neural RGB + neural alpha. No interpolation.</p><p>Embedded palettes. Index 64 removal is test-only where selected. Fixed anchor uses original offsets; entity scripts and event pauses are not simulated. Playback uses nominal 41 ms per source tick.</p><button id="pause">Pause / play all</button><a href="manifest.json">Run manifest</a><div class="grid">'''
    gallery = []
    for case in completed:
        resource = case['resource']
        width, height = case['canvas']['size']
        # Display at up to x2 logical size to keep the twenty-way gallery usable.
        display_scale = min(2, 400 / max(width, height))
        dw, dh = round(width * display_scale), round(height * display_scale)
        page += f'<article><h2>{html.escape(case["label"])}</h2><p>{resource}: {len(case["frames"])} / {len(case["frames"])} frames</p><canvas id="c-{resource}" width="{width*8+24}" height="{height*4}" style="width:{dw*2+12}px"></canvas><p>Original / {title}</p><button data-step="{resource}">Next frame</button><span id="f-{resource}"></span><p><a href="{resource}/comparison.webp">Animated WebP</a> | <a href="{resource}/sequence.json">Frame manifest</a></p></article>'
        gallery.append({'resource': resource, 'origin': case['canvas']['origin'], 'width': width, 'height': height,
                        'frames': [{'index': f['index'], 'x': f['metadata']['x'], 'y': f['metadata']['y'],
                                    'ms': max(1, f['metadata']['durationTicks']) * 41} for f in case['frames']]})
    page += '</div><script>const sequences=' + json.dumps(gallery) + ''';
let paused=false;const players=[];document.getElementById('pause').onclick=()=>{paused=!paused};
for(const s of sequences){const canvas=document.getElementById('c-'+s.resource),ctx=canvas.getContext('2d'),frames=s.frames;let current=0,last=0;const images=frames.map(f=>{let a=new Image,b=new Image;a.src=s.resource+'/original/'+String(f.index).padStart(4,'0')+'.png';b.src=s.resource+'/neural/'+String(f.index).padStart(4,'0')+'.png';return[a,b]});
function draw(){const f=frames[current],[a,b]=images[current];ctx.clearRect(0,0,canvas.width,canvas.height);const x=(f.x-s.origin[0])*4,y=(f.y-s.origin[1])*4;ctx.imageSmoothingEnabled=false;if(a.complete&&a.naturalWidth)ctx.drawImage(a,x,y,a.width*4,a.height*4);if(b.complete&&b.naturalWidth)ctx.drawImage(b,s.width*4+24+x,y);document.getElementById('f-'+s.resource).textContent='Frame '+current+' / '+(frames.length-1)+'; '+f.ms+' ms'}
document.querySelector('[data-step="'+s.resource+'"]').onclick=()=>{paused=true;current=(current+1)%frames.length;draw()};function tick(t){if(!paused&&t-last>=frames[current].ms){current=(current+1)%frames.length;last=t}draw();requestAnimationFrame(tick)}requestAnimationFrame(tick);players.push(s)}
</script></html>'''
    (output / 'index.html').write_text(page)


def run(name, model_name):
    torch.set_num_threads(4)
    torch.set_num_interop_threads(1)
    torch.manual_seed(0)
    torch.use_deterministic_algorithms(True)
    inputs = BASE / 'inputs-v1'
    manifest_file = inputs / 'manifest.json'
    manifest = json.loads(manifest_file.read_text())
    output = BASE / name
    output.mkdir(parents=True, exist_ok=True, mode=0o700)
    model, model_info = get_model(model_name)
    config = {'private': True, 'inputManifestSHA256': digest(manifest_file), 'model': model_info,
              'mediaUploaded': False, 'cudaUsed': False,
              'context': 'Inference on each exact source frame, then offset-aligned display; no optical flow or temporal network.',
              'cases': []}
    if (output / 'manifest.json').exists():
        previous = json.loads((output / 'manifest.json').read_text())
        if previous['inputManifestSHA256'] != config['inputManifestSHA256'] or previous['model'] != model_info:
            raise ValueError('Cannot resume a different configuration')
    cache = output / 'cache'
    cache.mkdir(exist_ok=True)
    started = time.monotonic()
    completed = []
    for case_index, case in enumerate(manifest['cases']):
        directory = output / case['resource']
        directory.mkdir(exist_ok=True)
        for sub in ['original', 'neural']:
            (directory / sub).mkdir(exist_ok=True)
        if (directory / 'sequence.json').exists():
            sequence = json.loads((directory / 'sequence.json').read_text())
            if all(digest(directory / f['neuralFile']) == f['neuralSHA256'] for f in sequence['frames']):
                config['cases'].append(sequence)
                completed.append(case)
                print(f"Resume: {case['resource']} complete", flush=True)
                continue
        sequence = {k: case[k] for k in ['resource', 'label', 'canvas', 'transparentIndices', 'resourceId', 'listIndex']}
        sequence['frames'] = []
        review_frames, durations = [], []
        for frame in case['frames']:
            tick = time.monotonic()
            source = inputs / frame['file']
            if digest(source) != frame['sha256']:
                raise ValueError('Input frame hash mismatch')
            cached = cache / (frame['sha256'] + '.png')
            if cached.exists():
                neural = Image.open(cached).convert('RGBA')
            else:
                neural = neural_frame(model, Image.open(source))
                neural.save(cached)
            original = Image.open(source).convert('RGBA')
            if neural.size != (original.width * 4, original.height * 4):
                raise ValueError('Neural output dimensions mismatch')
            file = f"{frame['index']:04d}.png"
            original.save(directory / 'original' / file)
            neural.save(directory / 'neural' / file)
            sequence['frames'].append({**frame, 'originalFile': f'original/{file}',
                'originalSHA256': digest(directory / 'original' / file),
                'neuralFile': f'neural/{file}', 'neuralSHA256': digest(directory / 'neural' / file)})
            width, height = case['canvas']['size']
            ox, oy = case['canvas']['origin']
            board = Image.new('RGBA', (width * 8 + 24, height * 4 + 28), '#444850')
            x, y = (frame['metadata']['x'] - ox) * 4, (frame['metadata']['y'] - oy) * 4 + 28
            board.alpha_composite(original.resize(neural.size, Image.Resampling.NEAREST), (x, y))
            board.alpha_composite(neural, (width * 4 + 24 + x, y))
            draw = ImageDraw.Draw(board)
            draw.text((4, 4), f"Original / frame {frame['index']}", fill='white')
            draw.text((width * 4 + 28, 4), model_name, fill='white')
            review_frames.append(board.convert('RGB'))
            durations.append(max(1, frame['metadata']['durationTicks']) * 41)
            if frame['index'] % 10 == 0 or frame['index'] == len(case['frames']) - 1:
                print(f"{case_index+1:02d}/20 {case['resource']} frame {frame['index']+1}/{len(case['frames'])}: {time.monotonic()-tick:.2f}s", flush=True)
        review_frames[0].save(directory / 'comparison.webp', save_all=True,
            append_images=review_frames[1:], duration=durations, loop=0, lossless=True)
        review_frames[0].save(directory / 'comparison-first.png')
        sequence['previewDurationMs'] = sum(durations)
        save(directory / 'sequence.json', sequence)
        config['cases'].append(sequence)
        completed.append(case)
        config['elapsedThisInvocationSeconds'] = round(time.monotonic() - started, 3)
        save(output / 'manifest.json', config)
        write_gallery(output, manifest, model_info, completed)
    config['totalFrames'] = sum(len(c['frames']) for c in config['cases'])
    config['completedSequences'] = len(completed)
    config['elapsedThisInvocationSeconds'] = round(time.monotonic() - started, 3)
    save(output / 'manifest.json', config)
    write_gallery(output, manifest, model_info, completed)
    print(json.dumps({'directory': str(output), 'sequences': len(completed), 'frames': config['totalFrames'],
                      'seconds': config['elapsedThisInvocationSeconds']}, indent=2))


def verify(name):
    inputs = BASE / 'inputs-v1'
    source = json.loads((inputs / 'manifest.json').read_text())
    output = BASE / name
    report = json.loads((output / 'manifest.json').read_text())
    assert report['inputManifestSHA256'] == digest(inputs / 'manifest.json')
    assert len(report['cases']) == len(source['cases']) == 20
    count = 0
    for original, result in zip(source['cases'], report['cases']):
        assert original['resource'] == result['resource']
        assert len(original['frames']) == len(result['frames'])
        directory = output / result['resource']
        for a, b in zip(original['frames'], result['frames']):
            assert a['index'] == b['index'] and a['metadata'] == b['metadata']
            assert digest(inputs / a['file']) == a['sha256'] == b['sha256']
            assert digest(directory / b['originalFile']) == b['originalSHA256']
            assert digest(directory / b['neuralFile']) == b['neuralSHA256']
            with Image.open(directory / b['neuralFile']) as image:
                assert image.size == (a['size'][0] * 4, a['size'][1] * 4) and image.mode == 'RGBA'
            count += 1
        assert result['previewDurationMs'] == sum(max(1, f['metadata']['durationTicks']) * 41 for f in original['frames'])
    assert count == source['totalFrames']
    save(output / 'verification.json', {'verifiedSequences': 20, 'verifiedNeuralFrames': count,
        'exactFrameMetadata': True, 'scale': 4, 'note': 'PNG frame order/timing verified; animated WebP may merge identical visual frames. HTML player preserves each source frame explicitly.'})
    print(json.dumps({'verifiedSequences': 20, 'verifiedNeuralFrames': count, 'scale': 4}, indent=2))


def main():
    parser = argparse.ArgumentParser()
    action = parser.add_mutually_exclusive_group(required=True)
    action.add_argument('--prepare', action='store_true')
    action.add_argument('--run')
    action.add_argument('--verify')
    parser.add_argument('--model', choices=['RealESRNet_x4plus', 'RealESRGAN_x4plus'], default='RealESRNet_x4plus')
    args = parser.parse_args()
    name = args.run or args.verify
    if name and any(c not in 'abcdefghijklmnopqrstuvwxyz0123456789-_' for c in name):
        parser.error('Invalid run name')
    if args.prepare:
        prepare()
    elif args.run:
        run(name, args.model)
    else:
        verify(name)


if __name__ == '__main__':
    main()

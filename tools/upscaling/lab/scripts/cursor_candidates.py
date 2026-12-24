#!/usr/bin/env python3
"""Author private vector hypotheses and conservative CPU neural comparisons."""
import json
import argparse
import base64
import time
from pathlib import Path

import numpy as np
from PIL import Image
from scipy import ndimage
import torch

from neural_sprite import RRDBNet, infer, sha
from room_baselines import upscale, mask_metrics

ROOT = Path(__file__).resolve().parents[1]
OUT = ROOT / 'data/cursor-study'

# Hand-authored gesture geometry in logical pixels, not recovered HD contours.
# Body and pale arrowhead are separate clay masses, rather than an OS arrow.
SHAPES = [
    ('M9 13 Q7 11 10 9 L15 5 L22 9 Q26 12 23 14 L21 14 L22 23 Q23 27 18 27 L13 26 Q10 26 10 22 Z',
     'M10 12 L15 5 L22 11 L19 11 L20 21 Q16 20 11 21 L12 12 Z'),
    ('M10 1 L23 1 Q21 5 18 7 L18 23 L23 29 L21 31 L11 31 L10 29 L15 23 L15 7 Z',
     'M16 22 Q17 23 18 25 L23 29 Q17 30 11 29 Z'),
    ('M9 2 L22 2 L20 10 L19 13 L23 14 L22 17 L17 30 L13 24 L11 17 L9 15 L14 13 L13 8 Z',
     'M10 13 Q16 14 23 13 L22 16 Q16 17 10 16 Z'),
    ('M10 18 L14 1 L19 10 L23 18 L21 20 L21 29 Q18 33 13 30 L12 20 Z',
     'M10 18 Q13 9 14 1 Q16 8 19 11 L23 18 Q17 20 10 18 Z'),
    ('M3 7 Q10 7.7 19 8 L17 11 L26 17 Q29 19 27 22 Q25 26 22 26 Q20 25 18 23 L12 18 L9 19 Q6 12 3 7 Z',
     'M3 7 Q11 8.5 19 8 Q17 10 15 12 L24 17 Q24 19 21 21 L12 15 L9 18 Q7 12 3 7 Z'),
    ('M1 20 Q8 12 18 12 L21 9 L30 18 L24 18 Q14 13 10 20 L9 26 Q5 30 2 25 Z',
     'M2 19 Q10 12 18 12 L21 9 Q24 13 30 18 L23 17 Q12 13 8 21 Z'),
    ('M1 18 L11 9 L14 12 Q24 12 30 19 L31 25 Q27 30 23 26 L22 21 Q17 14 8 18 Z',
     'M1 18 Q8 13 11 9 L14 12 Q24 12 30 19 L24 21 Q18 14 9 17 Z'),
]


def traced_outline(image):
    """Trace source mask edges, then one closed Chaikin corner-cutting pass."""
    mask = np.asarray(image.getchannel('A')) > 0
    edges = {}
    for y, x in zip(*np.where(mask)):
        for absent, a, b in (
            (y == 0 or not mask[y-1, x], (x, y), (x+1, y)),
            (x == 31 or not mask[y, x+1], (x+1, y), (x+1, y+1)),
            (y == 31 or not mask[y+1, x], (x+1, y+1), (x, y+1)),
            (x == 0 or not mask[y, x-1], (x, y+1), (x, y))):
            if absent:
                edges.setdefault(a, []).append(b)
    paths = []
    while edges:
        start = min(edges)
        point, points = start, []
        while True:
            points.append(point)
            following = edges[point].pop()
            if not edges[point]:
                del edges[point]
            point = following
            if point == start:
                break
        points = np.array(points, dtype=float)
        following = np.roll(points, -1, axis=0)
        smooth = np.stack((points*.75+following*.25, points*.25+following*.75), axis=1).reshape(-1, 2)
        paths.append('M' + ' L'.join(f'{x:g} {y:g}' for x, y in smooth) + ' Z')
    return ' '.join(paths)


def svg_for(image, row, frame, resource):
    bbox = image.getbbox()
    # Match original per-frame extent. Do not recenter on a guessed visual pivot.
    base = Image.open(OUT / f'sheets/6520a400/r{row}-f0-native.png').getbbox()
    sx, sy = (bbox[2]-bbox[0])/(base[2]-base[0]), (bbox[3]-bbox[1])/(base[3]-base[1])
    tx, ty = bbox[0]-base[0]*sx, bbox[1]-base[1]*sy
    body, head = SHAPES[row]
    outline = traced_outline(image)
    foundation = base64.b64encode((OUT / f'sheets/{resource}/r{row}-f{frame}-smooth.png').read_bytes()).decode('ascii')
    anchor = np.asarray(Image.open(OUT / f'sheets/{resource}/r{row}-f0-native.png').convert('RGBA'))
    visible = anchor[anchor[:, :, 3] > 0, :3]
    luminance = visible @ np.array([.2126, .7152, .0722])
    ordered = visible[np.argsort(luminance)]
    def color(quantile):
        value = ordered[min(len(ordered)-1, int(quantile * len(ordered)))]
        return '#' + ''.join(f'{int(c):02x}' for c in value)
    dark, shade, mid, edge, pale, white = [color(q) for q in (.06, .22, .42, .65, .85, .98)]
    # A small deterministic deformation gives three authored poses, not interpolation.
    wobble = [0, .22, -.18][frame]
    return f'''<svg xmlns="http://www.w3.org/2000/svg" width="128" height="128" viewBox="0 0 32 32">
<title>Source-traced silhouette, authored clay shading hypothesis; row {row}, original ordinal {frame}</title>
<defs><clipPath id="outline"><path d="{outline}" fill-rule="evenodd" clip-rule="evenodd"/></clipPath><linearGradient id="body" x1="0" y1="0" x2=".7" y2="1" gradientUnits="objectBoundingBox"><stop stop-color="{edge}"/><stop offset=".38" stop-color="{mid}"/><stop offset=".72" stop-color="{shade}"/><stop offset="1" stop-color="{dark}"/></linearGradient>
<linearGradient id="head" x1="0" y1="0" x2=".6" y2="1"><stop stop-color="{white}"/><stop offset=".5" stop-color="{pale}"/><stop offset=".8" stop-color="{edge}"/><stop offset="1" stop-color="{mid}"/></linearGradient>
<filter id="clay"><feTurbulence type="fractalNoise" baseFrequency="1.1" numOctaves="2" seed="17" result="grain"/><feColorMatrix in="grain" type="saturate" values="0" result="gray"/><feComposite in="gray" in2="SourceGraphic" operator="in" result="cut"/><feComponentTransfer in="cut" result="faint"><feFuncA type="linear" slope=".12"/></feComponentTransfer><feBlend in="SourceGraphic" in2="faint" mode="soft-light"/></filter></defs>
<g clip-path="url(#outline)" filter="url(#clay)"><path d="{outline}" fill="url(#body)" fill-rule="evenodd"/><image href="data:image/png;base64,{foundation}" width="32" height="32"/><g transform="translate({tx} {ty}) scale({sx} {sy})"><g transform="skewX({wobble})"><path d="{head}" fill="url(#head)" opacity=".16"/></g></g></g></svg>'''


def main():
    manifest = json.loads((OUT / 'manifest.json').read_text())
    parser = argparse.ArgumentParser()
    parser.add_argument('--svg-only', action='store_true')
    args = parser.parse_args()
    if args.svg_only:
        for record in manifest['frames']:
            image = Image.open(OUT / record['native']).convert('RGBA')
            (OUT / record['native'].replace('-native.png', '-authored.svg')).write_text(svg_for(image, record['row'], record['frame'], record['resource']))
        report = json.loads((OUT / 'candidates.json').read_text())
        report['authoredScriptSHA256'] = sha(Path(__file__))
        report['torchVersion'] = torch.__version__
        report['inferenceImplementationSHA256'] = sha(ROOT / 'scripts/neural_sprite.py')
        report['padding'] = '8 source pixels reflect each side; crop32 output pixels; no frame mixing'
        for record in report['frames']:
            native = OUT / f"sheets/{record['resource']}/r{record['row']}-f{record['frame']}-native.png"
            record['nativePNG_SHA256'] = sha(native)
            record['neuralPNG_SHA256'] = sha(OUT / record['neural'])
            record['authoredSVG_SHA256'] = sha(OUT / record['authoredSVG'])
        report['authoredColors'] = 'Fixed frame0 luminance-quantile anchors per source resource/row; no per-frame color randomization. Newly authored gradients, not recovered shading.'
        report['authored'] = 'Source-traced original per-frame silhouette with one Chaikin pass; bicubic source-color foundation; manually specified low-opacity internal glaze paths/gradients and subtle fixed monochrome grain. Source-derived contours/colors + authored shading, NOT recovered HD detail. Not a fully freehand redraw.'
        report['rejectedFreehandTrial'] = {'minIoU': 0.6055715233252266, 'maxBoundaryOutputPixels': 20.615528128088304, 'decision': 'Rejected loose contour reconstruction; revised candidate traces actual source mask instead.'}
        (OUT / 'candidates.json').write_text(json.dumps(report, indent=2) + '\n')
        return
    torch.set_num_threads(2)
    torch.set_num_interop_threads(1)
    torch.manual_seed(0)
    model_path = ROOT / 'data/room-baselines/models/RealESRNet_x4plus.pth'
    provenance = json.loads((model_path.parent / 'provenance.json').read_text())
    expected = next(x['sha256'] for x in provenance['artifacts'] if x['file'] == model_path.name)
    assert sha(model_path) == expected
    model = RRDBNet().eval()
    state = torch.load(model_path, map_location='cpu', weights_only=True)
    model.load_state_dict(state.get('params_ema', state.get('params', state)))
    started = time.monotonic()
    report = {'private': True, 'device': 'CPU', 'precision': 'FP32', 'threads': 2,
        'torchVersion': torch.__version__, 'scriptSHA256': sha(Path(__file__)), 'seed': 0,
        'padding': '8 source pixels reflect each side, crop32 output pixels; no frame mixing or generated intermediate poses',
        'model': model_path.name, 'modelSHA256': expected, 'modelProvenance': provenance,
        'alpha': 'unchanged smooth SDF baseline alpha; neural inference only on foreground-extended RGB',
        'authored': 'Manually specified SVG paths and clay shading hypothesis, NOT recovered original detail. Per-frame source extents retained; new contours require review.',
        'frames': []}
    for record in manifest['frames']:
        image = Image.open(OUT / record['native']).convert('RGBA')
        svg = OUT / record['native'].replace('-native.png', '-authored.svg')
        svg.write_text(svg_for(image, record['row'], record['frame'], record['resource']))
        visible = np.asarray(image.getchannel('A')) > 0
        positions = ndimage.distance_transform_edt(~visible, return_distances=False, return_indices=True)
        rgb = np.asarray(image)[:, :, :3].copy()
        rgb[~visible] = rgb[tuple(positions[:, ~visible])]
        output = infer(model, Image.fromarray(rgb)).convert('RGBA')
        output.putalpha(Image.open(OUT / record['smooth']).getchannel('A'))
        path = OUT / record['native'].replace('-native.png', '-neural.png')
        output.save(path)
        nearest = upscale(image, 'nearest')
        down = np.asarray(output.resize((32, 32), Image.Resampling.BOX)).astype(float)
        original = np.asarray(image).astype(float)
        report['frames'].append({'resource': record['resource'], 'row': record['row'], 'frame': record['frame'],
            'neural': str(path.relative_to(OUT)), 'authoredSVG': str(svg.relative_to(OUT)),
            'metrics': mask_metrics(nearest, output),
            'downsampleVisibleRGBMAE': float(np.abs(down[:, :, :3]-original[:, :, :3])[visible].mean())})
        print(f"{record['resource']} r{record['row']} f{record['frame']}", flush=True)
    report['seconds'] = time.monotonic() - started
    (OUT / 'candidates.json').write_text(json.dumps(report, indent=2) + '\n')


if __name__ == '__main__':
    main()

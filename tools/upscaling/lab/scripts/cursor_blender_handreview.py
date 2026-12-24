#!/usr/bin/env python3
"""Compare hand-built Blender renders to source; never feeds masks into modeling."""
import hashlib
import argparse
import json
import importlib.metadata
import platform
from pathlib import Path

import numpy as np
from PIL import Image, ImageDraw, ImageFont

from room_baselines import mask_metrics

ROOT = Path(__file__).resolve().parents[1]
STUDY = ROOT / 'data/cursor-study'
OUT = STUDY / 'blender-handmodel'
FONT = ImageFont.truetype('/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf', 14)
SMALL = ImageFont.truetype('/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf', 12)


def reduce(image, size):
    return image.convert('RGBa').resize(size, Image.Resampling.LANCZOS).convert('RGBA')


def panel(sprite, size=256, color=(42, 39, 38)):
    canvas = Image.new('RGBA', (size, size), color + (255,))
    return Image.alpha_composite(canvas, sprite.resize((size, size), Image.Resampling.NEAREST)).convert('RGB')


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--sculpt', action='store_true')
    args = parser.parse_args()
    out = STUDY / 'blender-sculpt' if args.sculpt else OUT
    variant = 'sculpt' if args.sculpt else 'handmodel'
    records, loops, exports = [], [], []
    sheet = Image.new('RGBA', (384, 128))
    contact = Image.new('RGB', (4*272, 64+3*292), '#211f1e')
    draw = ImageDraw.Draw(contact)
    for i, title in enumerate(('Original nearest', 'Conservative reference', 'Hand-built Blender', 'Mask overlay')):
        draw.text((i*272+8, 12), title, fill='#eee4d7', font=FONT)
    for frame in range(3):
        native_path = STUDY / f'sheets/6520a400/r4-f{frame}-native.png'
        native = Image.open(native_path).convert('RGBA')
        nearest = native.resize((128, 128), Image.Resampling.NEAREST)
        conservative = Image.open(STUDY / f'sheets/6520a400/r4-f{frame}-smooth.png').convert('RGBA')
        master = Image.open(out / f'r4-f{frame}-{variant}-512.png').convert('RGBA')
        candidate = reduce(master, (128, 128))
        path = out / f'r4-f{frame}-{variant}-128.png'
        candidate.save(path)
        sheet.alpha_composite(candidate, (frame*128, 0))
        metric = mask_metrics(nearest, candidate)
        mask_a = np.asarray(nearest)[:, :, 3] >= 128
        mask_b = np.asarray(candidate)[:, :, 3] >= 128
        overlay = np.zeros((128, 128, 4), dtype=np.uint8)
        overlay[mask_a & mask_b] = (224, 217, 201, 255)
        overlay[mask_a & ~mask_b] = (244, 81, 94, 255)
        overlay[mask_b & ~mask_a] = (62, 182, 231, 255)
        overlay = Image.fromarray(overlay)
        overlay.save(out / f'r4-f{frame}-mask-overlay.png')
        row = Image.new('RGB', (4*272, 292), '#211f1e')
        rd = ImageDraw.Draw(row)
        for i, image in enumerate((nearest, conservative, candidate, overlay)):
            row.paste(panel(image), (i*272+8, 24))
            rd.text((i*272+8, 3), f'r4 / original ordinal {frame}', font=SMALL, fill='#cabcae')
        contact.paste(row, (0, 48+frame*292))
        loops.append(row)
        record = {'ordinal': frame, 'sourceSHA256': hashlib.sha256(native_path.read_bytes()).hexdigest(),
            'candidateSHA256': hashlib.sha256(path.read_bytes()).hexdigest(), 'mask': metric,
            'boundaryMaxLogicalPixels': metric['boundary_max_output_px']/4,
            'sourceBBox': native.getbbox(), 'renderBBoxAtAlpha128': Image.fromarray(mask_b).getbbox()}
        records.append(record)
        exports.append(candidate)
    draw.text((8, contact.height-22), 'Overlay: white shared / red missing / blue excess. Private unapproved hand-model experiment.',
        font=SMALL, fill='#cabcae')
    contact.save(out / 'comparison-contact.png')
    loops[0].save(out / 'comparison-animation.webp', save_all=True, append_images=loops[1:], duration=82,
        lossless=True, loop=0)
    exports[0].save(out / 'cursor-animation.webp', save_all=True, append_images=exports[1:], duration=82,
        lossless=True, loop=0)
    sheet.save(out / 'sprite-sheet-128.png')

    room = Image.open(STUDY / 'room1001.png').convert('RGBA')
    rd = ImageDraw.Draw(room)
    native = Image.open(STUDY / 'sheets/6520a400/r4-f0-native.png').convert('RGBA')
    for x, image, label in ((225, native, 'Original'), (340, reduce(exports[0], (32, 32)), 'Blender')):
        room.alpha_composite(image, (x-3, 230-7))
        rd.text((x-15, 265), label, font=FONT, fill='white', stroke_width=2, stroke_fill='black')
    room.convert('RGB').save(out / 'room-logical-size.png')
    report = {'private': True, 'reviewStatus': 'Unapproved; no player integration',
        'resource': '6520a400', 'row': 4, 'logicalSize': [32, 32], 'exportSize': [128, 128],
        'hotspot': [3, 7], 'exportHotspot': [12, 28], 'originalOrdinals': [0, 1, 2],
        'nominalFrameMilliseconds': 82, 'loopMilliseconds': 246,
        'alpha': 'Straight RGBA, premultiplied-alpha Lanczos downsampling from Blender masters',
        'maskMetricsNote': 'Diagnostic only. Original alpha is measured, never used to generate geometry.',
        'frames': records}
    (out / 'validation.json').write_text(json.dumps(report, indent=2)+'\n')
    animation = Image.open(out / 'cursor-animation.webp')
    assert animation.n_frames == 3
    assert len({hashlib.sha256(image.tobytes()).hexdigest() for image in exports}) == 3
    assert sheet.size == (384, 128)
    for name in ('comparison-animation.webp', 'cursor-animation.webp'):
        image = Image.open(out / name)
        durations = []
        for frame in range(image.n_frames):
            image.seek(frame)
            image.load()
            durations.append(image.info['duration'])
        assert durations == [82, 82, 82], (name, durations)
    if args.sculpt:
        montage = Image.new('RGB', (1024, 1080), '#282625')
        md = ImageDraw.Draw(montage)
        for i, name in enumerate(('reference-neutral', 'oblique-neutral', 'side-neutral', 'back-neutral')):
            image = Image.open(out / (name+'.png')).convert('RGBA')
            montage.paste(panel(image, 512), ((i%2)*512, (i//2)*540+28))
            md.text(((i%2)*512+12, (i//2)*540+8), name, font=FONT, fill='white')
        montage.save(out / 'volume-check.png')
        addon = Path.home() / '.config/blender/4.0/scripts/addons/blender_mcp.py'
        build = json.loads((out / 'build-mcp.json').read_text())
        status = json.loads(build['addonStatus']['structuredContent']['result'])
        environment = {'python': platform.python_version(), 'blender': status['blender_version'],
            'addonProtocol': status['protocol_version'], 'mcpPackage': 'mcp-for-blender==2.2.0',
            'addonSHA256': hashlib.sha256(addon.read_bytes()).hexdigest(),
            'render': {'engine': 'Cycles', 'device': 'CPU', 'samples': 128, 'threads': 4, 'denoising': False},
            'dependencies': {p: importlib.metadata.version(p) for p in ('numpy', 'scipy', 'pillow', 'mcp')},
            'scriptSHA256': {p.name: hashlib.sha256(p.read_bytes()).hexdigest() for p in (
                ROOT / 'scripts/cursor_blender_sculpt.py', ROOT / 'scripts/cursor_blender_sculpt_render.py',
                ROOT / 'scripts/cursor_blender_sculpt_check.py', ROOT / 'scripts/cursor_blender_mcp.py',
                Path(__file__))}}
        (out / 'environment.json').write_text(json.dumps(environment, indent=2)+'\n')
    print(json.dumps(report, indent=2))


if __name__ == '__main__':
    main()

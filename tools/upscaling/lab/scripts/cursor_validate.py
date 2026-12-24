#!/usr/bin/env python3
"""Validate private source parity and report candidate diagnostics, not approval."""
import hashlib
import json
import sqlite3
import platform
from pathlib import Path

import numpy as np
import PIL
import scipy
from PIL import Image, ImageDraw

from cursor_study import OUT, SOURCE, blob
from room_baselines import mask_metrics


def main():
    manifest = json.loads((OUT / 'manifest.json').read_text())
    candidates = json.loads((OUT / 'candidates.json').read_text())
    contract = json.loads((OUT / 'contract.json').read_text())
    db = sqlite3.connect(f'file:{SOURCE}/catalog.sqlite?mode=ro', uri=True)
    db.row_factory = sqlite3.Row
    for record in manifest['files']:
        assert hashlib.sha256((OUT / record['file']).read_bytes()).hexdigest() == record['sha256']
    for record in candidates['frames']:
        native = OUT / f"sheets/{record['resource']}/r{record['row']}-f{record['frame']}-native.png"
        for path, key in ((native, 'nativePNG_SHA256'), (OUT / record['neural'], 'neuralPNG_SHA256'),
                          (OUT / record['authoredSVG'], 'authoredSVG_SHA256')):
            assert hashlib.sha256(path.read_bytes()).hexdigest() == record[key]
    checked = 0
    for sheet in manifest['sheets']:
        directory = OUT / sheet['directory']
        indices = np.frombuffer(blob(db, sheet['indexed_blob']), np.uint8).reshape(224, 96)
        native_sheet = Image.open(directory / 'diagnostic-rgba.png').convert('RGBA')
        assert Image.open(directory / 'sheet-nearest-x4.png').convert('RGBA').tobytes() == native_sheet.resize((384,896), Image.Resampling.NEAREST).tobytes()
        assert (directory / 'indices.bin').read_bytes() == indices.tobytes()
        for key in ('payload_blob', 'raw_blob'):
            assert (directory / (key + '.bin')).read_bytes() == blob(db, sheet[key])
        for row in range(7):
            for frame in range(3):
                image = Image.open(directory / f'r{row}-f{frame}-native.png').convert('RGBA')
                assert image.size == (32, 32)
                expected = indices[row*32:(row+1)*32, frame*32:(frame+1)*32]
                assert np.array_equal(np.asarray(image.getchannel('A')), np.where(expected == 0, 0, 255))
                palette = np.frombuffer(blob(db, sheet['exportPaletteSHA256']), np.uint8).reshape(256, 4)
                assert np.array_equal(np.asarray(image)[:, :, :3], palette[expected, :3])
                checked += 1
    diagnostics = []
    for record in manifest['frames']:
        native = Image.open(OUT / record['native']).convert('RGBA')
        nearest = Image.open(OUT / record['nearest']).convert('RGBA')
        assert nearest.tobytes() == native.resize((128, 128), Image.Resampling.NEAREST).tobytes()
        for variant in ('smooth', 'neural', 'authored'):
            image = Image.open(OUT / record['native'].replace('-native.png', f'-{variant}.png')).convert('RGBA')
            assert image.size == (128, 128)
            diagnostics.append({'resource': record['resource'], 'row': record['row'], 'frame': record['frame'],
                'variant': variant, 'metrics': mask_metrics(nearest, image),
                'bboxOriginal4x': nearest.getbbox(), 'bboxCandidate': image.getbbox()})
    temporal = []
    for resource in sorted({f['resource'] for f in manifest['frames']}):
        for row in range(7):
            for variant in ('nearest', 'smooth', 'neural', 'authored'):
                sequence = [np.asarray(Image.open(OUT / f'sheets/{resource}/r{row}-f{frame}-{variant}.png').convert('RGBA')).astype(float) for frame in range(3)]
                # Premultiplied differences include intended pose motion; not a temporal quality score.
                premult = [np.concatenate((a[:, :, :3]*a[:, :, 3:]/255, a[:, :, 3:]), axis=2) for a in sequence]
                deltas = [float(np.abs(premult[(f+1)%3]-premult[f]).mean()) for f in range(3)]
                temporal.append({'resource': resource, 'row': row, 'variant': variant,
                    'cyclicPremultipliedRGBA_MAE': deltas, 'uniqueRasters': len({a.tobytes() for a in sequence})})
    placement_tests = 0
    for row in contract['rows']:
        hx, hy = row['hotspot']
        for x, y in [(0, 0), (639, 479), (320, 240), (7, 31)]:
            for scale in (1, 1.25, 2, 4):
                left, top = (x-hx)*scale, (y-hy)*scale
                assert left+hx*scale == x*scale and top+hy*scale == y*scale
                placement_tests += 1
    # Static three-pose comparison supplements the animated browser viewer.
    sheet = Image.new('RGB', (4*160, len(manifest['frames'])*146), '#45413c')
    draw = ImageDraw.Draw(sheet)
    for i, record in enumerate(manifest['frames']):
        for j, variant in enumerate(('nearest', 'smooth', 'neural', 'authored')):
            image = Image.open(OUT / record['native'].replace('-native.png', f'-{variant}.png')).convert('RGBA')
            draw.text((j*160+5, i*146+3), f"{record['resource']} r{record['row']}f{record['frame']} {variant}", fill='#eee6d4')
            sheet.paste(image, (j*160+16, i*146+18), image)
    sheet.save(OUT / 'all-approaches-contact.png')
    animations = []
    for resource in sorted({f['resource'] for f in manifest['frames']}):
        poses = []
        for frame in range(3):
            canvas = Image.new('RGB', (4*160, 7*154), '#45413c')
            labels = ImageDraw.Draw(canvas)
            for row in range(7):
                for col, variant in enumerate(('nearest', 'smooth', 'neural', 'authored')):
                    image = Image.open(OUT / f'sheets/{resource}/r{row}-f{frame}-{variant}.png').convert('RGBA')
                    canvas.paste(image, (col*160+16, row*154+22), image)
                    labels.text((col*160+5, row*154+4), f'r{row} f{frame} / {variant}', fill='#eee6d4')
            poses.append(canvas)
        path = OUT / f'animation-{resource}.webp'
        poses[0].save(path, save_all=True, append_images=poses[1:], duration=[82,82,82], loop=0, lossless=True)
        with Image.open(path) as animation:
            assert animation.n_frames == 3
            for frame in range(3):
                animation.seek(frame)
                animation.load()
                assert animation.info['duration'] == 82
        animations.append({'file': path.name, 'frames': 3, 'durationMilliseconds': [82,82,82],
                           'timingNote': 'Nominal scene timing preview only; integration must consume actual engine phase.'})
    summary = {}
    for variant in ('smooth', 'neural', 'authored'):
        rows = [r['metrics'] for r in diagnostics if r['variant'] == variant]
        summary[variant] = {'minIoU': min(r['iou_vs_nearest'] for r in rows),
            'maxBoundaryOutputPixels': max(r['boundary_max_output_px'] or 0 for r in rows),
            'topologyChanges': sum(r['reference_topology'] != r['candidate_topology'] for r in rows)}
    report = {'private': True, 'nativeFramesVerified': checked, 'sourceSheetsVerified': len(manifest['sheets']),
        'versions': {'python': platform.python_version(), 'pillow': PIL.__version__, 'numpy': np.__version__, 'scipy': scipy.__version__},
        'scriptSHA256': {p.name: hashlib.sha256(p.read_bytes()).hexdigest() for p in sorted((OUT.parents[1] / 'scripts').glob('cursor_*')) if p.is_file()},
        'candidateFramesVerified': len(diagnostics), 'placementTests': placement_tests,
        'animations': animations,
        'summary': summary, 'diagnostics': diagnostics, 'temporal': temporal,
        'timing': contract['timing'], 'approvedForIntegration': False,
        'limitations': ['Formula tests do not prove live engine adapter parity.', 'Boundary and temporal metrics have no HD ground truth.',
            'Non-focus sheets retain explicitly diagnostic palette coloring, not verified runtime colors.']}
    (OUT / 'validation.json').write_text(json.dumps(report, indent=2) + '\n')
    hashes = [{'file': str(p.relative_to(OUT)), 'sha256': hashlib.sha256(p.read_bytes()).hexdigest()}
              for p in sorted(OUT.rglob('*')) if p.is_file() and p.name != 'checksums.json']
    (OUT / 'checksums.json').write_text(json.dumps(hashes, indent=2) + '\n')
    print(json.dumps({k: v for k, v in report.items() if k not in ('diagnostics', 'temporal')}, indent=2))


if __name__ == '__main__':
    main()

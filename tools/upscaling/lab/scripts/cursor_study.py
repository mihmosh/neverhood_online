#!/usr/bin/env python3
"""Private cursor exports; source catalog is opened read-only."""
import hashlib
import json
import sqlite3
from pathlib import Path

import numpy as np
from PIL import Image, ImageDraw

from room_baselines import upscale, mask_metrics

ROOT = Path(__file__).resolve().parents[1]
SOURCE = ROOT.parents[2] / 'private-assets'
OUT = ROOT / 'data/cursor-study'
FOCUS = {'6520a400': '4086520e', '41108c00': 'c084110c', '23303124': '12c23307'}


def sha(data):
    return hashlib.sha256(data).hexdigest()


def blob(db, identity):
    row = db.execute('SELECT * FROM blobs WHERE sha256=?', (identity,)).fetchone()
    path = (SOURCE / row['path']).resolve()
    assert path.is_relative_to(SOURCE.resolve())
    data = path.read_bytes()
    assert len(data) == row['size'] and sha(data) == identity
    return data


def main():
    OUT.mkdir(mode=0o700, exist_ok=True)
    db = sqlite3.connect(f'file:{SOURCE}/catalog.sqlite?mode=ro', uri=True)
    db.row_factory = sqlite3.Row
    palette_row = db.execute('''SELECT p.* FROM palettes p JOIN resources r ON r.id=p.resource_id
        WHERE r.hash=0x4086520e''').fetchone()
    colors = np.frombuffer(blob(db, palette_row['blob']), np.uint8).reshape(256, 4)
    scene_palettes = {}
    for cursor, background_hash in FOCUS.items():
        background = db.execute('''SELECT f.*,p.blob AS palette_blob FROM decodedframes f
            JOIN palettes p ON p.id=f.palette_id WHERE f.requested_hash=?''', (int(background_hash, 16),)).fetchone()
        scene_palettes[cursor] = dict(background)
        (OUT / f'palette-{background_hash}.rgba').write_bytes(blob(db, background['palette_blob']))
        (OUT / f'room-{background_hash}.png').write_bytes(blob(db, background['png_blob']))
    rows = db.execute('''SELECT f.*,r.raw_blob,r.payload_blob FROM decodedframes f
        JOIN resources r ON r.id=f.resource_id WHERE f.width=96 AND f.height=224
        ORDER BY f.requested_hash''').fetchall()
    manifest = {'private': True, 'sourceBinding': db.execute("SELECT value FROM catalogmeta WHERE key='source-binding'").fetchone()[0],
        'palette': dict(palette_row), 'scenePalettes': scene_palettes,
        'paletteWarning': 'The three focus sheets use source-established scene palettes. Other sheets use 4086520e ONLY as a diagnostic until a scene binding is established. No live palette capture is claimed.',
        'alpha': 'straight RGBA; index 0 transparent, all other indices opaque; original palette alpha byte ignored',
        'variants': {'nearest': 'source-derived exact 4x replication', 'smooth': 'source-derived foreground-extended bicubic RGB and signed-distance alpha, no recovered detail'},
        'sheets': [], 'frames': []}
    atlas = Image.new('RGB', (12*88, ((len(rows)+11)//12)*88), '#55515a')
    atlas_draw = ImageDraw.Draw(atlas)
    for row in rows:
        resource = f"{row['requested_hash']:08x}"
        palette_hash = scene_palettes[resource]['palette_blob'] if resource in FOCUS else palette_row['blob']
        colors = np.frombuffer(blob(db, palette_hash), np.uint8).reshape(256, 4)
        folder = OUT / 'sheets' / resource
        folder.mkdir(parents=True, exist_ok=True, mode=0o700)
        indices = np.frombuffer(blob(db, row['indexed_blob']), np.uint8).reshape(224, 96)
        indexed = Image.fromarray(indices, 'P')
        indexed.putpalette(colors[:, :3].flatten().tolist())
        indexed.save(folder / 'indexed-diagnostic.png', transparency=0)
        (folder / 'indices.bin').write_bytes(indices.tobytes())
        for kind in ('raw_blob', 'payload_blob'):
            (folder / (kind + '.bin')).write_bytes(blob(db, row[kind]))
        rgba = np.concatenate((colors[indices, :3], np.where(indices[..., None] == 0, 0, 255).astype(np.uint8)), axis=2)
        image = Image.fromarray(rgba)
        image.save(folder / 'diagnostic-rgba.png')
        image.resize((384, 896), Image.Resampling.NEAREST).save(folder / 'sheet-nearest-x4.png')
        number = len(manifest['sheets'])
        ax, ay = (number % 12)*88, (number // 12)*88
        sample = image.crop((0, 128, 32, 160)).resize((64, 64), Image.Resampling.NEAREST)
        atlas.paste(sample, (ax+10, ay+20), sample)
        atlas_draw.text((ax+7, ay+3), resource, fill='white')
        manifest['sheets'].append({**dict(row), 'metadata': json.loads(row['metadata_json']),
            'directory': str(folder.relative_to(OUT)), 'exportPaletteSHA256': palette_hash,
            'paletteContext': FOCUS.get(resource, 'diagnostic-room1001-only')})
        focus = resource in FOCUS
        contact = Image.new('RGB', (3 * 144, 7 * 158), '#55515a')
        draw = ImageDraw.Draw(contact)
        for y in range(7):
            for x in range(3):
                crop = image.crop((x * 32, y * 32, (x + 1) * 32, (y + 1) * 32))
                stem = f'r{y}-f{x}'
                crop.save(folder / f'{stem}-native.png')
                if not focus:
                    continue
                nearest = upscale(crop, 'nearest')
                smooth = upscale(crop, 'bicubic-mask-sdf')
                nearest.save(folder / f'{stem}-nearest.png')
                smooth.save(folder / f'{stem}-smooth.png')
                contact.paste(nearest, (x * 144 + 8, y * 158 + 22), nearest)
                draw.text((x * 144 + 8, y * 158 + 5), stem, fill='white')
                manifest['frames'].append({'resource': resource, 'row': y, 'frame': x,
                    'sourceRect': [x*32, y*32, 32, 32], 'native': f'sheets/{resource}/{stem}-native.png',
                    'nearest': f'sheets/{resource}/{stem}-nearest.png', 'smooth': f'sheets/{resource}/{stem}-smooth.png',
                    'indexedSHA256': sha(indices[y*32:(y+1)*32, x*32:(x+1)*32].tobytes()),
                    'smoothMetrics': mask_metrics(nearest, smooth)})
        if focus:
            contact.save(folder / 'contact.png')
    manifest['aliases'] = [dict(r) for r in db.execute('SELECT * FROM aliases')]
    atlas.save(OUT / 'all-sheets-index.png')
    (OUT / 'palette-room1001.rgba').write_bytes(blob(db, palette_row['blob']))
    background = db.execute('SELECT * FROM decodedframes WHERE requested_hash=0x4086520e').fetchone()
    (OUT / 'room1001.png').write_bytes(blob(db, background['png_blob']))
    source_names = ('indices.bin', 'raw_blob.bin', 'payload_blob.bin', 'indexed-diagnostic.png', 'diagnostic-rgba.png', 'contact.png', 'sheet-nearest-x4.png')
    source_files = [p for p in (OUT / 'sheets').rglob('*') if p.is_file() and
                    (p.name in source_names or p.name.endswith(('-native.png', '-nearest.png', '-smooth.png')))]
    source_files += [p for p in OUT.iterdir() if p.is_file() and
                     (p.name.startswith('palette-') or p.name.startswith('room-') or p.name in ('room1001.png', 'all-sheets-index.png'))]
    manifest['files'] = [{'file': str(p.relative_to(OUT)), 'sha256': sha(p.read_bytes())}
                         for p in sorted(source_files)]
    (OUT / 'manifest.json').write_text(json.dumps(manifest, indent=2) + '\n')
    print(json.dumps({'sheets': len(rows), 'focusFrames': len(manifest['frames']), 'output': str(OUT)}))


if __name__ == '__main__':
    main()

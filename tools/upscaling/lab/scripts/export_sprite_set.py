#!/usr/bin/env python3
"""Export private, palette-bound sprite cases from the read-only source catalog."""
import argparse
import hashlib
import html
import json
from pathlib import Path
import sqlite3
import zipfile

import numpy as np
from PIL import Image, ImageDraw
from scipy import ndimage

from room_baselines import composite, upscale

ROOT = Path(__file__).resolve().parents[1]


def sha(data):
    return hashlib.sha256(data).hexdigest()


def load_blob(db, root, identity):
    row = db.execute('SELECT path,size FROM blobs WHERE sha256=?', (identity,)).fetchone()
    if not row:
        raise ValueError('Missing catalog blob')
    file = (root / row['path']).resolve()
    if not file.is_relative_to(root.resolve()):
        raise ValueError('Blob escaped private asset root')
    data = file.read_bytes()
    if len(data) != row['size'] or sha(data) != identity:
        raise ValueError('Source blob integrity failure')
    return data, file


def candidates(db):
    rows = db.execute('''SELECT f.*,p.blob AS palette_blob,r.payload_blob,r.raw_blob
        FROM decodedframes f JOIN resources r ON r.id=f.resource_id
        JOIN palettes p ON p.id=f.palette_id
        WHERE r.type=4 AND f.palette_status='known-embedded' AND f.png_blob IS NOT NULL
        ORDER BY f.requested_hash,f.frame_index''').fetchall()
    groups = {}
    for row in rows:
        groups.setdefault((row['resource_id'], row['list_index'], row['requested_hash']), []).append(dict(row))
    result = []
    for frames in groups.values():
        frames.sort(key=lambda r: r['frame_index'])
        eligible = [r for r in frames if 12 <= r['width'] <= 300 and 12 <= r['height'] <= 320]
        if eligible:
            # A large observed pose is easier to identify on the selection sheet.
            selected = max(eligible, key=lambda r: r['width'] * r['height'])
            selected['sequenceFrameCount'] = len(frames)
            selected['sequenceFrameIndices'] = [r['frame_index'] for r in frames]
            result.append(selected)
    return result


def source_rgba(db, root, row, transparent_indices=(0,)):
    pixels, _ = load_blob(db, root, row['indexed_blob'])
    colors, _ = load_blob(db, root, row['palette_blob'])
    if len(pixels) != row['width'] * row['height'] or len(colors) != 1024:
        raise ValueError('Unexpected indexed/palette dimensions')
    indices = np.frombuffer(pixels, np.uint8).reshape(row['height'], row['width'])
    palette = np.frombuffer(colors, np.uint8).reshape(256, 4)
    rgba = np.empty((*indices.shape, 4), np.uint8)
    rgba[:, :, :3] = palette[indices, :3]
    rgba[:, :, 3] = np.where(np.isin(indices, transparent_indices), 0, 255)
    return Image.fromarray(rgba), indices


def scan(db, root, destination):
    destination.mkdir(parents=True, exist_ok=False, mode=0o700)
    rows = candidates(db)
    catalog = []
    columns, per_page, cell_w, cell_h = 8, 64, 180, 225
    sheet = None
    for i, row in enumerate(rows):
        if i % per_page == 0:
            sheet = Image.new('RGB', (columns * cell_w, 8 * cell_h), '#25272d')
        image, _ = source_rgba(db, root, row)
        preview = image.resize((image.width * 3, image.height * 3), Image.Resampling.NEAREST)
        preview.thumbnail((cell_w - 12, cell_h - 55), Image.Resampling.NEAREST)
        x, y = (i % columns) * cell_w, ((i % per_page) // columns) * cell_h
        draw = ImageDraw.Draw(sheet)
        resource = f"{row['requested_hash']:08x}"
        draw.text((x + 5, y + 3), f"{i:03d} {resource} f{row['frame_index']}", fill='white')
        draw.text((x + 5, y + 18), f"{image.width}x{image.height} / {row['sequenceFrameCount']} frames", fill='#bac5d6')
        sheet.paste(composite(preview, '#55545c'), (x + 5, y + 43))
        catalog.append({'candidate': i, 'resource': resource, 'frame': row['frame_index'],
                        'frameId': row['id'], 'width': image.width, 'height': image.height,
                        'sequenceFrameCount': row['sequenceFrameCount']})
        if i % per_page == per_page - 1 or i == len(rows) - 1:
            sheet.save(destination / f'candidates-{i // per_page:02d}.jpg', quality=92)
    (destination / 'candidates.json').write_text(json.dumps(catalog, indent=2) + '\n')
    print(json.dumps({'directory': str(destination), 'candidates': len(rows),
                      'sheets': (len(rows) + per_page - 1) // per_page}, indent=2))


def export(db, root, selection_file, destination):
    selection = json.loads(selection_file.read_text())
    cases = selection['cases']
    if not 10 <= len(cases) <= 20:
        raise ValueError('Choose 10-20 test cases')
    resources = [case['resource'] for case in cases]
    if len(set(resources)) != len(resources):
        raise ValueError('Use distinct animation resources, not repeated frames of one lever')
    available = candidates(db)
    selected = {}
    for case in cases:
        matches = [r for r in available if f"{r['requested_hash']:08x}" == case['resource'] and r['frame_index'] == case['frame']]
        if len(matches) != 1:
            options = [(f"{r['requested_hash']:08x}", r['frame_index']) for r in available if f"{r['requested_hash']:08x}" == case['resource']]
            raise ValueError(f"Selection {case['resource']} frame {case['frame']} is ambiguous/missing; candidates: {options}")
        selected[case['resource']] = matches[0]
    destination.mkdir(parents=True, exist_ok=False, mode=0o700)
    (destination / 'inputs').mkdir(mode=0o700)
    report = {'version': 1, 'private': True,
              'sourceBinding': db.execute("SELECT value FROM catalogmeta WHERE key='source-binding'").fetchone()[0],
              'selectionSHA256': sha(selection_file.read_bytes()),
              'alphaPolicy': 'native-rgba uses index 0 transparency. input may also remove index 64 as an explicit test-only ground/shadow removal variant; this is NOT a universal engine rule.',
              'alphaEvidence': ['screen.cpp:435-439 ordinary animation skips index 0',
                                'module2800.cpp:1074-1087 enables 64->0 on slope and clears it on floor; removal is contextual'],
              'palettePolicy': 'Use each animation embedded palette without color edits. Availability verified; actual scene-active palette not runtime-validated for this set.',
              'canvasPolicy': 'Native decoded frame canvas, unflipped, no cropping/resizing; not a padded engine replacement raster.',
              'neuralInference': False, 'mediaUploaded': False, 'cases': []}
    (destination / 'selection.json').write_bytes(selection_file.read_bytes())
    sheet = Image.new('RGB', (4 * 340, ((len(cases) + 3) // 4) * 400), '#24262c')
    draw = ImageDraw.Draw(sheet)
    page = '''<!doctype html><html lang="en"><meta charset="utf-8"><meta name="viewport" content="width=device-width"><title>Private Neverhood sprite test set</title><style>body{background:#24262c;color:#eee;font:16px sans-serif;margin:24px}a{color:#9cf}img{max-width:100%;height:auto}.grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(300px,1fr));gap:16px}.card{padding:16px;background:#33353c;border-radius:8px}.preview{height:340px;display:flex;align-items:center;justify-content:center;background:repeating-conic-gradient(#56565c 0 25%,#65656c 0 50%) 0/24px 24px}.preview img{max-height:330px;image-rendering:pixelated}</style><h1>Private sprite test set</h1><p>Distinct animation resources; native inputs and non-neural 4x references. Embedded palette, index-zero cutout. Scene palette not runtime-validated. No media uploaded.</p><p><a href="contact-sheet.png">Contact sheet</a> | <a href="manifest.json">Source bindings, metadata and hashes</a></p><div class="grid">'''
    image_hashes = set()
    for i, case in enumerate(cases):
        row = selected[case['resource']]
        transparency = case.get('transparentIndices', [0])
        if transparency not in ([0], [0, 64]):
            raise ValueError('Unsupported transparency policy')
        native, _ = source_rgba(db, root, row)
        image, indices = source_rgba(db, root, row, transparency)
        identity = sha(image.tobytes())
        if identity in image_hashes:
            raise ValueError('Duplicate image in supposedly diverse test set')
        image_hashes.add(identity)
        name = f"{i+1:02d}-{case['resource']}-f{row['frame_index']:03d}"
        directory = destination / name
        directory.mkdir(mode=0o700)
        _, original_png = load_blob(db, root, row['png_blob'])
        (directory / 'source-indexed.png').write_bytes(original_png.read_bytes())
        native.save(directory / 'native-rgba.png')
        image.save(directory / 'input.png')
        image.save(destination / 'inputs' / (name + '.png'))
        # Keep color-without-mask and mask separate for future RGB-only APIs/models.
        rgba = np.asarray(image)
        visible = rgba[:, :, 3] > 0
        nearest = ndimage.distance_transform_edt(~visible, return_distances=False, return_indices=True)
        rgb = rgba[:, :, :3].copy()
        rgb[~visible] = rgb[tuple(nearest[:, ~visible])]
        Image.fromarray(rgb).save(directory / 'input-rgb.png')
        image.getchannel('A').save(directory / 'input-alpha.png')
        outputs = {'nearest-x4.png': upscale(image, 'nearest'),
                   'bicubic-x4.png': upscale(image, 'bicubic-mask-bicubic')}
        for file, result in outputs.items():
            result.save(directory / file)
        record = {'id': name, 'label': case['label'], 'features': case['features'],
                  'labelEvidence': 'visual selection contact sheet, not an engine location assignment',
                  'resource': case['resource'], 'frameId': row['id'], 'frameIndex': row['frame_index'],
                  'listIndex': row['list_index'], 'resourceId': row['resource_id'],
                  'nativeSize': [image.width, image.height], 'targetSize': [image.width * 4, image.height * 4],
                  'sequenceFrameCount': row['sequenceFrameCount'], 'metadata': json.loads(row['metadata_json']),
                  'sourceIndexedSHA256': row['indexed_blob'], 'sourcePNGSHA256': row['png_blob'],
                  'sourcePayloadSHA256': row['payload_blob'], 'sourceRawSHA256': row['raw_blob'],
                  'paletteSHA256': row['palette_blob'], 'paletteStatus': row['palette_status'],
                  'transparentIndices': transparency,
                  'groundRemovalIsTestOnly': transparency == [0, 64],
                  'removedGroundPixels': int((indices == 64).sum()) if transparency == [0, 64] else 0,
                  'visiblePixels': int((~np.isin(indices, transparency)).sum()), 'files': []}
        for file in sorted(directory.iterdir()):
            record['files'].append({'file': str(file.relative_to(destination)), 'sha256': sha(file.read_bytes())})
        report['cases'].append(record)
        preview = image.resize((image.width * 4, image.height * 4), Image.Resampling.NEAREST)
        preview.thumbnail((320, 330), Image.Resampling.LANCZOS)
        x, y = (i % 4) * 340 + 10, (i // 4) * 400
        draw.text((x, y + 6), f"{i+1:02d} {case['label']}", fill='white')
        draw.text((x, y + 22), f"{case['resource']} / {image.width}x{image.height}", fill='#bac5d6')
        sheet.paste(composite(preview, '#55565c'), (x, y + 54))
        label = html.escape(case['label'])
        page += f'<section class="card"><h2>{i+1:02d} {label}</h2><p>{case["resource"]}, frame {row["frame_index"]}, {image.width}x{image.height}</p><div class="preview"><img src="{name}/input.png" style="width:{image.width*4}px" alt="{label}"></div><p>{html.escape(", ".join(case["features"]))}</p><p><a href="{name}/input.png">Test RGBA</a> | <a href="{name}/input-alpha.png">Alpha</a> | <a href="{name}/source-indexed.png">Original indexed PNG</a></p><p><a href="{name}/nearest-x4.png">Nearest 4x</a> | <a href="{name}/bicubic-x4.png">Bicubic 4x</a></p>'
        alpha_note = 'Test input removes index 64 ground/shadow; native-rgba preserves it.' if transparency == [0, 64] else 'Test input preserves index-zero cutout.'
        page += f'<p>{alpha_note} <a href="{name}/native-rgba.png">Native cutout</a></p></section>'
    page += '</div><p><a href="sprite-test-set.zip">Complete private test set ZIP</a></p></html>'
    sheet.save(destination / 'contact-sheet.png')
    (destination / 'index.html').write_text(page)
    (destination / 'manifest.json').write_text(json.dumps(report, indent=2) + '\n')
    files = [file for file in sorted(destination.rglob('*')) if file.is_file()]
    with zipfile.ZipFile(destination / 'sprite-test-set.zip', 'w', compression=zipfile.ZIP_DEFLATED) as archive:
        for file in files:
            archive.write(file, file.relative_to(destination))
    print(json.dumps({'directory': str(destination), 'distinctSprites': len(cases),
                      'perCaseFiles': 7, 'neuralInference': False}, indent=2))


def verify(db, root, directory):
    report = json.loads((directory / 'manifest.json').read_text())
    assert 10 <= len(report['cases']) <= 20
    assert len({c['resource'] for c in report['cases']}) == len(report['cases'])
    for case in report['cases']:
        row = dict(db.execute('SELECT f.*,p.blob AS palette_blob FROM decodedframes f JOIN palettes p ON p.id=f.palette_id WHERE f.id=?', (case['frameId'],)).fetchone())
        expected, indices = source_rgba(db, root, row, case['transparentIndices'])
        files = {Path(f['file']).name: f for f in case['files']}
        for file in case['files']:
            target = (directory / file['file']).resolve()
            assert target.is_relative_to(directory.resolve()) and sha(target.read_bytes()) == file['sha256']
        input_image = Image.open(directory / files['input.png']['file']).convert('RGBA')
        assert input_image.tobytes() == expected.tobytes() and list(input_image.size) == case['nativeSize']
        assert case['metadata'] == json.loads(row['metadata_json'])
        assert case['sourceIndexedSHA256'] == row['indexed_blob'] and case['paletteSHA256'] == row['palette_blob']
        native = Image.open(directory / files['native-rgba.png']['file']).convert('RGBA')
        assert native.tobytes() == source_rgba(db, root, row)[0].tobytes()
        assert (directory / 'inputs' / (case['id'] + '.png')).read_bytes() == (directory / files['input.png']['file']).read_bytes()
        for name, variant in [('nearest-x4.png', 'nearest'), ('bicubic-x4.png', 'bicubic-mask-bicubic')]:
            image = Image.open(directory / files[name]['file']).convert('RGBA')
            assert list(image.size) == case['targetSize']
            assert image.tobytes() == upscale(expected, variant).tobytes()
        alpha = Image.open(directory / files['input-alpha.png']['file'])
        assert np.array_equal(np.asarray(alpha), np.where(np.isin(indices, case['transparentIndices']), 0, 255))
    with zipfile.ZipFile(directory / 'sprite-test-set.zip') as archive:
        assert archive.testzip() is None
        for name in archive.namelist():
            assert not Path(name).is_absolute() and '..' not in Path(name).parts
            assert archive.read(name) == (directory / name).read_bytes()
    print(json.dumps({'verifiedSprites': len(report['cases']), 'verifiedFiles': sum(len(c['files']) for c in report['cases']),
                      'sourcePixelsAndAlphaMatch': True}, indent=2))


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--source-root', type=Path, default=ROOT.parents[2])
    action = parser.add_mutually_exclusive_group(required=True)
    action.add_argument('--scan', action='store_true')
    action.add_argument('--selection', type=Path)
    action.add_argument('--verify', action='store_true')
    parser.add_argument('--name', default='sprites-v1')
    args = parser.parse_args()
    if not args.name or any(c not in 'abcdefghijklmnopqrstuvwxyz0123456789-_' for c in args.name):
        parser.error('Use a simple lowercase output name')
    root = args.source_root.resolve() / 'private-assets'
    base = (ROOT / 'data/sprite-tests').resolve()
    if not base.is_relative_to((ROOT / 'data').resolve()):
        raise ValueError('Output must stay under private data/')
    with sqlite3.connect(f'file:{root / "catalog.sqlite"}?mode=ro', uri=True) as db:
        db.row_factory = sqlite3.Row
        if args.scan:
            scan(db, root, base / args.name)
        elif args.verify:
            verify(db, root, base / args.name)
        else:
            export(db, root, args.selection, base / args.name)


if __name__ == '__main__':
    main()

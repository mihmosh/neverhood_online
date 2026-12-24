#!/usr/bin/env python3
"""CPU-only 4x reference images and alpha experiments; never calls a model/API."""
import argparse
import hashlib
import html
import json
import platform
import time
from pathlib import Path

import numpy as np
import PIL
from PIL import Image, ImageDraw, features
import scipy
from scipy import ndimage

ROOT = Path(__file__).resolve().parents[1]
SCALE = 4
VARIANTS = ('nearest', 'bicubic-mask-nearest', 'bicubic-mask-bicubic', 'bicubic-mask-sdf')


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def upscale(image, variant):
    """Straight-alpha sRGB-encoded RGB; extend foreground before bicubic filtering."""
    if variant not in VARIANTS:
        raise ValueError('Unknown baseline variant')
    image = image.convert('RGBA')
    size = (image.width * SCALE, image.height * SCALE)
    if variant == 'nearest':
        return image.resize(size, Image.Resampling.NEAREST)
    source = np.asarray(image)
    alpha = source[:, :, 3]
    if variant == 'bicubic-mask-sdf' and not np.isin(alpha, [0, 255]).all():
        raise ValueError('SDF experiment requires a binary source mask')
    visible = alpha > 0
    if not visible.any():
        return Image.new('RGBA', size)
    rgb = source[:, :, :3].copy()
    if not visible.all():
        indices = ndimage.distance_transform_edt(~visible, return_distances=False, return_indices=True)
        rgb[~visible] = rgb[tuple(indices[:, ~visible])]
    result = Image.fromarray(rgb).resize(size, Image.Resampling.BICUBIC).convert('RGBA')
    mask = Image.fromarray(alpha)
    if variant == 'bicubic-mask-nearest':
        mask = mask.resize(size, Image.Resampling.NEAREST)
    elif variant == 'bicubic-mask-bicubic':
        mask = mask.resize(size, Image.Resampling.BICUBIC)
    elif visible.all():
        mask = Image.new('L', size, 255)
    else:
        # An explicit outside border makes contours at canvas edges well-defined.
        inside = np.pad(visible, 1)
        signed = ndimage.distance_transform_edt(inside) - ndimage.distance_transform_edt(~inside)
        field = Image.fromarray(signed.astype(np.float32), mode='F')
        field = field.resize((field.width * SCALE, field.height * SCALE), Image.Resampling.BICUBIC)
        field = np.asarray(field)[SCALE:-SCALE, SCALE:-SCALE]
        mask = Image.fromarray(np.rint(np.clip(0.5 + field * SCALE, 0, 1) * 255).astype(np.uint8))
    result.putalpha(mask)
    return result


def mask_metrics(reference, candidate):
    reference = np.asarray(reference.getchannel('A')) >= 128
    alpha = np.asarray(candidate.getchannel('A'))
    candidate = alpha >= 128
    union = (reference | candidate).sum()
    edge_a = reference ^ ndimage.binary_erosion(reference)
    edge_b = candidate ^ ndimage.binary_erosion(candidate)
    distances = []
    if edge_a.any() and edge_b.any():
        distances = np.concatenate((ndimage.distance_transform_edt(~edge_a)[edge_b],
                                    ndimage.distance_transform_edt(~edge_b)[edge_a]))
    def topology(mask):
        components = ndimage.label(mask)[1]
        holes = ndimage.label(ndimage.binary_fill_holes(mask) & ~mask)[1]
        return {'components': int(components), 'holes': int(holes)}
    return {'iou_vs_nearest': float((reference & candidate).sum() / union) if union else 1.0,
            'area_delta_pixels': int(candidate.sum()) - int(reference.sum()),
            'soft_alpha_pixels': int(((alpha > 0) & (alpha < 255)).sum()),
            'boundary_max_output_px': float(np.max(distances)) if len(distances) else None,
            'boundary_p95_output_px': float(np.percentile(distances, 95)) if len(distances) else None,
            'reference_topology': topology(reference), 'candidate_topology': topology(candidate)}


def composite(sprite, color):
    background = Image.new('RGBA', sprite.size, color)
    return Image.alpha_composite(background, sprite).convert('RGB')


def verify(base, name):
    destination = base / name
    manifest_path = base / 'inputs/manifest.json'
    inputs = json.loads(manifest_path.read_text())
    report = json.loads((destination / 'manifest.json').read_text())
    if digest(manifest_path) != report['inputManifestSHA256']:
        raise ValueError('Input manifest changed')
    sources = {(e['resource'], e['frame']): e for e in inputs['entries']}
    seen = set()
    summaries = {}
    for record in report['entries']:
        key = (record['resource'], record['frame'])
        source = sources[key]
        file = (destination / record['file']).resolve()
        if not file.is_relative_to(destination.resolve()) or digest(file) != record['sha256']:
            raise ValueError('Output path/hash mismatch')
        source_path = base / 'inputs' / source['file']
        if digest(source_path) != source['sha256'] or record['inputSHA256'] != source['sha256']:
            raise ValueError('Source pixels changed')
        image = Image.open(file).convert('RGBA')
        if image.size != (source['width'] * SCALE, source['height'] * SCALE):
            raise ValueError('Invalid 4x dimensions')
        if record['metadata'] != source['metadata'] or record['placement'] != source['placement']:
            raise ValueError('Frame metadata or placement changed')
        identity = (*key, record['variant'])
        if identity in seen:
            raise ValueError('Duplicate output binding')
        seen.add(identity)
        reference = Image.open(source_path).convert('RGBA').resize(image.size, Image.Resampling.NEAREST)
        if record['variant'] == 'nearest' and reference.tobytes() != image.tobytes():
            raise ValueError('Nearest is not exact pixel replication')
        if record['variant'] == 'bicubic-mask-nearest' and reference.getchannel('A').tobytes() != image.getchannel('A').tobytes():
            raise ValueError('Nearest alpha changed')
        if source['alpha'] != 'opaque':
            metrics = mask_metrics(reference, image)
            if metrics != record['metrics']:
                raise ValueError('Mask metrics mismatch')
            summaries.setdefault(record['variant'], []).append(metrics)
    expected = {(e['resource'], e['frame'], v) for e in inputs['entries']
                for v in (VARIANTS[:2] if e['alpha'] == 'opaque' else VARIANTS)}
    if seen != expected:
        raise ValueError('Missing or extra resource frames')
    for artifact in report['artifacts']:
        file = (destination / artifact['file']).resolve()
        if not file.is_relative_to(destination.resolve()) or digest(file) != artifact['sha256']:
            raise ValueError('Review artifact hash mismatch')
    with Image.open(destination / 'animation-comparison.webp') as animation:
        if animation.n_frames != 12:
            raise ValueError('Animation lost resource frames')
        for i, source in enumerate(e for e in inputs['entries'] if e['alpha'] != 'opaque'):
            animation.seek(i)
            animation.load()
            if animation.info['duration'] != source['metadata']['durationTicks'] * inputs['previewTiming']['tickMilliseconds']:
                raise ValueError('Nominal animation timing changed')
    summary = {variant: {'minIoU': round(min(m['iou_vs_nearest'] for m in rows), 6),
                         'maxEdgeShiftOutputPx': max(m['boundary_max_output_px'] for m in rows),
                         'topologyChangedFrames': sum(m['reference_topology'] != m['candidate_topology'] for m in rows)}
               for variant, rows in summaries.items()}
    print(json.dumps({'verifiedPNGs': len(seen), 'verifiedAnimationFrames': 12,
                      'nominalDurationMs': sum(e['metadata']['durationTicks'] for e in inputs['entries'] if e['metadata']) * 41,
                      'alphaDiagnostics': summary}, indent=2))


def main():
    parser = argparse.ArgumentParser()
    action = parser.add_mutually_exclusive_group()
    action.add_argument('--run', default='baseline-v1')
    action.add_argument('--verify')
    args = parser.parse_args()
    name = args.verify if args.verify is not None else args.run
    if not name or any(c not in 'abcdefghijklmnopqrstuvwxyz0123456789-_' for c in name):
        parser.error('Use a lowercase run name without path separators')
    base = (ROOT / 'data/room-baselines').resolve()
    if not base.is_relative_to((ROOT / 'data').resolve()):
        raise ValueError('Private output must stay under data/')
    if args.verify is not None:
        verify(base, name)
        return
    inputs = base / 'inputs'
    manifest_path = inputs / 'manifest.json'
    manifest = json.loads(manifest_path.read_text())
    destination = base / name
    if destination.exists():
        raise FileExistsError(f'Preserve previous runs; choose another --run: {destination}')
    started = time.monotonic()
    destination.mkdir(mode=0o700)
    if not features.check('webp_anim'):
        raise RuntimeError('Pillow needs animated WebP support')
    report = {'private': True, 'inputManifestSHA256': digest(manifest_path),
              'sourceBinding': manifest['sourceBinding'], 'scale': SCALE,
              'versions': {'python': platform.python_version(), 'pillow': PIL.__version__,
                           'numpy': np.__version__, 'scipy': scipy.__version__},
              'settings': {'rgb': 'sRGB-encoded bicubic; no linear-light conversion or sharpening',
                           'edgeExtension': 'nearest nontransparent source pixel across transparent canvas',
                           'sdf': 'inside EDT minus outside EDT, bicubic field, coverage clip(0.5+4*distance)',
                           'alpha': 'straight; derived alpha clipped to original engine draw rectangle',
                           'metrics': 'diagnostics against nearest, not quality acceptance or ground truth',
                           'timing': manifest['previewTiming'], 'neuralInference': False, 'upload': False},
              'entries': [], 'artifacts': []}
    images = {}
    for entry in manifest['entries']:
        source_path = (inputs / entry['file']).resolve()
        if not source_path.is_relative_to(inputs.resolve()) or digest(source_path) != entry['sha256']:
            raise ValueError('Input path or SHA256 mismatch')
        source = Image.open(source_path).convert('RGBA')
        if source.size != (entry['width'], entry['height']):
            raise ValueError('Input dimensions mismatch')
        variants = VARIANTS[:2] if entry['alpha'] == 'opaque' else VARIANTS
        reference = upscale(source, 'nearest')
        for variant in variants:
            image = upscale(source, variant)
            placement = entry['placement']
            if entry['alpha'] != 'opaque':
                alpha = np.asarray(image.getchannel('A')).copy()
                alpha[placement['height'] * SCALE:, :] = 0
                alpha[:, placement['width'] * SCALE:] = 0
                image.putalpha(Image.fromarray(alpha))
            file = Path(variant) / entry['file']
            (destination / file).parent.mkdir(exist_ok=True)
            image.save(destination / file)
            decoded = Image.open(destination / file).convert('RGBA')
            if decoded.size != reference.size or decoded.tobytes() != image.tobytes():
                raise ValueError('Saved PNG contract failure')
            record = {'file': str(file), 'sha256': digest(destination / file),
                      'inputSHA256': entry['sha256'], 'resource': entry['resource'], 'frame': entry['frame'],
                      'job': entry['job'], 'runtimeKey': entry['runtimeKey'], 'metadata': entry['metadata'],
                      'placement': placement, 'size': list(image.size), 'variant': variant,
                      'metrics': mask_metrics(reference, image) if entry['alpha'] != 'opaque' else None}
            report['entries'].append(record)
            images[(entry['resource'], entry['frame'], variant)] = image

    sprites = [e for e in manifest['entries'] if e['alpha'] != 'opaque']
    if [e['frame'] for e in sprites] != list(range(12)):
        raise ValueError('Expected all 12 lever frames, without deduplication')
    background = images[('4086520e', 0, 'bicubic-mask-nearest')]
    # The room composite uses the engine's per-frame drawOffset/flip placement.
    # Other room layers and dynamic actors are deliberately absent.
    review_frames = []
    for entry in sprites:
        panel = Image.new('RGB', (4 * 340, 535), '#24252a')
        draw = ImageDraw.Draw(panel)
        for col, variant in enumerate(VARIANTS):
            sprite = images[(entry['resource'], entry['frame'], variant)]
            x = col * 340 + 12
            draw.text((x, 8), variant, fill='white')
            draw.text((x, 24), f"Frame {entry['frame']:03d}", fill='white')
            panel.paste(composite(sprite, '#eeeeee'), (x, 43))
            # Fixed room region keeps animation anchored rather than recentering each pose.
            room = background.copy()
            p = entry['placement']
            clipped = sprite.crop((0, 0, p['width'] * SCALE, p['height'] * SCALE))
            room.alpha_composite(clipped, (p['x'] * SCALE, p['y'] * SCALE))
            # A larger lever-centered crop, reduced only for the diagnostic overview.
            crop = room.crop((0, 280 * SCALE, 150 * SCALE, 390 * SCALE)).convert('RGB')
            crop.thumbnail((316, 180), Image.Resampling.LANCZOS)
            panel.paste(crop, (x, 342))
        review_frames.append(panel)
    durations = [entry['metadata']['durationTicks'] * manifest['previewTiming']['tickMilliseconds'] for entry in sprites]
    review_frames[0].save(destination / 'animation-comparison.webp', save_all=True,
                          append_images=review_frames[1:], duration=durations, loop=0, lossless=True)
    review_frames[0].save(destination / 'comparison-frame-000.png')
    for color_name, color in [('light', '#eeeeee'), ('dark', '#14141a'), ('magenta', '#bf38a9')]:
        width, height = 4 * 310, len(sprites) * 320
        sheet = Image.new('RGB', (width, height), '#28292c')
        draw = ImageDraw.Draw(sheet)
        for row, entry in enumerate(sprites):
            for col, variant in enumerate(VARIANTS):
                x, y = col * 310 + 8, row * 320
                draw.text((x, y + 3), f"{entry['frame']:03d} {variant}", fill='white')
                sheet.paste(composite(images[(entry['resource'], entry['frame'], variant)], color), (x, y + 23))
        sheet.save(destination / f'sprites-{color_name}.png')

    page = '''<!doctype html><html lang="en"><meta charset="utf-8"><meta name="viewport" content="width=device-width">
<title>Neverhood room baselines - private</title><style>body{background:#22232a;color:#eee;font:16px sans-serif;margin:24px}a{color:#9dcfff}img{max-width:100%;height:auto}summary{cursor:pointer;padding:12px}table{border-collapse:collapse}td,th{padding:8px;border:1px solid #666}</style>
<h1>Private 4x baseline comparison</h1><p>No neural model or API. RGB: nearest/bicubic. Alpha: nearest/bicubic/SDF.</p>
<p>Animation: all 12 resource frames with nominal metadata durations (41 ms/tick), not captured gameplay. Room crops omit other layers and actors.</p>
<p><a href="manifest.json">Hashes, settings and metrics</a></p><h2>Animated comparison</h2>
<img src="animation-comparison.webp" alt="Four baseline variants, animated lever and room crops">
<h2>Background</h2><p>Both files are exactly 2560x1920. No generated detail.</p>
'''
    for variant in VARIANTS[:2]:
        file = f'{variant}/4086520e-000.png'
        page += f'<details><summary>{variant}</summary><a href="{file}">Full-size PNG</a><br><img src="{file}" alt="{variant} room background"></details>'
    page += '<h2>All sprite frames at exact 4x</h2>'
    for color_name in ['light', 'dark', 'magenta']:
        page += f'<details><summary>{color_name} background</summary><img src="sprites-{color_name}.png" alt="All twelve frames on {color_name}"></details>'
    page += '<h2>Alpha diagnostics, relative to nearest</h2><p>Not a quality ranking. Distances are output pixels. No pass thresholds have been selected.</p><table><tr><th>Frame</th><th>Variant</th><th>IoU</th><th>Max edge shift</th><th>Soft alpha pixels</th><th>Components / holes</th></tr>'
    for record in report['entries']:
        m = record['metrics']
        if m is not None:
            topology = m['candidate_topology']
            page += f"<tr><td>{record['frame']}</td><td>{html.escape(record['variant'])}</td><td>{m['iou_vs_nearest']:.4f}</td><td>{m['boundary_max_output_px']}</td><td>{m['soft_alpha_pixels']}</td><td>{topology['components']} / {topology['holes']}</td></tr>"
    page += '</table></html>'
    (destination / 'index.html').write_text(page)
    for file in sorted(destination.rglob('*')):
        if file.is_file():
            report['artifacts'].append({'file': str(file.relative_to(destination)), 'sha256': digest(file)})
    report['elapsedSeconds'] = round(time.monotonic() - started, 3)
    (destination / 'manifest.json').write_text(json.dumps(report, indent=2) + '\n')
    print(json.dumps({'directory': str(destination), 'pngCandidates': len(report['entries']),
                      'frames': len(sprites), 'elapsedSeconds': report['elapsedSeconds']}, indent=2))


if __name__ == '__main__':
    main()

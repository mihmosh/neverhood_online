#!/usr/bin/env python3
"""Small CPU-only RealESRNet/RealESRGAN experiment, without external media transfer."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import time
import urllib.request

import numpy as np
from PIL import Image, ImageDraw
from scipy import ndimage
import torch
from torch import nn
from torch.nn import functional as F

from room_baselines import composite, mask_metrics, upscale
from structural_sprite import lever_mask

ROOT = Path(__file__).resolve().parents[1]
MODEL_URLS = {
    'RealESRNet_x4plus': 'https://github.com/xinntao/Real-ESRGAN/releases/download/v0.1.1/RealESRNet_x4plus.pth',
    'RealESRGAN_x4plus': 'https://github.com/xinntao/Real-ESRGAN/releases/download/v0.1.0/RealESRGAN_x4plus.pth',
}

# Inference-only x4 adaptation of BasicSR RRDBNet, Copyright 2018-2022 BasicSR Authors.
# Apache-2.0: https://github.com/XPixelGroup/BasicSR/blob/8d56e3a045f9fb3e1d8872f92ee4a4f07f886b0a/LICENSE.txt
# Changes: fixed released x4 dimensions, no registry/training/initialization helpers.
class ResidualDenseBlock(nn.Module):
    def __init__(self):
        super().__init__()
        for i in range(1, 6):
            setattr(self, f'conv{i}', nn.Conv2d(64 + (i - 1) * 32, 32 if i < 5 else 64, 3, 1, 1))

    def forward(self, x):
        features = [x]
        for i in range(1, 5):
            features.append(F.leaky_relu(getattr(self, f'conv{i}')(torch.cat(features, 1)), .2, inplace=True))
        return self.conv5(torch.cat(features, 1)) * .2 + x


class RRDB(nn.Module):
    def __init__(self):
        super().__init__()
        self.rdb1 = ResidualDenseBlock()
        self.rdb2 = ResidualDenseBlock()
        self.rdb3 = ResidualDenseBlock()

    def forward(self, x):
        return self.rdb3(self.rdb2(self.rdb1(x))) * .2 + x


class RRDBNet(nn.Module):
    def __init__(self):
        super().__init__()
        self.conv_first = nn.Conv2d(3, 64, 3, 1, 1)
        self.body = nn.Sequential(*(RRDB() for _ in range(23)))
        self.conv_body = nn.Conv2d(64, 64, 3, 1, 1)
        self.conv_up1 = nn.Conv2d(64, 64, 3, 1, 1)
        self.conv_up2 = nn.Conv2d(64, 64, 3, 1, 1)
        self.conv_hr = nn.Conv2d(64, 64, 3, 1, 1)
        self.conv_last = nn.Conv2d(64, 3, 3, 1, 1)

    def forward(self, x):
        first = self.conv_first(x)
        x = first + self.conv_body(self.body(first))
        x = F.leaky_relu(self.conv_up1(F.interpolate(x, scale_factor=2, mode='nearest')), .2, inplace=True)
        x = F.leaky_relu(self.conv_up2(F.interpolate(x, scale_factor=2, mode='nearest')), .2, inplace=True)
        return self.conv_last(F.leaky_relu(self.conv_hr(x), .2, inplace=True))


def sha(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def download_models():
    directory = ROOT / 'data/room-baselines/models'
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    urls = {**{name + '.pth': url for name, url in MODEL_URLS.items()},
            'RealESRGAN-LICENSE.txt': 'https://raw.githubusercontent.com/xinntao/Real-ESRGAN/master/LICENSE',
            'BasicSR-LICENSE.txt': 'https://raw.githubusercontent.com/XPixelGroup/BasicSR/8d56e3a045f9fb3e1d8872f92ee4a4f07f886b0a/LICENSE.txt',
            'official-rrdbnet_arch.py': 'https://raw.githubusercontent.com/XPixelGroup/BasicSR/8d56e3a045f9fb3e1d8872f92ee4a4f07f886b0a/basicsr/archs/rrdbnet_arch.py'}
    records = []
    for name, url in urls.items():
        file = directory / name
        if not file.exists():
            print(f'Downloading public artifact: {name}', flush=True)
            request = urllib.request.Request(url, headers={'User-Agent': 'Neverhood-private-SR-research/1.0'})
            with urllib.request.urlopen(request, timeout=60) as response:
                data = response.read()
            file.write_bytes(data)
        records.append({'file': name, 'url': url, 'sha256': sha(file), 'size': file.stat().st_size})
    (directory / 'provenance.json').write_text(json.dumps({'artifacts': records,
        'licenseNote': 'Recorded upstream code licenses; no separate checkpoint-specific license assertion. Private research only.',
        'mediaUploaded': False}, indent=2) + '\n')
    return directory


def infer(model, rgb):
    tensor = torch.from_numpy(np.asarray(rgb).astype(np.float32).transpose(2, 0, 1).copy() / 255).unsqueeze(0)
    # Symmetric context on all sides, cropped exactly after native x4 inference.
    tensor = F.pad(tensor, (8, 8, 8, 8), mode='reflect')
    with torch.inference_mode():
        output = model(tensor)[0, :, 32:-32, 32:-32].clamp(0, 1).numpy().transpose(1, 2, 0)
    return Image.fromarray(np.rint(output * 255).astype(np.uint8))


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--download', action='store_true')
    parser.add_argument('--run', default='neural-v1')
    parser.add_argument('--frames', type=int, choices=[1, 12], default=12)
    args = parser.parse_args()
    if not args.run or any(c not in 'abcdefghijklmnopqrstuvwxyz0123456789-_' for c in args.run):
        parser.error('Invalid run name')
    if args.download:
        download_models()
        return
    torch.set_num_threads(4)
    torch.set_num_interop_threads(1)
    torch.manual_seed(0)
    torch.use_deterministic_algorithms(True)
    base = ROOT / 'data/room-baselines'
    output = base / args.run
    output.mkdir(mode=0o700, exist_ok=False)
    manifest_file = base / 'inputs/manifest.json'
    manifest = json.loads(manifest_file.read_text())
    entries = [e for e in manifest['entries'] if e['alpha'] != 'opaque'][:args.frames]
    provenance = json.loads((base / 'models/provenance.json').read_text())
    expected_hashes = {a['file']: a['sha256'] for a in provenance['artifacts']}
    variants = ['old-sdf', 'straight-shaft', 'esrnet-neural-alpha', 'esrgan-neural-alpha', 'esrgan-straight-alpha']
    results = {}
    report = {'private': True, 'inputManifestSHA256': sha(manifest_file), 'torch': torch.__version__,
              'device': 'cpu', 'precision': 'float32', 'threads': 4, 'padding': '8 source pixels reflect, crop 32 output pixels',
              'modelProvenance': provenance, 'scriptSHA256': sha(Path(__file__)), 'entries': [],
              'note': 'Neural alpha is RGB SR applied to a replicated grayscale mask; not a native segmentation model. Straight-shaft is lever-specific, not a general method.',
              'mediaUploaded': False, 'cudaUsed': False, 'previewTiming': manifest['previewTiming']}
    started = time.monotonic()
    for entry in entries:
        source_path = base / 'inputs' / entry['file']
        if sha(source_path) != entry['sha256']:
            raise ValueError('Input hash mismatch')
        source = Image.open(source_path).convert('RGBA')
        mask, fit = lever_mask(source)
        old = upscale(source, 'bicubic-mask-sdf')
        straight = old.copy()
        straight.putalpha(mask)
        results[(entry['frame'], 'old-sdf')] = old
        results[(entry['frame'], 'straight-shaft')] = straight
        entry['_fit'] = fit
        print(f"Fitted straight shaft: frame {entry['frame']:03d}", flush=True)
    for name, short in [('RealESRNet_x4plus', 'esrnet'), ('RealESRGAN_x4plus', 'esrgan')]:
        checkpoint = base / 'models' / (name + '.pth')
        if sha(checkpoint) != expected_hashes[checkpoint.name]:
            raise ValueError('Checkpoint provenance hash mismatch')
        model = RRDBNet().eval().cpu()
        weights = torch.load(checkpoint, map_location='cpu', weights_only=True)
        model.load_state_dict(weights.get('params_ema', weights.get('params')), strict=True)
        for entry in entries:
            tick = time.monotonic()
            source = Image.open(base / 'inputs' / entry['file']).convert('RGBA')
            rgba = np.asarray(source)
            visible = rgba[:, :, 3] > 0
            indices = ndimage.distance_transform_edt(~visible, return_distances=False, return_indices=True)
            rgb = rgba[:, :, :3].copy()
            rgb[~visible] = rgb[tuple(indices[:, ~visible])]
            color = infer(model, Image.fromarray(rgb)).convert('RGBA')
            # Test the official wrapper's general idea: process alpha separately as RGB.
            alpha_rgb = Image.merge('RGB', (source.getchannel('A'),) * 3)
            alpha = infer(model, alpha_rgb).convert('L')
            p = entry['placement']
            alpha = np.asarray(alpha).copy()
            alpha[p['height'] * 4:, :] = 0
            alpha[:, p['width'] * 4:] = 0
            color.putalpha(Image.fromarray(alpha))
            results[(entry['frame'], short + '-neural-alpha')] = color
            if short == 'esrgan':
                straight = color.copy()
                straight.putalpha(results[(entry['frame'], 'straight-shaft')].getchannel('A'))
                results[(entry['frame'], 'esrgan-straight-alpha')] = straight
            print(f"{name} frame {entry['frame']:03d}: {time.monotonic()-tick:.2f}s (RGB + mask)", flush=True)
    animation = []
    for entry in entries:
        source = Image.open(base / 'inputs' / entry['file']).convert('RGBA')
        reference = upscale(source, 'nearest')
        board = Image.new('RGB', (5 * 320, 640), '#25262b')
        draw = ImageDraw.Draw(board)
        for col, variant in enumerate(variants):
            image = results[(entry['frame'], variant)]
            directory = output / variant
            directory.mkdir(exist_ok=True)
            file = directory / entry['file']
            image.save(file)
            metrics = mask_metrics(reference, image)
            report['entries'].append({'variant': variant, 'frame': entry['frame'],
                'inputSHA256': entry['sha256'], 'file': str(file.relative_to(output)), 'sha256': sha(file),
                'metadata': entry['metadata'], 'placement': entry['placement'], 'metrics': metrics,
                'structuralFit': entry['_fit'] if 'straight' in variant else None})
            x = col * 320 + 8
            draw.text((x, 8), f"{variant} / {entry['frame']:03d}", fill='white')
            board.paste(composite(image, '#eeeeee'), (x, 30))
            board.paste(composite(image, '#15151b'), (x, 335))
        board.save(output / f"comparison-{entry['frame']:03d}.png")
        animation.append(board)
    durations = [e['metadata']['durationTicks'] * 41 for e in entries]
    animation[0].save(output / 'animation.webp', save_all=True, append_images=animation[1:],
                      lossless=True, loop=0, duration=durations)
    # Magnify the same fixed central shaft area; no per-variant alignment or warping.
    entry = entries[0]
    detail = Image.new('RGB', (5 * 320, 400), '#25262b')
    draw = ImageDraw.Draw(detail)
    for col, variant in enumerate(variants):
        image = results[(entry['frame'], variant)]
        crop = composite(image, '#eeeeee').crop((48, 92, 152, 196)).resize((312, 312), Image.Resampling.NEAREST)
        detail.paste(crop, (col * 320 + 4, 36))
        draw.text((col * 320 + 4, 8), variant, fill='white')
    detail.save(output / 'shaft-detail.png')
    report['elapsedSeconds'] = round(time.monotonic() - started, 3)
    report['processPeakRssKiB'] = __import__('resource').getrusage(__import__('resource').RUSAGE_SELF).ru_maxrss
    (output / 'manifest.json').write_text(json.dumps(report, indent=2) + '\n')
    (output / 'index.html').write_text('''<!doctype html><html lang="en"><meta charset="utf-8"><meta name="viewport" content="width=device-width"><title>Private neural sprite test</title><style>body{background:#25262b;color:#eee;font:16px sans-serif;margin:20px}img{max-width:100%}a{color:#9cf}</style><h1>Lever: structural reconstruction versus neural SR</h1><p>CPU-only, native x4. Columns: old SDF; straight-shaft fit; RealESRNet RGB+neural alpha; RealESRGAN RGB+neural alpha; RealESRGAN RGB+straight alpha.</p><p>Straight-shaft is an explicit shape assumption for this lever, not a general sprite algorithm. Animation uses nominal resource timing, not recorded gameplay.</p><a href="manifest.json">Settings, hashes and diagnostics</a><h2>Animation</h2><img src="animation.webp"><h2>Shaft detail, further magnified 3x with nearest</h2><img src="shaft-detail.png"><h2>Frame zero at native 4x</h2><img src="comparison-000.png"></html>''')
    print(json.dumps({'directory': str(output), 'frames': len(entries), 'variants': len(variants),
                      'seconds': report['elapsedSeconds'], 'peakRssKiB': report['processPeakRssKiB']}, indent=2))


if __name__ == '__main__':
    main()

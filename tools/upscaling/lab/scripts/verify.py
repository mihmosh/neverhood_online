#!/usr/bin/env python3
"""Verify pilot preservation against the original decoded RGB frames."""
import argparse
import hashlib
import json
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def rgb(path):
    return subprocess.check_output(['ffmpeg', '-v', 'error', '-i', str(path), '-map', '0:v:0',
                                    '-an', '-pix_fmt', 'rgb24', '-f', 'rawvideo', '-'])


parser = argparse.ArgumentParser(description=__doc__)
parser.add_argument('--shot', action='append', help='Verify only this resource hash (repeatable).')
args = parser.parse_args()
paths = sorted((ROOT / 'data/locations').glob('*/*/manifest.json'))
if args.shot:
    paths = [path for path in paths if path.parent.name in args.shot]
    missing = set(args.shot) - {path.parent.name for path in paths}
    if missing:
        parser.error(f'Unknown shots: {", ".join(sorted(missing))}')

for path in paths:
    manifest = json.loads(path.read_text())
    source = manifest['source']
    original = Path(manifest['sourcePath'])
    assert hashlib.sha256(original.read_bytes()).hexdigest() == source['sourceSHA256']
    raw = rgb(original)
    stride = source['decodedWidth'] * source['decodedHeight'] * 3
    assert len(raw) == source['frameCount'] * stride
    assert rgb(path.parent / 'original.ffv1.mkv') == raw, 'Lossless RGB mismatch'
    selected = rgb(path.parent / 'images/frame-%03d.png')
    expected = b''.join(raw[s['sourceFrame']*stride:(s['sourceFrame']+1)*stride]
                        for s in manifest['samples'])
    assert selected == expected, 'PNG sampling or RGB mismatch'
    for sample in manifest['samples']:
        image = path.parent / 'images' / sample['file']
        assert hashlib.sha256(image.read_bytes()).hexdigest() == sample['sha256']
        assert sample['sourcePTS'] is not None
    for output in manifest['outputs']:
        video = path.parent / output['file']
        assert hashlib.sha256(video.read_bytes()).hexdigest() == output['sha256']
    print(f'{source["requestedHash"]}: source hashes, all {source["frameCount"]} lossless RGB frames, '
          f'{len(manifest["samples"])} exact PNG selections and output hashes PASS')

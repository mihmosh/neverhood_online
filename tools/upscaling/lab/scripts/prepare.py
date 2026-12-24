#!/usr/bin/env python3
"""Build a private inventory and reproducible native-resolution Omega pilot."""
import argparse
import hashlib
import json
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def run(*args):
    return subprocess.check_output(args, text=True)


def save(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value, indent=2) + '\n')


def probe(path, frames=False):
    args = ['ffprobe', '-v', 'error', '-select_streams', 'v:0']
    args += ['-show_frames'] if frames else ['-count_frames', '-show_streams']
    return json.loads(run(*args, '-of', 'json', str(path)))


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--source-root', type=Path, default=ROOT.parents[2])
    parser.add_argument('--prepare-pilot', action='store_true')
    args = parser.parse_args()
    source = args.source_root.resolve()
    catalog = json.loads((source / 'private-research/inputs/video-candidates.json').read_text())
    # These are observed shot groups, not established engine location IDs.
    groups = {'008a0861': 'courtyard-approach', '020c1001': 'mushroom-approach'}
    videos = []
    for original in catalog['videos']:
        video = dict(original)
        video['shotGroup'] = groups.get(video['requestedHash'], 'unassigned')
        video['engineLocation'] = None
        video['groupEvidence'] = 'visually reviewed geometry experiment' if video['requestedHash'] in groups else None
        videos.append(video)
    save(ROOT / 'data/inventory.json', {
        'private': True, 'sourceRoot': str(source), 'sourceBinding': catalog['sourceBinding'],
        'uniqueVideos': len(videos), 'logicalResources': catalog['videoResources'], 'videos': videos,
        'warning': 'Shot groups are provisional. No resource hash proximity or list order is treated as location evidence.'
    })
    measured = source / 'private-research/experiments'
    for name in ['interpretation.json', 'hd-fork-probe.json', 'results.json']:
        save(ROOT / 'evidence' / name, json.loads((measured / name).read_text()))
    print(f'Indexed {len(videos)} streams; {len(videos)-len(groups)} remain unassigned.')
    if not args.prepare_pilot:
        return
    for video in videos:
        key = video['requestedHash']
        if key not in groups:
            continue
        original = source / 'private-assets' / video['relativeAssetPath']
        assert hashlib.sha256(original.read_bytes()).hexdigest() == video['sourceSHA256']
        out = ROOT / 'data/locations' / groups[key] / key
        images = out / 'images'
        images.mkdir(parents=True, exist_ok=True)
        full = probe(original, True)['frames']
        end = 61 if key == '008a0861' else 26
        indices = sorted({round(i * end / 24) for i in range(25)})
        select = '+'.join(f'eq(n\\,{i})' for i in indices)
        subprocess.run(['ffmpeg', '-y', '-v', 'error', '-i', str(original), '-map', '0:v:0',
                        '-an', '-vf', 'select=' + select, '-fps_mode', 'vfr', '-start_number', '0',
                        str(images / 'frame-%03d.png')], check=True)
        outputs = []
        for filename, codec in [('original.ffv1.mkv', ['-c:v', 'ffv1', '-level', '3']),
                                ('preview.mp4', ['-c:v', 'libx264', '-crf', '18', '-pix_fmt', 'yuv420p'])]:
            target = out / filename
            subprocess.run(['ffmpeg', '-y', '-v', 'error', '-i', str(original), '-map', '0:v:0',
                            '-an', *codec, '-fps_mode', 'passthrough', str(target)], check=True)
            actual = probe(target)['streams'][0]
            assert int(actual['nb_read_frames']) == video['frameCount'], (key, actual)
            assert (actual['width'], actual['height']) == (video['decodedWidth'], video['decodedHeight'])
            outputs.append({'file': filename, 'sha256': hashlib.sha256(target.read_bytes()).hexdigest(),
                            'frames': int(actual['nb_read_frames']), 'fps': actual['r_frame_rate']})
        samples = []
        for ordinal, index in enumerate(indices):
            image = images / f'frame-{ordinal:03d}.png'
            assert image.exists()
            samples.append({'file': image.name, 'sourceFrame': index,
                            'sourcePTS': full[index].get('best_effort_timestamp_time'),
                            'sha256': hashlib.sha256(image.read_bytes()).hexdigest()})
        save(out / 'manifest.json', {'private': True, 'source': video,
            'sourcePath': str(original), 'sourceFrames': full, 'samples': samples,
            'outputs': outputs, 'audio': 'Excluded from research copies; original remains unchanged.',
            'resizing': 'None. PNG keyframes are decoded native pixels, not AI-upscaled.'})
        print(f'{groups[key]}: {len(samples)} PNGs, two verified {video["frameCount"]}-frame videos.')


if __name__ == '__main__':
    main()

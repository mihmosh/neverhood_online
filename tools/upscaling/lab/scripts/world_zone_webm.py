#!/usr/bin/env python3
"""Build local-only VP8 UI previews, never native anchor imagery."""
import argparse
from datetime import datetime, timezone
from fractions import Fraction
import hashlib
import json
import os
from pathlib import Path
import subprocess
import tempfile

ROOT = Path(__file__).resolve().parents[1]
WORLD = ROOT / 'data/world-reconstruction'
DEFAULT_GRAPH = WORLD / 'opening-routes-20261025T011637Z-42d2ec0f/graph.json'
LIMIT = 200_000_000
RECIPE = 'vp8-crf12-b0-good-cpu4-yuv420p-threads2-passthrough-v1'


def sha256(path):
    digest = hashlib.sha256()
    with path.open('rb') as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b''):
            digest.update(block)
    return digest.hexdigest()


def run(args):
    result = subprocess.run(args, capture_output=True, text=True, check=True,
                            env={**os.environ, 'OMP_NUM_THREADS': '2', 'OPENBLAS_NUM_THREADS': '2'})
    return result.stdout


def probe(path):
    data = json.loads(run(['ffprobe', '-v', 'error', '-threads', '2',
        '-count_frames', '-show_frames', '-show_streams', '-show_format',
        '-show_entries', 'frame=media_type,best_effort_timestamp_time:stream=codec_type,codec_name,width,height,pix_fmt,r_frame_rate,avg_frame_rate,time_base,start_time,duration,nb_read_frames:format=duration,start_time',
        '-of', 'json', str(path)]))
    videos = [s for s in data['streams'] if s['codec_type'] == 'video']
    if len(videos) != 1:
        raise ValueError('Expected exactly one video stream')
    stream = videos[0]
    return {**stream, 'frames': int(stream['nb_read_frames']),
            'duration': float(stream.get('duration', data['format']['duration'])),
            'start': float(stream.get('start_time', data['format'].get('start_time', 0))),
            'pts': [float(f['best_effort_timestamp_time']) for f in data['frames']
                    if f.get('media_type') == 'video'],
            'audioStreams': sum(s['codec_type'] == 'audio' for s in data['streams'])}


def validate_source(video, info):
    fps = Fraction(video['fps'])
    if fps <= 0 or Fraction(info['r_frame_rate']) != fps:
        raise ValueError('Preview FPS differs from native registry rational')
    if (info['width'], info['height']) != (320, 240):
        raise ValueError('Preview must remain native 320x240')
    if info['frames'] != video['frameCount'] or len(info['pts']) != video['frameCount']:
        raise ValueError('Preview frame count differs from native registry')
    mapping = video['fullFrameIndex']
    if [f['frame'] for f in mapping] != list(range(info['frames'])):
        raise ValueError('Incomplete native frame-index mapping')
    if max(abs(f['sourceClipTime'] - t) for f, t in zip(mapping, info['pts'])) > .00001:
        raise ValueError('Preview PTS differs from native frame-index mapping')


def validate_output(source, output):
    if output['codec_name'] != 'vp8' or output['pix_fmt'] != 'yuv420p' or output['audioStreams']:
        raise ValueError('Expected silent VP8 yuv420p')
    if (output['width'], output['height'], output['frames'], len(output['pts'])) != (
            source['width'], source['height'], source['frames'], len(source['pts'])):
        raise ValueError('Encoded frame count or dimensions changed')
    # WebM timestamps are quantized to milliseconds; no frame may be dropped/duplicated.
    delta = max(abs(a - b) for a, b in zip(source['pts'], output['pts']))
    if delta > .00101 or abs(source['start'] - output['start']) > .00101:
        raise ValueError(f'Encoded PTS/start mismatch: {delta}')
    if abs(source['duration'] - output['duration']) > .00201:
        raise ValueError('Encoded duration mismatch')
    if abs(float(Fraction(source['r_frame_rate'])) - float(Fraction(output['r_frame_rate']))) > .002:
        raise ValueError('Encoded FPS mismatch')
    return delta


def atomic_json(path, data):
    fd, name = tempfile.mkstemp(prefix='.' + path.name, suffix='.tmp', dir=path.parent)
    try:
        with os.fdopen(fd, 'w') as stream:
            json.dump(data, stream, indent=2)
            stream.write('\n')
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(name, path)
    finally:
        Path(name).unlink(missing_ok=True)


def generate(graph_path, output):
    if hasattr(os, 'sched_getaffinity'):
        os.sched_setaffinity(0, sorted(os.sched_getaffinity(0))[:2])
    graph = json.loads(graph_path.read_text())
    videos = graph['videos']
    if len(videos) != 47 or sum(bool(v.get('mediaUrl')) for v in videos) != 34:
        raise ValueError('Expected scoped registry: 34 motion previews and 13 still clips')
    encoders = run(['ffmpeg', '-hide_banner', '-encoders'])
    if not any('libvpx ' in line for line in encoders.splitlines()):
        raise RuntimeError('ffmpeg libvpx VP8 encoder unavailable')
    media = output / 'media'
    media.mkdir(parents=True, exist_ok=True)
    index_path = output / 'media-index.json'
    old = json.loads(index_path.read_text()) if index_path.exists() else {}
    index = {'version': 1, 'private': True, 'recipe': RECIPE,
             'generatedAt': datetime.now(timezone.utc).isoformat(),
             'registry': str(graph_path), 'registrySHA256': sha256(graph_path),
             'purpose': 'Lossy UI playback only; never native anchor pixels',
             'timing': 'Native rational FPS and frame indices retained; WebM PTS quantized to 1 ms, output FPS metadata may be approximated',
             'threads': 2, 'maxOutputBytes': LIMIT,
             'videos': {}, 'stills': {}, 'failures': {}}
    for video in videos:
        key = video['id']
        if not video.get('mediaUrl'):
            index['stills'][key] = {'status': 'still', 'frameCount': video['frameCount'],
                                    'reason': 'Registry has no motion preview', 'url': None}
            continue
        temp = None
        try:
            source = (graph_path.parent.parent / video['mediaUrl'].lstrip('/')).resolve()
            if not source.is_relative_to(graph_path.parent.resolve()) or source.suffix != '.mp4':
                raise ValueError('Source must be scoped local registry MP4')
            digest = sha256(source)
            if digest != video['mediaProvenance']['sha256']:
                raise ValueError('Source preview SHA256 differs from registry')
            source_info = probe(source)
            validate_source(video, source_info)
            target = media / (digest + '.webm')
            cached = old.get('videos', {}).get(key, {})
            reusable = (old.get('recipe') == RECIPE and cached.get('sourceSHA256') == digest
                        and target.exists() and cached.get('outputSHA256') == sha256(target))
            if not reusable:
                fd, name = tempfile.mkstemp(prefix='.' + key, suffix='.webm', dir=media)
                os.close(fd)
                temp = Path(name)
                run(['ffmpeg', '-hide_banner', '-loglevel', 'error', '-y',
                     '-threads', '2', '-filter_threads', '2', '-filter_complex_threads', '2',
                     '-copyts', '-i', str(source), '-map', '0:v:0', '-an', '-sn', '-dn',
                     '-c:v', 'libvpx', '-pix_fmt', 'yuv420p', '-crf', '12', '-b:v', '0',
                     '-cpu-used', '4', '-deadline', 'good', '-threads', '2',
                     '-fps_mode', 'passthrough', '-enc_time_base', 'demux',
                     '-fs', str(LIMIT), '-f', 'webm', str(temp)])
                encoded = probe(temp)
                validate_output(source_info, encoded)
                total = sum(p.stat().st_size for p in media.glob('*.webm') if p not in (target, temp))
                if total + temp.stat().st_size >= LIMIT:
                    raise ValueError('Total WebM output would exceed 200 MB')
                os.replace(temp, target)
            encoded = probe(target)
            delta = validate_output(source_info, encoded)
            if sha256(source) != digest:
                raise ValueError('Source preview changed during encoding')
            index['videos'][key] = {
                'status': 'ready', 'url': '/zone-map/media/' + target.name, 'type': 'video/webm',
                'codec': 'vp8', 'sourceUrl': video['mediaUrl'], 'sourceSHA256': digest,
                'nativeSourceSHA256': video['sourceSHA256'], 'outputSHA256': sha256(target),
                'bytes': target.stat().st_size, 'frames': encoded['frames'],
                'width': encoded['width'], 'height': encoded['height'],
                'fps': str(Fraction(video['fps'])), 'outputFPS': encoded['r_frame_rate'],
                'duration': encoded['duration'], 'startTime': encoded['start'],
                'sourceProbe': source_info, 'outputProbe': encoded, 'maxPTSDeltaSeconds': delta,
                'fullFrameIndex': video['fullFrameIndex'], 'anchorPixels': False}
            print(f'{key}: {"cached" if reusable else "encoded"} {encoded["frames"]} frames, {target.stat().st_size} bytes', flush=True)
        except Exception as error:
            detail = getattr(error, 'stderr', None) or str(error)
            index['failures'][key] = {'status': 'failed', 'error': detail}
            print(f'{key}: FAILED {detail}', flush=True)
        finally:
            if temp is not None:
                temp.unlink(missing_ok=True)
    index['totalBytes'] = sum(p.stat().st_size for p in media.glob('*.webm'))
    atomic_json(index_path, index)
    print(f'{len(index["videos"])} ready, {len(index["stills"])} still, {len(index["failures"])} failed; {index["totalBytes"]} bytes', flush=True)
    return bool(index['failures'])


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--graph', type=Path, default=DEFAULT_GRAPH)
    parser.add_argument('--output', type=Path, default=WORLD / 'zone-map')
    args = parser.parse_args()
    raise SystemExit(generate(args.graph.resolve(), args.output.resolve()))

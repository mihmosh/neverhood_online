#!/usr/bin/env python3
"""Bounded, resumable native all-game frame extraction. No model or network calls."""
import argparse
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor, as_completed
from fractions import Fraction
import hashlib
import json
import os
from pathlib import Path
import shutil
import struct
import subprocess
import threading
import time
import uuid

import cv2
import numpy as np

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_CATALOG = ROOT/'data/world-reconstruction/allgame-catalog-20261024T094448Z-51f98630/catalog.json'
GIB = 1024**3


def sha(path):
    h = hashlib.sha256()
    with open(path, 'rb') as f:
        for b in iter(lambda: f.read(4*1024*1024), b''):
            h.update(b)
    return h.hexdigest()


def json_bytes(value):
    return (json.dumps(value, sort_keys=True, indent=2, allow_nan=False)+'\n').encode()


def content_key(rgb):
    """Pixel identity explicitly includes dimensions and channel layout."""
    h, w, channels = rgb.shape
    assert channels == 3 and rgb.dtype == np.uint8
    return hashlib.sha256(b'native-rgb24-v1\0'+struct.pack('>II', w, h)+rgb.tobytes()).hexdigest()


def read_frame(stream, size):
    pieces, remaining = [], size
    while remaining:
        b = stream.read(remaining)
        if not b:
            if remaining == size:
                return None
            raise ValueError(f'Partial native RGB frame: {size-remaining}/{size} bytes')
        pieces.append(b)
        remaining -= len(b)
    return b''.join(pieces)


def representative_indices(n, role):
    count = 6 if role == 'navigation_motion' else (8 if role == 'navigation_hold' else 4)
    return set(np.linspace(0, max(0, n-1), min(n, count)).round().astype(int).tolist())


class DiskGuard(RuntimeError):
    pass


class Store:
    def __init__(self, root, limit=2*GIB, free_floor=12*GIB):
        self.root = root
        self.limit = limit
        self.free_floor = free_floor
        self.lock = threading.RLock()
        self.stop = threading.Event()
        self.bytes = sum(p.stat().st_size for p in root.rglob('*') if p.is_file())

    def reserve(self, size):
        if self.bytes+size > self.limit or shutil.disk_usage(self.root).free-size < self.free_floor:
            self.stop.set()
            raise DiskGuard('Hard stop: 2GiB output budget or 12GiB free-space floor')

    def write(self, path, data):
        with self.lock:
            self.reserve(len(data))
            path.parent.mkdir(parents=True, exist_ok=True)
            tmp = path.with_name(path.name+'.tmp-'+uuid.uuid4().hex)
            old_size = path.stat().st_size if path.exists() else 0
            try:
                with open(tmp, 'xb') as f:
                    f.write(data)
                    f.flush()
                    os.fsync(f.fileno())
                os.replace(tmp, path)
            finally:
                if tmp.exists():
                    tmp.unlink()
            self.bytes += len(data)-old_size

    def json(self, path, data):
        self.write(path, json_bytes(data))

    def event(self, data):
        raw = (json.dumps(data, sort_keys=True)+'\n').encode()
        with self.lock:
            self.reserve(len(raw))
            with open(self.root/'events.jsonl', 'ab') as f:
                f.write(raw)
                f.flush()
                os.fsync(f.fileno())
            self.bytes += len(raw)

    def image(self, rgb):
        key = content_key(rgb)
        path = self.root/'images'/key[:2]/(key+'.png')
        with self.lock:
            if not path.exists():
                ok, encoded = cv2.imencode('.png', cv2.cvtColor(rgb, cv2.COLOR_RGB2BGR),
                    [cv2.IMWRITE_PNG_COMPRESSION, 6])
                assert ok
                self.write(path, encoded.tobytes())
            else:
                existing = cv2.cvtColor(cv2.imread(str(path)), cv2.COLOR_BGR2RGB)
                assert content_key(existing) == key
            return {'content_key': key, 'path': str(path), 'png_sha256': sha(path),
                    'bytes': path.stat().st_size, 'native_wh': [rgb.shape[1], rgb.shape[0]],
                    'rgb_sha256': hashlib.sha256(rgb.tobytes()).hexdigest()}


def initialize(catalog_path, output=None):
    catalog_path = catalog_path.resolve()
    catalog = json.loads(catalog_path.read_text())
    videos = catalog['videos']
    assert len(videos) == len({v['id'] for v in videos}) == 550
    output = output or ROOT/'data/world-reconstruction'/('game-frames-'+time.strftime('%Y%m%dT%H%M%SZ', time.gmtime())+'-'+uuid.uuid4().hex[:8])
    output.mkdir(mode=0o700)
    store = Store(output)
    snapshot = {'version': 1, 'catalog_path': str(catalog_path), 'catalog_sha256': sha(catalog_path),
        'catalog': catalog, 'created_script_sha256': sha(__file__),
        'limits': {'workers': 2, 'decoder_threads_each': 1, 'opencv_threads': 1,
                   'max_output_bytes': 2*GIB, 'min_disk_free_bytes': 12*GIB, 'max_keyframes_per_video': 8},
        'claim': 'Native extraction and staged queue only; no neural inference, no calibrated global connectivity.'}
    store.json(output/'input-snapshot.json', snapshot)
    jobs = []
    for v in videos:
        job = {'id': v['id'], 'sourcePath': v['sourcePath'], 'expectedSHA256': v['expectedSHA256'],
               'role': v['role'], 'status': 'pending', 'report': str(output/'videos'/(v['id']+'.json'))}
        jobs.append(job)
        store.json(Path(job['report']), job)
    store.write(output/'jobs.jsonl', ''.join(json.dumps(j, sort_keys=True)+'\n' for j in jobs).encode())
    store.json(output/'status.json', {'status': 'initialized', 'jobs': 550, 'completed': 0, 'inference_started': False})
    print('RESUME_PATH', output, flush=True)
    return output


def probe(source):
    p = subprocess.run(['ffprobe', '-v', 'error', '-select_streams', 'v:0', '-show_streams',
        '-show_packets', '-show_entries', 'stream=width,height,codec_name,codec_tag_string,sample_aspect_ratio,display_aspect_ratio,avg_frame_rate,r_frame_rate,time_base,start_time:packet=pts_time,duration_time',
        '-of', 'json', source], capture_output=True, check=True)
    info = json.loads(p.stdout)
    assert len(info['streams']) == 1
    stream = info['streams'][0]
    width, height = int(stream['width']), int(stream['height'])
    assert 0 < width <= 8192 and 0 < height <= 8192 and width*height*3 < 100*1024**2
    return info


def decode_video(video, store):
    start = time.monotonic()
    source = video['sourcePath']
    report = {'id': video['id'], 'resourceHashes': video['resourceHashes'], 'sourcePath': source,
        'expectedSHA256': video['expectedSHA256'], 'role': video['role'],
        'geometryPolicy': video['geometryPolicy'], 'statePolicy': video['statePolicy'],
        'navigationReferences': video['navigationReferences'], 'header': video['header'],
        'candidateMetadata': {k: video[k] for k in ['decodeMetadata', 'candidateMetadata'] if k in video},
        'status': 'running', 'frames': [], 'selected': [], 'inference_started': False}
    process = None
    try:
        if store.stop.is_set():
            raise DiskGuard('Stopped before decode because disk guard was triggered')
        before = sha(source)
        assert before == video['expectedSHA256'], 'Original SHA mismatch before decode'
        report['source_sha256_before'] = before
        info = probe(source)
        report['probe'] = info['streams'][0]
        width, height = (int(info['streams'][0][k]) for k in ['width', 'height'])
        packets = info.get('packets', [])
        count_hint = len(packets) or video['header']['headerFrames']
        wanted = representative_indices(count_hint, video['role'])
        held = video['role'] == 'navigation_hold'
        chosen, unique_held, cuts = {}, set(), []
        previous_thumb, last = None, None
        digest = hashlib.sha256()
        framed_digest = hashlib.sha256(b'native-rgb24-stream-v1\0'+struct.pack('>II', width, height))
        process = subprocess.Popen(['ffmpeg', '-v', 'error', '-threads', '1', '-i', source,
            '-map', '0:v:0', '-an', '-sn', '-dn', '-fps_mode', 'passthrough', '-pix_fmt', 'rgb24',
            '-threads', '1', '-f', 'rawvideo', '-'], stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        index = 0
        while True:
            raw = read_frame(process.stdout, width*height*3)
            if raw is None:
                break
            rgb = np.frombuffer(raw, np.uint8).reshape(height, width, 3)
            digest.update(raw)
            framed_digest.update(struct.pack('>Q', index))
            framed_digest.update(raw)
            key = content_key(rgb)
            pts = packets[index].get('pts_time') if index < len(packets) else None
            frame = {'frame': index, 'pts_time': pts, 'pts_source': 'ffprobe_video_packet' if pts is not None else 'unavailable',
                     'content_key': key, 'rgb_sha256': hashlib.sha256(raw).hexdigest()}
            report['frames'].append(frame)
            if held:
                if key not in unique_held and len(chosen) < 8:
                    chosen[index] = (frame, rgb.copy(), 'held_exact_unique')
                unique_held.add(key)
            elif index in wanted:
                chosen[index] = (frame, rgb.copy(), 'uniform_native_sample')
            thumb = cv2.resize(rgb, (32, 24), interpolation=cv2.INTER_AREA).astype(np.int16)
            if previous_thumb is not None:
                score = float(np.mean(np.abs(thumb-previous_thumb))/255.)
                if score >= .18 and not held:
                    cuts.append((score, frame, rgb.copy()))
                    cuts.sort(key=lambda c: c[0], reverse=True)
                    cuts = cuts[:2]
            previous_thumb, last = thumb, (frame, rgb.copy())
            index += 1
        stderr = process.stderr.read().decode(errors='replace')
        code = process.wait(timeout=30)
        assert code == 0, f'ffmpeg exit {code}: {stderr[:4000]}'
        assert index > 0, 'No frames decoded'
        if not held:
            chosen[last[0]['frame']] = (*last, 'actual_last_native_frame')
            for score, frame, rgb in cuts:
                if len(chosen) < 8:
                    chosen.setdefault(frame['frame'], (frame, rgb, f'cut_mad_{score:.6f}'))
        selected_keys = set()
        for frame, rgb, reason in sorted(chosen.values(), key=lambda item: item[0]['frame']):
            if frame['content_key'] in selected_keys:
                continue
            selected_keys.add(frame['content_key'])
            cached = store.image(rgb)
            assert cached['content_key'] == frame['content_key']
            report['selected'].append({**frame, **cached, 'selection_reason': reason,
                'source_id': video['id'], 'sourceClipHashes': video['resourceHashes'],
                'source_codec': video['header']['codec'], 'source_flags': video['header']['flags']})
        declared = video['header']['headerFrames']
        flags = video['header']['flags']
        ring = bool(flags & 1)
        count_relation = ('equals_header' if index == declared else
                          'header_plus_ring_frame' if ring and index == declared+1 else
                          'header_minus_ring_frame' if ring and index == declared-1 else 'unexpected_count_mismatch')
        stored = [video['header']['storedWidth'], video['header']['storedHeight']]
        report.update(actual_frame_count=index, packet_count=len(packets), native_wh=[width, height],
            decoded_rgb_sha256=digest.hexdigest(), dimension_framed_rgb_sha256=framed_digest.hexdigest(),
            ring_flag=ring, frame_count_relation=count_relation,
            probe_matches_stored_dimensions=[width, height] == stored,
            presentation='unknown_height_flag' if flags & 6 else 'native_decoder_pixels_no_presentation_transform',
            held_unique_decoded_frames=len(unique_held) if held else None,
            detected_cut_candidates=[{'frame': c[1]['frame'], 'mad': c[0]} for c in cuts],
            decoder_stderr=stderr[:4000], status='decoded' if count_relation != 'unexpected_count_mismatch' else 'decoded_review_count_mismatch')
    except Exception as exc:
        report['status'] = 'blocked_disk_guard' if isinstance(exc, DiskGuard) else 'failed'
        report['error'] = f'{type(exc).__name__}: {exc}'
    finally:
        if process is not None and process.poll() is None:
            process.kill()
            process.wait()
        try:
            report['source_sha256_after'] = sha(source)
            report['source_unchanged'] = report['source_sha256_after'] == video['expectedSHA256']
            if not report['source_unchanged']:
                report['status'] = 'failed'
                report['error'] = 'Original SHA mismatch after decode'
        except OSError as exc:
            report['source_unchanged'] = False
            report['error_after'] = str(exc)
        report['elapsed_seconds'] = time.monotonic()-start
    return report


def contacts(store, reports):
    categories = defaultdict(list)
    for r in reports:
        if r.get('selected'):
            categories[r['role']].append(r)
    outputs = []
    for role, records in sorted(categories.items()):
        for page in range(0, len(records), 30):
            subset = records[page:page+30]
            canvas = np.full((((len(subset)+4)//5)*154, 5*200, 3), 28, np.uint8)
            tiles = []
            for i, r in enumerate(subset):
                f = r['selected'][len(r['selected'])//2]
                im = cv2.imread(f['path'])
                h, w = im.shape[:2]
                scale = min(200/w, 124/h)
                thumb = cv2.resize(im, (max(1, round(w*scale)), max(1, round(h*scale))), interpolation=cv2.INTER_AREA)
                x, y = i % 5*200, i//5*154
                ox, oy = (200-thumb.shape[1])//2, (124-thumb.shape[0])//2
                canvas[y+oy:y+oy+thumb.shape[0], x+ox:x+ox+thumb.shape[1]] = thumb
                label = '/'.join(r['resourceHashes'][:2]) or r['id'][:12]
                cv2.putText(canvas, label, (x+3, y+137), cv2.FONT_HERSHEY_SIMPLEX, .35, (240, 240, 240), 1)
                cv2.putText(canvas, f'f{f["frame"]} {w}x{h}', (x+3, y+150), cv2.FONT_HERSHEY_SIMPLEX, .32, (210, 210, 210), 1)
                tiles.append({'source_id': r['id'], 'resourceHashes': r['resourceHashes'], 'frame': f['frame'], 'content_key': f['content_key']})
            ok, encoded = cv2.imencode('.jpg', canvas, [cv2.IMWRITE_JPEG_QUALITY, 90])
            assert ok
            path = store.root/'contacts'/f'{role}-{page//30:02}.jpg'
            store.write(path, encoded.tobytes())
            outputs.append({'path': str(path), 'role': role, 'tiles': tiles})
    store.json(store.root/'contacts.json', outputs)
    return outputs


def finalize(store, videos):
    reports = [json.loads((store.root/'videos'/(v['id']+'.json')).read_text()) for v in videos]
    cache = {}
    for r in reports:
        for f in r.get('selected', []):
            cache.setdefault(f['content_key'], {k: f[k] for k in ['content_key', 'path', 'png_sha256', 'rgb_sha256', 'native_wh', 'bytes']})
    aliases = defaultdict(list)
    for r in reports:
        for f in r.get('frames', []):
            if f['content_key'] in cache:
                aliases[f['content_key']].append({'source_id': r['id'], 'resourceHashes': r['resourceHashes'],
                    'frame': f['frame'], 'pts_time': f['pts_time'], 'role': r['role']})
    for key, entry in cache.items():
        entry['aliases'] = aliases[key]
    store.write(store.root/'image-cache.jsonl', ''.join(json.dumps(v, sort_keys=True)+'\n' for v in sorted(cache.values(), key=lambda v: v['content_key'])).encode())
    queue = []
    groups = defaultdict(set)
    for r in reports:
        nav = r['role'] in {'navigation_motion', 'navigation_hold'}
        lists = sorted({ref['listId'] for ref in r['navigationReferences']})
        for list_id in lists:
            groups[list_id].add(r['id'])
        queue.append({'source_id': r['id'], 'resourceHashes': r['resourceHashes'], 'role': r['role'],
            'decode_status': r['status'], 'execution_status': 'blocked_parent_gpu_acceptance',
            'geometry_status': 'navigation_candidate_state_unresolved' if nav and lists else 'review_separate_no_geometry_join',
            'candidate_engine_list_ids': lists, 'state_policy': r['statePolicy'],
            'samples': r.get('selected', []), 'report': str(store.root/'videos'/(r['id']+'.json'))})
    store.write(store.root/'ready-queue.jsonl', ''.join(json.dumps(q, sort_keys=True)+'\n' for q in queue).encode())
    store.json(store.root/'navigation-candidate-groups.json', {'groups': {k: sorted(v) for k, v in groups.items()},
        'policy': 'Engine list IDs define scheduling candidates ONLY; state variants unresolved, no visual/metric verification or forced world joins.'})
    contact_pages = contacts(store, reports)
    duplicates = [v for v in cache.values() if len({a['source_id'] for a in v['aliases']}) > 1]
    status = {'status': 'finished_extraction', 'videos': len(reports), 'decode_status_counts': dict(Counter(r['status'] for r in reports)),
        'role_counts': dict(Counter(r['role'] for r in reports)),
        'actual_decoded_frames': sum(r.get('actual_frame_count', 0) for r in reports),
        'declared_header_frames': sum(v['header']['headerFrames'] for v in videos),
        'selected_source_frames': sum(len(r.get('selected', [])) for r in reports),
        'unique_cached_images': len(cache), 'cache_png_bytes': sum(v['bytes'] for v in cache.values()),
        'cached_image_source_aliases': sum(len(v) for v in aliases.values()),
        'cross_video_duplicate_image_count': len(duplicates),
        'duplicate_examples': duplicates[:6], 'source_hashes_unchanged': all(r.get('source_unchanged') for r in reports),
        'count_relations': dict(Counter(r.get('frame_count_relation', 'not_decoded') for r in reports)),
        'native_dimension_counts': dict(Counter('x'.join(map(str, r['native_wh'])) for r in reports if 'native_wh' in r)),
        'height_flag_presentation_unknown': sum(r.get('presentation') == 'unknown_height_flag' for r in reports),
        'contact_pages': len(contact_pages), 'ready_queue': str(store.root/'ready-queue.jsonl'),
        'output_bytes_before_final_status': store.bytes, 'disk_free_bytes': shutil.disk_usage(store.root).free,
        'inference_started': False, 'script_sha256': sha(__file__),
        'claim': 'Every source attempted; decoded videos and failures explicit. Native keyframe cache only, NOT all-game 3D processed, no calibrated global connectivity.'}
    store.json(store.root/'status.json', status)
    print('FINAL_STATUS', json.dumps({k: v for k, v in status.items() if k != 'duplicate_examples'}), flush=True)


def run(root, retry_failed=False):
    snapshot = json.loads((root/'input-snapshot.json').read_text())
    assert sha(snapshot['catalog_path']) == snapshot['catalog_sha256']
    videos = snapshot['catalog']['videos']
    store = Store(root)
    jobs = []
    for v in videos:
        r = json.loads((root/'videos'/(v['id']+'.json')).read_text())
        if r['status'].startswith('decoded'):
            assert sha(v['sourcePath']) == v['expectedSHA256']
            assert all(sha(f['path']) == f['png_sha256'] for f in r['selected'])
        elif r['status'] in {'pending', 'running'} or retry_failed:
            jobs.append(v)
    print('DECODE_JOBS', len(jobs), 'RESUME', root, flush=True)
    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = {pool.submit(decode_video, v, store): v for v in jobs}
        for number, future in enumerate(as_completed(futures), 1):
            v = futures[future]
            report = future.result()
            try:
                store.json(root/'videos'/(v['id']+'.json'), report)
                store.event({'id': v['id'], 'status': report['status'], 'frames': report.get('actual_frame_count', 0),
                             'selected': len(report['selected']), 'time': time.time()})
                if number % 20 == 0 or report['status'] == 'failed':
                    print('DECODE_PROGRESS', number, '/', len(jobs), report['status'], v['resourceHashes'], flush=True)
            except DiskGuard as exc:
                print('DISK_HARD_STOP', str(exc), flush=True)
                break
    if store.stop.is_set():
        print('STOPPED_RESUMABLE', root, flush=True)
        return
    finalize(store, videos)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--catalog', type=Path, default=DEFAULT_CATALOG)
    parser.add_argument('--resume', type=Path)
    parser.add_argument('--initialize-only', action='store_true')
    parser.add_argument('--retry-failed', action='store_true')
    args = parser.parse_args()
    cv2.setNumThreads(1)
    root = args.resume.resolve() if args.resume else initialize(args.catalog)
    assert root.parent == (ROOT/'data/world-reconstruction').resolve() and root.name.startswith('game-frames-')
    if not args.initialize_only:
        run(root, args.retry_failed)


if __name__ == '__main__':
    main()

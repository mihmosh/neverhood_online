#!/usr/bin/env python3
"""Bounded CPU plane-sweep surface baseline; no sparse-cloud triangulation."""
import os

for _name in ('OPENBLAS_NUM_THREADS', 'OMP_NUM_THREADS', 'MKL_NUM_THREADS', 'NUMEXPR_NUM_THREADS'):
    os.environ[_name] = '2'

import argparse
import hashlib
import json
from pathlib import Path
import resource
import signal
import time
import uuid

import cv2
import numpy as np

cv2.setNumThreads(2)
ROOT = Path(__file__).resolve().parents[1]
BASE = ROOT / 'data/world-reconstruction/020c1001-cpu-20261024T082653Z-2c4f489f/focal-200'
PILOT = ROOT / 'data/locations/mushroom-approach/020c1001'
PARAMS = dict(width=160, height=120, planes=96, patch=5, max_cost=.25,
              min_uniqueness=.025, min_texture=.025, relative_depth=.03,
              cycle_pixels=1., min_angle_degrees=1., min_other_views=2,
              triangle_relative_depth=.04, triangle_pixel_edge=6.)


def sha256(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def dump(path, value):
    Path(path).write_text(json.dumps(value, indent=2, allow_nan=False) + '\n')


def stats(values):
    v = np.asarray(values)
    v = v[np.isfinite(v)]
    return dict(count=int(v.size), median=float(np.median(v)),
                p90=float(np.percentile(v, 90))) if v.size else dict(count=0)


def train_cameras(cameras, manifest):
    samples = {s['file']: s for s in manifest['samples']}
    return sorted([c for c in cameras if c['role'] == 'train'
                   and not 11 <= samples[c['image']]['sourceFrame'] <= 15],
                  key=lambda c: samples[c['image']]['sourceFrame'])


def rays(camera, shape):
    y, x = np.indices(shape, dtype=np.float32)
    return np.stack((x, y, np.ones_like(x)), -1) @ np.linalg.inv(camera['K']).T


def world_points(camera, depth):
    return (rays(camera, depth.shape) * depth[..., None] - camera['t']) @ camera['R']


def project(camera, world):
    cam = world @ camera['R'].T + camera['t']
    q = cam @ camera['K'].T
    uv = q[..., :2] / np.maximum(q[..., 2:3], 1e-8)
    return uv.astype(np.float32), cam[..., 2]


def capture_key(camera):
    if 'capture_group' in camera:
        return ('native_capture', str(camera['capture_group']))
    return ('pose', *np.asarray(camera['R']).ravel().tolist(), *np.asarray(camera['t']).ravel().tolist())


def sweep(reference, sources, interval, params=PARAMS):
    """ZNCC patch costs over inverse depth using the declared source support."""
    required_sources = int(params.get('photometric_sources', 3))
    if required_sources < 1 or not sources:
        raise ValueError('Photometric sweep requires a positive source count')
    gray = reference['gray']
    h, w = gray.shape
    yy, xx = np.indices((h, w), dtype=np.float32)
    grid = np.stack((xx, yy, np.ones_like(xx)), -1)
    patch = (params['patch'],) * 2
    mean = cv2.boxFilter(gray, -1, patch)
    variance = np.maximum(cv2.boxFilter(gray * gray, -1, patch) - mean * mean, 0)
    depths = 1 / np.linspace(1 / interval[0], 1 / interval[1], params['planes'])
    costs = np.empty((len(depths), h, w), np.float32)
    transforms = []
    for source in sources:
        rotation = source['R'] @ reference['R'].T
        translation = source['t'] - rotation @ reference['t']
        transforms.append((source, rotation, translation))
    for k, depth in enumerate(depths):
        per_source = {}
        for source, rotation, translation in transforms:
            group = capture_key(source)
            if group == capture_key(reference):
                continue
            H = source['K'] @ (rotation + np.outer(translation, [0, 0, 1]) / depth) @ np.linalg.inv(reference['K'])
            q = grid @ H.T
            u = (q[..., 0] / q[..., 2]).astype(np.float32)
            v = (q[..., 1] / q[..., 2]).astype(np.float32)
            warped = cv2.remap(source['gray'], u, v, cv2.INTER_LINEAR)
            sm = cv2.boxFilter(warped, -1, patch)
            sv = np.maximum(cv2.boxFilter(warped * warped, -1, patch) - sm * sm, 0)
            cov = cv2.boxFilter(gray * warped, -1, patch) - mean * sm
            cost = 1 - np.clip(cov / np.sqrt(np.maximum(variance * sv, 1e-10)), -1, 1)
            valid = ((u >= 3) & (u < w - 3) & (v >= 3) & (v < h - 3) & (q[..., 2] > 0))
            # Every pixel in a matching patch must be inside the source image.
            valid = cv2.erode(valid.astype(np.uint8), np.ones(patch, np.uint8)).astype(bool)
            candidate = np.where(valid, cost, 2.)
            per_source[group] = np.minimum(per_source[group], candidate) if group in per_source else candidate
        costs[k] = (np.mean(np.sort(list(per_source.values()), axis=0)[:required_sources], axis=0)
                    if per_source else np.full((h, w), 2., np.float32))
    winner = costs.argmin(0)
    best = np.take_along_axis(costs, winner[None], axis=0)[0]
    separated = np.abs(np.arange(len(depths))[:, None, None] - winner) > 3
    second = np.min(np.where(separated, costs, 2.), axis=0)
    uniqueness = second - best
    valid = ((len(per_source) >= required_sources) & (best < params['max_cost']) & (uniqueness > params['min_uniqueness'])
             & (np.sqrt(variance) > params['min_texture']) & (winner > 0)
             & (winner < len(depths) - 1) & (xx >= 3) & (xx < w-3) & (yy >= 3) & (yy < h-3))
    depth = depths[winner].astype(np.float32)
    return dict(depth=depth, photometric_valid=valid, cost=best,
                uniqueness=uniqueness, texture=np.sqrt(variance))


def consistent(reference, sources, result, results, params=PARAMS):
    depth = result['depth']
    world = world_points(reference, depth)
    h, w = depth.shape
    yy, xx = np.indices(depth.shape)
    count = np.zeros(depth.shape, np.uint8)
    residuals, cycles = [], []
    seen = {}
    ref_center = -reference['R'].T @ reference['t']
    for source, other in zip(sources, results):
        group = capture_key(source)
        if group == capture_key(reference):
            continue
        uv, z = project(source, world)
        u, v = uv[..., 0], uv[..., 1]
        sd = cv2.remap(other['depth'], u, v, cv2.INTER_NEAREST)
        mask = cv2.remap(other['photometric_valid'].astype(np.uint8), u, v, cv2.INTER_NEAREST).astype(bool)
        relative = np.abs(sd - z) / np.maximum(z, 1e-8)
        sampled_ray = np.concatenate((np.rint(uv), np.ones((*depth.shape, 1))), -1) @ np.linalg.inv(source['K']).T
        back_world = (sampled_ray * sd[..., None] - source['t']) @ source['R']
        back_uv, _ = project(reference, back_world)
        cycle = np.linalg.norm(back_uv - np.stack((xx, yy), -1), axis=-1)
        a = world - ref_center
        b = world - (-source['R'].T @ source['t'])
        cosine = np.sum(a*b, -1) / np.maximum(np.linalg.norm(a, axis=-1) * np.linalg.norm(b, axis=-1), 1e-8)
        angle = np.degrees(np.arccos(np.clip(cosine, -1, 1)))
        valid = (result['photometric_valid'] & mask & (z > 0) & (u >= 0) & (u < w-1)
                 & (v >= 0) & (v < h-1) & (relative < params['relative_depth'])
                 & (cycle < params['cycle_pixels']) & (angle >= params['min_angle_degrees']))
        original = valid
        valid = valid & ~seen.get(group, np.zeros(depth.shape, bool))
        seen[group] = seen.get(group, np.zeros(depth.shape, bool)) | original
        count += valid
        residuals.extend(relative[valid].tolist())
        cycles.extend(cycle[valid].tolist())
    return count >= params['min_other_views'], count, residuals, cycles


def grid_mesh(camera, depth, valid, rgb, params=PARAMS):
    """Only adjacent supported depth pixels; reject depth steps and long edges."""
    h, w = depth.shape
    world = world_points(camera, depth).reshape(-1, 3)
    index = np.arange(h*w).reshape(h, w)
    a, b, c, d = index[:-1, :-1], index[:-1, 1:], index[1:, :-1], index[1:, 1:]
    faces = np.concatenate((np.stack((a, c, b), -1).reshape(-1, 3),
                            np.stack((b, c, d), -1).reshape(-1, 3)))
    z = depth.ravel()[faces]
    keep = valid.ravel()[faces].all(1) & ((z.max(1)-z.min(1)) / z.min(1) < params['triangle_relative_depth'])
    for i, j in ((0, 1), (1, 2), (2, 0)):
        length = np.linalg.norm(world[faces[:, i]] - world[faces[:, j]], axis=1)
        keep &= length < params['triangle_pixel_edge'] * z.min(1) / min(camera['K'][0, 0], camera['K'][1, 1])
    faces = faces[keep]
    used, inverse = np.unique(faces, return_inverse=True)
    return world[used], rgb.reshape(-1, 3)[used], inverse.reshape(-1, 3)


def save_mesh(output, vertices, colors, faces):
    with (output / 'surface.ply').open('w') as stream:
        stream.write(f'ply\nformat ascii 1.0\nelement vertex {len(vertices)}\nproperty float x\nproperty float y\nproperty float z\nproperty uchar red\nproperty uchar green\nproperty uchar blue\nelement face {len(faces)}\nproperty list uchar int vertex_indices\nend_header\n')
        for xyz, rgb in zip(vertices, colors):
            stream.write(' '.join(map(str, [*xyz, *rgb])) + '\n')
        for face in faces:
            stream.write('3 ' + ' '.join(map(str, face)) + '\n')
    with (output / 'surface.obj').open('w') as stream:
        stream.write('# Arbitrary SfM scale; disconnected partial depth-grid patches, no hole filling.\n')
        for xyz, rgb in zip(vertices, colors):
            stream.write('v ' + ' '.join(map(str, [*xyz, *(rgb / 255.)])) + '\n')
        for face in faces + 1:
            stream.write('f ' + ' '.join(map(str, face)) + '\n')


def synthetic_control():
    """Known textured plane, translated calibrated cameras, and textureless negative."""
    h, w, focal, truth = 80, 100, 90., 4.
    rng = np.random.default_rng(821)
    texture = cv2.GaussianBlur(rng.random((180, 240), dtype=np.float32), (3, 3), .6)
    yy, xx = np.indices((h, w), dtype=np.float32)
    cameras = []
    for center in (-.6, -.3, 0., .3, .6):
        gray = cv2.remap(texture, xx + 60 + focal * center / truth, yy + 40, cv2.INTER_LINEAR)
        cameras.append(dict(K=np.array([[focal, 0, w/2], [0, focal, h/2], [0, 0, 1]]),
                            R=np.eye(3), t=np.array([-center, 0., 0.]), gray=gray))
    params = dict(PARAMS, planes=97)
    results = [sweep(c, [s for s in cameras if s is not c], (2.5, 7.), params) for c in cameras]
    mask, counts, residuals, cycles = consistent(cameras[2], cameras[:2]+cameras[3:], results[2], results[:2]+results[3:], params)
    error = np.abs(results[2]['depth'][mask] - truth) / truth
    flat = [dict(c, gray=np.full((h, w), .5, np.float32)) for c in cameras]
    negative = sweep(flat[2], flat[:2]+flat[3:], (2.5, 7.), params)
    mesh = grid_mesh(cameras[2], results[2]['depth'], mask, np.zeros((h, w, 3), np.uint8), params)
    report = dict(truth_z=truth, accepted_pixels=int(mask.sum()), coverage=float(mask.mean()),
                  relative_depth_error=stats(error), vertices=len(mesh[0]), triangles=len(mesh[2]),
                  textureless_accepted=int(negative['photometric_valid'].sum()),
                  depth_consistency_relative=stats(residuals), cycle_pixels=stats(cycles))
    report['passed'] = bool(mask.mean() > .35 and np.median(error) < .02
                            and np.percentile(error, 90) < .03 and len(mesh[2]) > 100
                            and report['textureless_accepted'] == 0)
    return report


def run(output, report, base=BASE, pilot=PILOT):
    report['synthetic_control'] = synthetic_control()
    if not report['synthetic_control']['passed']:
        raise RuntimeError('Known-depth synthetic control failed; real reconstruction aborted')
    manifest_path = pilot / 'manifest.json'
    manifest = json.loads(manifest_path.read_text())
    camera_path, point_path = base / 'cameras.json', base / 'points.json'
    raw = train_cameras(json.loads(camera_path.read_text())['cameras'], manifest)
    samples = {s['file']: s for s in manifest['samples']}
    report['inputs'] = [{'path': str(p), 'sha256': sha256(p)} for p in (camera_path, point_path, manifest_path, Path(__file__), Path(__file__).with_name('test_world_mvs.py'))]
    cameras = []
    for c in raw:
        sample = samples[c['image']]
        path = pilot / 'images' / c['image']
        digest = sha256(path)
        if digest != sample['sha256']:
            raise ValueError(f'Image hash mismatch: {path}')
        report['inputs'].append(dict(path=str(path), sha256=digest, sourceFrame=sample['sourceFrame']))
        image = cv2.imread(str(path))
        rgb = cv2.cvtColor(cv2.resize(image, (160, 120), interpolation=cv2.INTER_AREA), cv2.COLOR_BGR2RGB)
        sx, sy = 160/image.shape[1], 120/image.shape[0]
        # OpenCV resizing maps pixel centers, not pixel corners.
        K = np.array([[sx, 0, (sx-1)/2], [0, sy, (sy-1)/2], [0, 0, 1.]]) @ np.asarray(c['K'])
        cameras.append(dict(image=c['image'], K=K, R=np.asarray(c['R']), t=np.asarray(c['t']),
                            rgb=rgb, gray=cv2.cvtColor(rgb, cv2.COLOR_RGB2GRAY).astype(np.float32)/255.))
    points = json.loads(point_path.read_text())
    intervals, source_indices = [], []
    for i, camera in enumerate(cameras):
        support = [o['depth'] for p in points for o in p['observations']
                   if o['image'] == camera['image'] and o['error_px'] <= 2 and o['depth'] > 0]
        if len(support) < 20:
            raise RuntimeError('Insufficient robust sparse depth support')
        lo, hi = np.percentile(support, [5, 95])
        intervals.append((float(lo*.85), float(hi*1.15)))
        # Four spread neighbors rather than almost-identical adjacent video frames.
        neighbors = sorted(set(max(0, min(len(cameras)-1, i+d)) for d in (-6, -3, 3, 6)) - {i})
        for j in sorted(range(len(cameras)), key=lambda j: abs(j-i)):
            if len(neighbors) >= 4:
                break
            if j != i and j not in neighbors:
                neighbors.append(j)
        source_indices.append(neighbors)
    results = []
    for i, camera in enumerate(cameras):
        results.append(sweep(camera, [cameras[j] for j in source_indices[i]], intervals[i]))
        print(f'swept {i+1}/{len(cameras)} {camera["image"]}', flush=True)
    report['views'] = []
    vertices, colors, faces = [], [], []
    offset = 0
    for i, (camera, result) in enumerate(zip(cameras, results)):
        # Depth agreement is evaluated against all other independently swept training views.
        others = [j for j in range(len(cameras)) if j != i]
        valid, counts, residuals, cycles = consistent(camera, [cameras[j] for j in others], result, [results[j] for j in others])
        np.savez_compressed(output / (camera['image'][:-4] + '-depth.npz'),
                            **result, supported=valid, other_view_count=counts,
                            supported_depth=np.where(valid, result['depth'], np.nan), K=camera['K'], R=camera['R'], t=camera['t'])
        preview = np.zeros((*valid.shape, 3), np.uint8)
        preview[valid] = camera['rgb'][valid]
        cv2.imwrite(str(output / (camera['image'][:-4] + '-support.png')), cv2.cvtColor(preview, cv2.COLOR_RGB2BGR))
        v, color, f = grid_mesh(camera, result['depth'], valid, camera['rgb'])
        vertices.append(v)
        colors.append(color)
        faces.append(f + offset)
        offset += len(v)
        sparse_errors = []
        for p in points:
            for obs in p['observations']:
                if obs['image'] != camera['image']:
                    continue
                x, y = np.rint((np.asarray(obs['xy']) + .5) * .5 - .5).astype(int)
                if 0 <= y < 120 and 0 <= x < 160 and valid[y, x]:
                    sparse_errors.append(abs(float(result['depth'][y, x])-obs['depth'])/obs['depth'])
        report['views'].append(dict(image=camera['image'], sourceFrame=samples[camera['image']]['sourceFrame'],
                                    depth_interval=intervals[i], sources=[cameras[j]['image'] for j in source_indices[i]],
                                    photometric_pixels=int(result['photometric_valid'].sum()), supported_pixels=int(valid.sum()),
                                    coverage=float(valid.mean()), vertices=len(v), triangles=len(f),
                                    accepted_cost=stats(result['cost'][valid]), depth_consistency_relative=stats(residuals),
                                    cycle_pixels=stats(cycles), training_sparse_relative_depth_error=stats(sparse_errors)))
    report.update(vertices=offset, triangles=sum(len(f) for f in faces),
                  supported_pixels=sum(v['supported_pixels'] for v in report['views']))
    if report['triangles'] < 100:
        report['status'] = 'failed_insufficient_supported_surface'
        return
    save_mesh(output, np.concatenate(vertices), np.concatenate(colors), np.concatenate(faces))
    report['status'] = 'partial_surface_internal_checks_only'


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--self-test', action='store_true')
    args = parser.parse_args()
    if args.self_test:
        result = synthetic_control()
        print(json.dumps(result, indent=2))
        return 0 if result['passed'] else 1
    output = ROOT / 'data/world-reconstruction' / ('mvs-' + time.strftime('%Y%m%dT%H%M%SZ', time.gmtime()) + '-' + uuid.uuid4().hex[:8])
    output.mkdir(exist_ok=False)
    started = time.monotonic()
    report = dict(status='running', output=str(output), parameters=PARAMS,
                  coordinate_convention='X_camera = R @ X_world + t; +z forward, +y down',
                  scale='arbitrary; assumed focal 200 at 320x240; not metric',
                  heldout='sourceFrame 11..15 excluded; never loaded or used for thresholds',
                  method='Inverse-depth frontoparallel ZNCC plane sweep; three source patch votes, nonlocal uniqueness, texture; >=2 other depth maps, cycle and parallax checks; edge-rejected adjacent grid triangles only.',
                  limitations=['Photometric/depth consistency is not correct world shape validation.',
                               'Known-plane synthetic control is not a real-scene accuracy benchmark.',
                               'Training sparse residuals reuse SfM support used for depth intervals, not independent accuracy.',
                               'Partial disconnected overlapping view patches; no fusion, no watertightness, no hole fill.',
                               'Low texture, occlusion, forward motion, assumed intrinsics and stylized imagery remain risks.',
                               'Support PNGs are 2D diagnostics, not rendered surface previews; PLY/OBJ contain actual faces.'],
                  versions=dict(numpy=np.__version__, opencv=cv2.__version__), threads=2)
    def timeout(signum, frame):
        raise TimeoutError('120 second CPU experiment wall-time limit')
    signal.signal(signal.SIGALRM, timeout)
    signal.alarm(120)
    try:
        run(output, report)
    except Exception as exc:
        report.update(status='failed', error=f'{type(exc).__name__}: {exc}')
    finally:
        signal.alarm(0)
        report['elapsed_seconds'] = time.monotonic() - started
        report['peak_rss_kib'] = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
        # getrusage's high-water mark can be inherited from the tool launcher's fork.
        status = dict(line.split(':', 1) for line in Path('/proc/self/status').read_text().splitlines() if ':' in line)
        report['linux_process_peak_rss_kib'] = int(status['VmHWM'].split()[0])
        report['linux_process_current_rss_kib'] = int(status['VmRSS'].split()[0])
        report['artifacts'] = [{'file': p.name, 'bytes': p.stat().st_size, 'sha256': sha256(p)} for p in sorted(output.iterdir()) if p.is_file()]
        dump(output / 'report.json', report)
    print(json.dumps({k: report[k] for k in ('status', 'output', 'elapsed_seconds',
                                           'linux_process_peak_rss_kib', 'synthetic_control',
                                           'vertices', 'triangles', 'supported_pixels', 'error')
                      if k in report}, indent=2))
    return 0 if report['status'].startswith('partial_surface') else 1


if __name__ == '__main__':
    raise SystemExit(main())

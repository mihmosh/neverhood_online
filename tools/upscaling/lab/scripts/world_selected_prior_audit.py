"""Read-only selected34 cached-Z compatibility; no geometry or inference output."""
import os
for _name in ('OMP_NUM_THREADS', 'OPENBLAS_NUM_THREADS', 'MKL_NUM_THREADS'):
    os.environ[_name] = '2'

import argparse
from collections import Counter, defaultdict
import hashlib
import json
from pathlib import Path
import time
import uuid

import numpy as np
from PIL import Image

WORLD = Path(__file__).resolve().parents[1] / 'data/world-reconstruction'
PRIOR = WORLD / 'selected-stitch-20261025T082225Z'
MODEL = WORLD / 'selected-sfm-nav-seed-20261025T180614Z-d6670f9d'
MVS = WORLD / 'selected-dense-20261025T191455Z-b5cd223c'
RESERVED = (WORLD / 'selected-heldout-20261025T121304Z-d329a251/manifest.json',
            WORLD / 'selected-heldout-20261025T143620Z-eb0a529f/manifest.json')


def sha(path):
    h = hashlib.sha256()
    with Path(path).open('rb') as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b''):
            h.update(block)
    return h.hexdigest()


def save(path, doc):
    Path(path).write_text(json.dumps(doc, indent=2, allow_nan=False) + '\n')


def summary(values):
    a = np.asarray(values, dtype=float)
    a = a[np.isfinite(a)]
    return {'count': len(a), 'median': float(np.median(a)) if len(a) else None,
            'p90': float(np.percentile(a, 90)) if len(a) else None,
            'p10': float(np.percentile(a, 10)) if len(a) else None}


def point_split(pid):
    return 'test' if int(hashlib.sha256(f'selected34-prior-Z:{pid}'.encode()).hexdigest()[:8], 16) % 5 == 0 else 'fit'


def assert_training(video, frame, rgb_hashes, forbidden_ids, forbidden_rgb):
    if (video, frame) in forbidden_ids or set(rgb_hashes) & forbidden_rgb:
        raise ValueError('Reserved frame identity or exact RGB alias; no pixels may be read')


def sample_depth(depth, rgb, native_xy, native_wh=(320, 240), mixed_limit=.05):
    xy = np.asarray(native_xy, dtype=float).reshape(-1, 2)
    h, w = depth.shape
    mapped = (xy + .5) * (np.array([w, h]) / native_wh) - .5
    good = np.isfinite(mapped).all(axis=1)
    ij = np.floor(np.where(np.isfinite(mapped), mapped, -2)).astype(int)
    good &= (ij[:, 0] >= 0) & (ij[:, 0] + 1 < w) & (ij[:, 1] >= 0) & (ij[:, 1] + 1 < h)
    values = np.full(len(xy), np.nan)
    reasons = np.full(len(xy), 'outside_bilinear_domain', dtype=object)
    ids = np.flatnonzero(good)
    if len(ids):
        x, y = ij[ids].T
        corners = np.stack([depth[y, x], depth[y, x + 1], depth[y + 1, x], depth[y + 1, x + 1]], axis=1)
        colors = np.stack([rgb[y, x], rgb[y, x + 1], rgb[y + 1, x], rgb[y + 1, x + 1]], axis=1)
        finite = np.isfinite(corners).all(axis=1) & (corners > 0).all(axis=1)
        void = (colors == 0).all(axis=2).any(axis=1)
        spread = np.max(corners, axis=1) / np.min(corners, axis=1) - 1.
        mixed = spread > mixed_limit
        reasons[ids] = np.where(~finite, 'invalid_prior_Z', np.where(void, 'pure_black_void', np.where(mixed, 'mixed_depth_over_5percent', 'accepted')))
        dx, dy = (mapped[ids] - ij[ids]).T
        weights = np.array([(1 - dx) * (1 - dy), dx * (1 - dy), (1 - dx) * dy, dx * dy]).T
        accepted = finite & ~void & ~mixed
        values[ids[accepted]] = np.sum(corners[accepted] * weights[accepted], axis=1)
    return values, mapped, reasons


def analyze_rows(rows, frames):
    accepted = [r for r in rows if r['reason'] == 'accepted']
    per_point = defaultdict(list)
    for r in accepted:
        if r['split'] == 'fit':
            per_point[r['point_id']].append(np.log(r['model_Z'] / r['prior_Z']))
    scale = float(np.exp(np.median([np.median(v) for v in per_point.values()]))) if per_point else None
    for r in accepted:
        r['required_scale'] = r['model_Z'] / r['prior_Z']
        if scale is not None:
            r['scaled_prior_Z'] = scale * r['prior_Z']
            r['signed_relative_Z_error'] = r['scaled_prior_Z'] / r['model_Z'] - 1.
            r['absolute_relative_Z_error'] = abs(r['signed_relative_Z_error'])
    def errors(subset):
        by_point = defaultdict(list)
        for r in subset:
            if 'absolute_relative_Z_error' in r:
                by_point[r['point_id']].append(r['absolute_relative_Z_error'])
        return {'observations': summary([v for values in by_point.values() for v in values]),
                'unique_landmarks': summary([np.median(v) for v in by_point.values()])}
    fit_ids = sorted({r['point_id'] for r in accepted if r['split'] == 'fit'})
    test_ids = sorted({r['point_id'] for r in accepted if r['split'] == 'test'})
    assert not set(fit_ids) & set(test_ids)
    per_frame = []
    for frame in frames:
        rr = [r for r in accepted if r['frame'] == frame]
        test = [r for r in rr if r['split'] == 'test']
        per_frame.append({'frame': frame, 'accepted_observations': len(rr),
                          'required_scale_over_whole_video_scale': summary([r['required_scale'] / scale for r in rr]) if scale else summary([]),
                          'test': errors(test), 'fit': errors([r for r in rr if r['split'] == 'fit'])})
    test_errors = errors([r for r in accepted if r['split'] == 'test'])
    point_errors = test_errors['unique_landmarks']
    supported_frames = [r for r in per_frame if r['test']['unique_landmarks']['count'] >= 5]
    support = len(fit_ids) >= 20 and len(test_ids) >= 20 and len(supported_frames) >= 4
    compatible = bool(support and point_errors['median'] <= .10 and point_errors['p90'] <= .25
                      and all(r['test']['unique_landmarks']['median'] <= .15
                              and r['test']['unique_landmarks']['p90'] <= .35
                              and .85 <= r['required_scale_over_whole_video_scale']['median'] <= 1.15
                              for r in supported_frames))
    return {'positive_whole_video_scale': scale, 'fit_point_ids': fit_ids, 'test_point_ids': test_ids,
            'fit': errors([r for r in accepted if r['split'] == 'fit']), 'test': test_errors,
            'per_frame': per_frame, 'rejections': dict(Counter(r['reason'] for r in rows if r['reason'] != 'accepted')),
            'sufficient_landmark_support': support, 'one_scale_compatible': compatible}


def curvature(depth, rgb, roi, scale, K):
    h, w = depth.shape
    yy, xx = np.mgrid[:h, :w]
    native = (np.stack([xx, yy], axis=-1) + .5) * np.array([320 / w, 240 / h]) - .5
    x0, y0, x1, y1 = roi
    mask = ((native[..., 0] >= x0) & (native[..., 0] < x1)
            & (native[..., 1] >= y0) & (native[..., 1] < y1)
            & np.isfinite(depth) & (depth > 0) & (rgb != 0).any(axis=-1))
    selected = depth[mask].astype(float)
    if len(selected) < 6:
        return {'native_roi': roi, 'prior_pixels': len(selected)}
    rays = np.c_[native[mask], np.ones(mask.sum())] @ np.linalg.inv(K).T
    A = np.c_[rays[:, :2], np.ones(len(rays))]
    inverse = 1. / selected
    coefficients = np.linalg.lstsq(A, inverse, rcond=None)[0]
    residual = abs(A @ coefficients - inverse) / np.median(inverse)
    return {'native_roi': roi, 'prior_pixels': len(selected), 'raw_Z': summary(selected),
            'scaled_Z': summary(selected * scale) if scale else None,
            'inverse_Z_plane_normalized_residual': summary(residual),
            'interpretation': 'Nonzero residual describes raw prior nonplanarity only; not a verified surface or a greenhouse segmentation.'}


def audit(prior=PRIOR, model=MODEL, mvs=MVS, max_seconds=90.):
    if not 0 < max_seconds <= 90:
        raise ValueError('CPU diagnostic budget must be <=90 seconds')
    if hasattr(os, 'sched_getaffinity'):
        os.sched_setaffinity(0, sorted(os.sched_getaffinity(0))[:2])
    start = time.monotonic()
    prior, model, mvs = Path(prior), Path(model), Path(mvs) if mvs else None
    top = json.loads((prior / 'manifest.json').read_text())
    snapshot = json.loads((model / 'source-snapshot.json').read_text())
    selected = top['selectedVideos']
    if len(selected) != 34 or selected != snapshot['selectedVideos'] or top['scopeFingerprint'] != snapshot['scopeFingerprint']:
        raise ValueError('Only the frozen selected34 scope is permitted')
    forbidden_ids, forbidden_rgb = set(), set()
    paths = [prior / 'manifest.json', model / 'source-snapshot.json', model / 'component-000/cameras.json',
             model / 'component-000/points.json', WORLD / 'zone-map/project.json', *RESERVED]
    for path in RESERVED:
        for r in json.loads(path.read_text())['observations']:
            forbidden_ids.add((r['videoId'], r['frame']))
            forbidden_rgb.add(r['rgbSHA256'])
    expected = {str(p): sha(p) for p in paths}
    def remember(path):
        expected.setdefault(str(path), sha(path))
    camera_rows = json.loads((model / 'component-000/cameras.json').read_text())['cameras']
    cameras = {r['image']: r for r in camera_rows}
    by_alias = {}
    for c in camera_rows:
        for a in c['aliases']:
            if a['videoId'] in selected:
                assert_training(a['videoId'], a['frame'], [a['rgbSHA256']], forbidden_ids, forbidden_rgb)
                by_alias[(a['videoId'], a['frame'])] = c
    by_image = defaultdict(list)
    for p in json.loads((model / 'component-000/points.json').read_text()):
        for ob in p['observations']:
            by_image[ob['image']].append((int(p['id']), p['xyz'], ob['xy']))
    mvs_by_image = {}
    mvs_summary = None
    if mvs:
        for name in ('report.json', 'cameras.json', 'validated-samples.npz'):
            remember(mvs / name)
        mr = json.loads((mvs / 'report.json').read_text())
        mc = json.loads((mvs / 'cameras.json').read_text())['cameras']
        if set(mr['selectedVideos']) != set(selected):
            raise ValueError('MVS is outside selected34 scope')
        with np.load(mvs / 'validated-samples.npz', allow_pickle=False) as a:
            refs, pixels, vertices = a['reference_indices'], a['pixels'], a['vertices']
        for i, c in enumerate(mc):
            ids = np.flatnonzero(refs == i)
            if len(ids):
                if not np.allclose(c['K'], cameras[c['image']]['K']) or not np.allclose(c['R'], cameras[c['image']]['R']) or not np.allclose(c['t'], cameras[c['image']]['t']):
                    raise ValueError('MVS/model camera mismatch')
                native_xy = (pixels[ids] + .5) * np.array([320 / mr['params']['width'], 240 / mr['params']['height']]) - .5
                mvs_by_image[c['image']] = (native_xy, vertices[ids])
        mvs_summary = {'input_samples': len(vertices), 'role': 'Existing multi-view-verified samples, NEVER used to fit prior scale'}
    out = WORLD / ('selected-prior-audit-' + time.strftime('%Y%m%dT%H%M%SZ', time.gmtime()) + '-' + uuid.uuid4().hex[:8])
    out.mkdir(mode=0o700)
    (out / 'videos').mkdir()
    results, greenhouse = [], None
    for video in selected:
        if time.monotonic() - start > max_seconds - 5:
            raise TimeoutError('Bounded diagnostic stopped before final source audit')
        clip = prior / 'clips' / video
        manifest = json.loads((clip / 'manifest.json').read_text())
        samples = manifest['inputs']
        if manifest['selectedVideos'] != [video] or len(samples) != 8:
            raise ValueError('Expected exactly eight cached native inputs per selected video')
        for s in samples:
            assert_training(video, s['sourceVideoFrame'], [a['rgbSHA256'] for a in s['aliases']], forbidden_ids, forbidden_rgb)
        for name in ('manifest.json', 'predictions.npz', 'run.json'):
            remember(clip / name)
        run = json.loads((clip / 'run.json').read_text())
        if run['resolution']['native_wh'] != [320, 240] or run['resolution']['processed_wh'] != [224, 168] or run['resolution']['crop'] is not None:
            raise ValueError('Unexpected prior raster geometry')
        with np.load(clip / 'predictions.npz', allow_pickle=False) as a:
            z, rgb, cam_z = a['depth_z'][..., 0], a['rgb'], a['pts3d_cam'][..., 2]
        if z.shape != (8, 168, 224) or not np.array_equal(z, cam_z):
            raise ValueError('Raw depth_Z differs from camera-space points.Z')
        rows, checks, frame_data = [], [], []
        for index, s in enumerate(samples):
            frame = int(s['sourceVideoFrame'])
            path = clip / s['file']
            remember(path)
            with Image.open(path) as im:
                native = np.asarray(im.convert('RGB'))
                method = Image.Resampling.LANCZOS if run['resolution']['interpolation'] == 'LANCZOS' else Image.Resampling.BICUBIC
                processed = np.asarray(im.convert('RGB').resize((224, 168), method))
            digest = hashlib.sha256(native.tobytes()).hexdigest()
            if native.shape != (240, 320, 3) or not all(a['rgbSHA256'] == digest for a in s['aliases']) or not np.array_equal(processed, rgb[index]):
                raise ValueError('Cached prediction RGB does not exactly match its processed native alias')
            c = by_alias.get((video, frame))
            checks.append({'frame': frame, 'prior_index': index, 'registered': c is not None,
                           'native_path': str(path), 'native_RGB_SHA256': digest,
                           'processed_RGB_SHA256': hashlib.sha256(processed.tobytes()).hexdigest(),
                           'processed_RGB_exact': True})
            frame_data.append((index, frame, c))
            anchors = by_image[c['image']] if c else []
            if not anchors:
                continue
            xy = np.array([r[2] for r in anchors])
            values, mapped, reasons = sample_depth(z[index], rgb[index], xy)
            xyz = np.array([r[1] for r in anchors])
            physical = xyz @ np.asarray(c['R']).T + c['t']
            if np.any(physical[:, 2] <= 0):
                raise ValueError('Accepted physical anchor has nonpositive depth')
            for j, (pid, X, uv) in enumerate(anchors):
                rows.append({'point_id': pid, 'split': point_split(pid), 'frame': frame, 'prior_index': index,
                             'image': c['image'], 'native_xy': uv, 'prior_xy': mapped[j].tolist(),
                             'world_XYZ': X, 'model_Z': float(physical[j, 2]),
                             'prior_Z': float(values[j]) if np.isfinite(values[j]) else None, 'reason': str(reasons[j])})
        fitted = analyze_rows(rows, [s['sourceVideoFrame'] for s in samples])
        scale = fitted['positive_whole_video_scale']
        dense_checks = []
        for index, frame, c in frame_data:
            if c is None:
                continue
            xy, vertices = mvs_by_image.get(c['image'], (np.empty((0, 2)), np.empty((0, 3))))
            values, _, reason = sample_depth(z[index], rgb[index], xy)
            valid = reason == 'accepted'
            physical = vertices @ np.asarray(c['R']).T + c['t']
            errors = abs(scale * values[valid] / physical[valid, 2] - 1.) if scale else []
            dense_checks.append({'frame': frame, 'existing_MVS_verified_pixels': len(xy),
                                 'prior_vs_MVS_relative_Z_error': summary(errors),
                                 'MVS_samples_used_for_scale_fit': 0})
            if video == '000a0145' and frame == 17:
                rois = {'beige_front': [50, 110, 118, 177], 'green_dome': [40, 40, 112, 105]}
                regions = {}
                for label, roi in rois.items():
                    region = curvature(z[index], rgb[index], roi, scale, np.asarray(c['K']))
                    x0, y0, x1, y1 = roi
                    region_rows = [r for r in rows if r['frame'] == frame and x0 <= r['native_xy'][0] < x1 and y0 <= r['native_xy'][1] < y1]
                    region['landmark_observations'] = len(region_rows)
                    region['test_relative_Z_error'] = summary([r['absolute_relative_Z_error'] for r in region_rows if r['split'] == 'test' and 'absolute_relative_Z_error' in r])
                    region['MVS_verified_pixels'] = int(np.sum((xy[:, 0] >= x0) & (xy[:, 0] < x1) & (xy[:, 1] >= y0) & (xy[:, 1] < y1)))
                    regions[label] = region
                greenhouse = {'video': video, 'frame': frame, 'image': c['image'], 'prior_index': index,
                              'source_pair_check': checks[index], 'regions': regions,
                              'ROI_policy': 'Descriptive native rectangles on the requested training frame; never used for scale fitting or gate selection.'}
        doc = {'video': video, **fitted, 'source_pairs': checks, 'observations': rows,
               'MVS_comparison': dense_checks,
               'surface_label': 'PRIOR_GUIDED_INFERRED_ONLY' if fitted['one_scale_compatible'] else 'STOP_INCOMPATIBLE_OR_UNSUPPORTED',
               'limitations': 'Held-out landmark IDs belong to the TRAINING reconstruction, not fresh photographs. No single-view depth is multi-camera verification.'}
        save(out / 'videos' / (video + '.json'), doc)
        results.append({k: doc[k] for k in ('video', 'positive_whole_video_scale', 'fit', 'test', 'per_frame', 'rejections', 'sufficient_landmark_support', 'one_scale_compatible', 'surface_label')})
    unchanged = all(sha(Path(p)) == digest for p, digest in expected.items())
    if not unchanged:
        raise ValueError('Raw prior/model/project inputs changed')
    save(out / 'source-input-sha256.json', expected)
    report = {'output': str(out), 'source_model': str(model), 'source_prior': str(prior),
              'selectedVideos': selected, 'scopeFingerprint': snapshot['scopeFingerprint'], 'videos': results,
              'greenhouse': greenhouse, 'MVS': mvs_summary,
              'policy': {'scale': 'ONE positive scale per whole eight-frame video; median log ratio per fit point, then median across fit points',
                         'split': 'Global deterministic pointID SHA256 mod5 test; no physical point in both fit/test',
                         'sample': '(native_xy+.5)*[224/320,168/240]-.5; bilinear; reject any black corner, invalidZ, max/min Z-1>5%',
                         'compatibility_gate': '>=20fit/20testpoints, >=4frames with>=5testpoints; testpoint median<=10%,p90<=25%; each supported frame median<=15%,p90<=35%,median requiredscale/global in[.85,1.15]',
                         'forbidden_frame_metadata_count': len(forbidden_ids), 'heldout_frame_pixels_read': False,
                         'no_prior_K_or_rayfield_used_as_physical_calibration': True},
              'compatible_videos': [r['video'] for r in results if r['one_scale_compatible']],
              'source_inputs_unchanged': unchanged, 'elapsed_seconds': time.monotonic() - start,
              'status': 'diagnostic_only_no_geometry_no_fusion_no_promotion'}
    save(out / 'report.json', report)
    print(json.dumps({'output': str(out), 'compatible_videos': report['compatible_videos'],
                      'elapsed_seconds': report['elapsed_seconds'], 'source_inputs_unchanged': unchanged}, indent=2))
    return report


if __name__ == '__main__':
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('--prior', type=Path, default=PRIOR)
    p.add_argument('--model', type=Path, default=MODEL)
    p.add_argument('--mvs', type=Path, default=MVS)
    p.add_argument('--max-seconds', type=float, default=90.)
    args = p.parse_args()
    audit(args.prior, args.model, args.mvs, args.max_seconds)

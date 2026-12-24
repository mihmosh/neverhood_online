#!/usr/bin/env python3
"""Diagnostic red-cap association, centroid rays, depths and sparse tracks. No edits to geometry."""
import os
for _key in ('OMP_NUM_THREADS', 'OPENBLAS_NUM_THREADS', 'MKL_NUM_THREADS', 'NUMEXPR_NUM_THREADS'):
    os.environ[_key] = '2'

import argparse
from collections import Counter
from pathlib import Path
import time
import uuid

import cv2
import numpy as np
from scipy.ndimage import binary_fill_holes
from scipy.optimize import least_squares
from scipy.spatial import cKDTree

from world_hybrid_prior import digest, read_json, write_json
from world_sparse import stats

ROOT = Path(__file__).resolve().parents[1]
BASE = ROOT/'data/world-reconstruction'
PRIOR = BASE/'field-prior-20261024T112030Z-62e4c1b0'
SFM = BASE/'neighborhood-sfm-20261024T105006Z-18fd20d0/neural-prior/component-0'
SETTINGS = {'HSV_hue_max': 12, 'HSV_hue_min_wrap': 170, 'HSV_saturation_min': 100,
            'HSV_value_min': 55, 'horizontal_opening_wh': [15, 3], 'closing_wh': [7, 5],
            'minimum_component_area': 60, 'minimum_width_height_ratio': 1.35,
            'cropped_minimum_width_height_ratio': .3,
            'ray_ransac_threshold_px': 5., 'ray_ransac_trials': 1000,
            'ray_huber_delta_px': 3., 'seed': 42, 'sparse_mask_dilation_px': 2}


def red_candidates(rgb):
    hsv = cv2.cvtColor(rgb, cv2.COLOR_RGB2HSV)
    raw = (((hsv[..., 0] <= SETTINGS['HSV_hue_max']) | (hsv[..., 0] >= SETTINGS['HSV_hue_min_wrap'])) &
           (hsv[..., 1] >= SETTINGS['HSV_saturation_min']) & (hsv[..., 2] >= SETTINGS['HSV_value_min']))
    opened = cv2.morphologyEx(raw.astype(np.uint8), cv2.MORPH_OPEN,
                             np.ones(SETTINGS['horizontal_opening_wh'][::-1], np.uint8))
    closed = cv2.morphologyEx(opened, cv2.MORPH_CLOSE,
                             cv2.getStructuringElement(cv2.MORPH_ELLIPSE, tuple(SETTINGS['closing_wh'])))
    count, labels, components, _ = cv2.connectedComponentsWithStats(closed)
    candidates = []
    for i in range(1, count):
        x, y, w, h, area = map(int, components[i])
        clipped = x <= 1 or y <= 1 or x+w >= rgb.shape[1]-1 or y+h >= rgb.shape[0]-1
        minimum_aspect = SETTINGS['cropped_minimum_width_height_ratio'] if clipped else SETTINGS['minimum_width_height_ratio']
        if area < SETTINGS['minimum_component_area'] or w/h < minimum_aspect:
            continue
        mask = binary_fill_holes(labels == i)
        yy, xx = np.nonzero(mask)
        candidates.append({'mask': mask, 'center': [float(xx.mean()), float(yy.mean())],
                           'bbox': [x, y, w, h], 'area': int(mask.sum()), 'aspect': w/h, 'clipped': clipped})
    return raw, candidates


def project(X, K, pose):
    local = (np.asarray(X)-pose[:3, 3]) @ pose[:3, :3]
    q = np.asarray(local) @ K.T
    return q[..., :2]/q[..., 2:], local[..., 2]


def choose_candidate(candidates, predicted=None, reference_aspect=3.):
    if not candidates:
        return None
    def score(c):
        shape = .25*abs(np.log(c['aspect']/reference_aspect))
        if predicted is None:
            return -c['area']/(1+shape)
        distance = np.linalg.norm(np.asarray(c['center'])-predicted)/max(c['bbox'][2], 1)
        return distance+shape-.015*np.log(max(c['area'], 1))
    return min(candidates, key=score)


def ray_data(centers, Ks, poses):
    rays = np.stack([np.linalg.solve(K, [*uv, 1.]) @ pose[:3, :3].T for uv, K, pose in zip(centers, Ks, poses)])
    rays /= np.linalg.norm(rays, axis=1)[:, None]
    camera_centers = np.asarray(poses)[:, :3, 3]
    P = np.eye(3)[None]-rays[:, :, None]*rays[:, None, :]
    return rays, camera_centers, P


def fit_center(centers, Ks, poses):
    centers, Ks, poses = np.asarray(centers), np.asarray(Ks), np.asarray(poses)
    if len(centers) < 3:
        raise ValueError('At least3 cap observations required')
    rays, camera_centers, P = ray_data(centers, Ks, poses)
    baseline = float(np.max(np.linalg.norm(camera_centers[:, None]-camera_centers[None], axis=-1)))
    if baseline < 1e-10:
        raise ValueError('No camera baseline: centroid triangulation is unobservable')
    rng = np.random.default_rng(SETTINGS['seed'])
    best, best_score = None, None
    def errors(X):
        uv, z = zip(*(project(X, K, pose) for K, pose in zip(Ks, poses)))
        return np.linalg.norm(np.asarray(uv)-centers, axis=1), np.asarray(z)
    for _ in range(SETTINGS['ray_ransac_trials']):
        ids = rng.choice(len(centers), 2, replace=False)
        A = P[ids].sum(0)
        if np.linalg.cond(A) > 1e8:
            continue
        X = np.linalg.solve(A, np.einsum('nij,nj->i', P[ids], camera_centers[ids]))
        err, z = errors(X)
        inliers = (err < SETTINGS['ray_ransac_threshold_px']) & (z > 0)
        score = (int(inliers.sum()), -float(np.median(err[inliers])) if inliers.any() else -1e9)
        if best_score is None or score > best_score:
            best_score, best = score, X
    if best is None:
        raise ValueError('All centroid-ray pairs were ill conditioned')
    def residual(X):
        return np.concatenate([project(X, K, pose)[0]-uv for uv, K, pose in zip(centers, Ks, poses)])
    fitted = least_squares(residual, best, loss='huber', f_scale=SETTINGS['ray_huber_delta_px'], max_nfev=1000)
    X = fitted.x
    err, z = errors(X)
    eig = np.linalg.eigvalsh(P.sum(0))
    # Independent ray conditioning, not a composed-pose identity test.
    pair_angles = np.degrees(np.arccos(np.clip(rays @ rays.T, -1, 1)))
    angles = pair_angles[np.triu_indices(len(rays), 1)]
    return X, {'world_center': X.tolist(), 'ransac_inliers': best_score[0],
               'solver_success': bool(fitted.success), 'all_errors_px': err.tolist(),
               'all_positive_depth': bool((z > 0).all()), 'ray_normal_eigenvalues': eig.tolist(),
               'ray_condition_number': float(eig[-1]/eig[0]) if eig[0] > 1e-12 else None,
               'camera_diameter_arbitrary': baseline, 'ray_pair_angles_deg': stats(angles),
               'all_reprojection_px': stats(err),
               'limitations': 'Filled silhouette centroid is an approximate view-dependent observation, not a repeatable 3D feature or ground truth; robust fit does not delete any reported residual.'}


def cluster_points(X, eps, minimum=3):
    X = np.asarray(X, dtype=float).reshape(-1, 3)
    if not len(X):
        return np.empty(0, dtype=int)
    tree = cKDTree(X)
    neighbors = tree.query_ball_point(X, eps)
    core = np.array([len(ids) >= minimum for ids in neighbors])
    labels = np.full(len(X), -1, int)
    label = 0
    for i in range(len(X)):
        if not core[i] or labels[i] >= 0:
            continue
        queue = [i]; labels[i] = label
        while queue:
            j = queue.pop()
            for k in neighbors[j]:
                if labels[k] < 0:
                    labels[k] = label
                    if core[k]:
                        queue.append(k)
        label += 1
    return labels


def contacts(out, rgb, masks, selections):
    for start in range(0, len(rgb), 16):
        count = min(16, len(rgb)-start)
        sheet = np.full((((count+3)//4)*290, 4*336, 3), 24, np.uint8)
        for k in range(count):
            i = start+k
            tile = rgb[i].copy()
            contours, _ = cv2.findContours(masks[i].astype(np.uint8), cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
            cv2.drawContours(tile, contours, -1, (0, 255, 80), 1)
            row = selections[i]
            if row['selected']:
                xy = tuple(np.rint(row['center']).astype(int))
                cv2.drawMarker(tile, xy, (255, 255, 255), cv2.MARKER_CROSS, 10, 1)
                pred = tuple(np.rint(row['projected_common_center']).astype(int))
                cv2.drawMarker(tile, pred, (0, 255, 255), cv2.MARKER_TILTED_CROSS, 10, 1)
            x, y = (k % 4)*336, (k//4)*290
            sheet[y:y+252, x:x+336] = tile
            label = f"{i}: {row['sample']['sourceClipHash']} f{row['sample']['sourceVideoFrame']}"
            cv2.putText(sheet, label, (x+3, y+266), cv2.FONT_HERSHEY_SIMPLEX, .42, (255, 255, 255), 1)
            text = f"cap w={row.get('bbox', [0,0,0])[2]} err={row.get('reprojection_error_px', -1):.2f}px" if row['selected'] else 'NO CAP CANDIDATE'
            cv2.putText(sheet, text, (x+3, y+283), cv2.FONT_HERSHEY_SIMPLEX, .42, (255, 230, 150), 1)
        cv2.imwrite(str(out/f'cap-contact-{start//16+1}.png'), cv2.cvtColor(sheet, cv2.COLOR_RGB2BGR))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--prior', type=Path, default=PRIOR)
    parser.add_argument('--sfm', type=Path, default=SFM)
    args = parser.parse_args()
    cv2.setNumThreads(2)
    started = time.monotonic()
    prior, sfm = args.prior.resolve(), args.sfm.resolve()
    metadata = read_json(prior/'run.json')
    paths = [prior/n for n in ('run.json', 'predictions.npz', 'field-report.json')]
    paths += [sfm/n for n in ('cameras.json', 'points.json')]
    source_prior = Path(metadata['source_prior'])
    paths.append(source_prior/'calibration.json')
    hashes = {str(p): digest(p) for p in paths}
    if hashes[str(prior/'predictions.npz')] != metadata['artifacts']['predictions.npz']['sha256']:
        raise ValueError('Dense archive hash mismatch')
    with np.load(prior/'predictions.npz', allow_pickle=False) as archive:
        arrays = {k: archive[k] for k in ('rgb', 'depth_z', 'pre_field_depth_z', 'raw_depth_z', 'intrinsics', 'camera_poses', 'log_depth_correction', 'field_anchor_weight')}
    rgb, K, poses = arrays['rgb'], arrays['intrinsics'], arrays['camera_poses']
    samples = metadata['samples']
    primary = [i for i, s in enumerate(samples) if s['sourceClipHash'] == '020c1001']
    candidates, raw_masks = [], []
    for image in rgb:
        raw, cs = red_candidates(image)
        raw_masks.append(raw); candidates.append(cs)
    selected = [None]*len(samples)
    for i in primary:
        selected[i] = choose_candidate(candidates[i])
    good_primary = [i for i in primary if selected[i] is not None and not selected[i]['clipped']]
    Xprimary, primary_fit = fit_center([selected[i]['center'] for i in good_primary], K[good_primary], poses[good_primary])
    aspect = float(np.median([selected[i]['aspect'] for i in good_primary]))
    for i in range(len(samples)):
        if i not in primary:
            prediction, _ = project(Xprimary, K[i], poses[i])
            selected[i] = choose_candidate(candidates[i], prediction, aspect)
    selected_indices = [i for i, c in enumerate(selected) if c is not None]
    good = [i for i in selected_indices if not selected[i]['clipped']]
    X, all_fit = fit_center([selected[i]['center'] for i in good], K[good], poses[good])
    primary_fit['indices'] = good_primary; all_fit['indices'] = good
    all_fit['cropped_views_not_fit'] = [i for i in selected_indices if selected[i]['clipped']]
    all_fit['crop_policy'] = 'Cropped silhouettes remain segmented and reported, but their truncated centroids are not valid common-center ray observations and do not enter triangulation.'
    masks = np.zeros(rgb.shape[:3], bool)
    scales = [float(selected[i]['bbox'][2]*project(X, K[i], poses[i])[1]/K[i, 0, 0]) for i in good]
    cap_width_world = float(np.median(scales))
    old_calibration = {f['sample']['sfm_image']: f for f in read_json(source_prior/'calibration.json')['frames']}
    field_report = {f['sample']['sfm_image']: f for f in read_json(prior/'field-report.json')['frames']}
    selections = []
    for i, sample in enumerate(samples):
        c = selected[i]
        row = {'index': i, 'sample': sample, 'selected': c is not None,
               'candidates': [{k: v for k, v in a.items() if k != 'mask'} for a in candidates[i]]}
        selections.append(row)
        if c is None:
            continue
        masks[i] = c['mask']
        uv, center_z = project(X, K[i], poses[i])
        uv_primary, _ = project(Xprimary, K[i], poses[i])
        error = float(np.linalg.norm(uv-c['center']))
        row.update({k: v for k, v in c.items() if k != 'mask'})
        row.update(projected_common_center=uv.tolist(), projected_primary_center=uv_primary.tolist(),
                   reprojection_error_px=error, reprojection_error_over_cap_width=error/c['bbox'][2],
                   primary_reprojection_error_px=float(np.linalg.norm(uv_primary-c['center'])), target_center_z=float(center_z),
                   centroid_used_in_fit=not c['clipped'])
        scale = next(m['scale'] for m in old_calibration[sample['sfm_image']]['models'] if m['method'] == 'positive_depth_scale')
        rawz = arrays['raw_depth_z'][i, ..., 0]
        stages = {'original_raw': rawz, 'raw_scale_only_in_sfm_gauge': rawz*scale,
                  'global_calibrated': arrays['pre_field_depth_z'][i, ..., 0], 'field': arrays['depth_z'][i, ..., 0]}
        row['depth_stages'] = {}
        for name, depth in stages.items():
            median_z = float(np.median(depth[masks[i]]))
            stage = {'median_z': median_z, 'p10_p90_z': np.percentile(depth[masks[i]], [10, 90]).tolist(),
                     'gauge': 'source neural batch units; NOT directly comparable to SfM centerZ' if name == 'original_raw' else 'joint SfM arbitrary units'}
            if name != 'original_raw':
                ray = np.linalg.solve(K[i], [*c['center'], 1.])
                lifted = (ray*median_z) @ poses[i, :3, :3].T+poses[i, :3, 3]
                stage.update(ratio_to_centroid_z=median_z/center_z, lifted_centroid_world=lifted.tolist(),
                             distance_to_common_center_over_cap_width=float(np.linalg.norm(lifted-X)/cap_width_world))
            row['depth_stages'][name] = stage
        cap_observations = []
        for o in field_report[sample['sfm_image']]['observations']:
            x, y = np.rint(o['xy_processed']).astype(int)
            if 0 <= y < masks.shape[1] and 0 <= x < masks.shape[2] and masks[i, y, x]:
                cap_observations.append(dict(point_id=o['point_id'], split=o['split'], reliable=o['reliable'],
                                             raw_red_pixel=bool(raw_masks[i][y, x]), excluded_reasons=o['excluded_reasons']))
        anchors = [o for o in cap_observations if o['split'] == 'inner_fit' and o['reliable']]
        logfield = arrays['log_depth_correction'][i, ..., 0]
        row['field_diagnostic'] = {'cap_landmark_observations': cap_observations, 'reliable_fit_anchors_in_cap': len(anchors),
            'fit_anchors_on_red': sum(o['raw_red_pixel'] for o in anchors),
            'fit_anchors_on_nonred': sum(not o['raw_red_pixel'] for o in anchors),
            'median_log_correction_cap': float(np.median(logfield[masks[i]])),
            'median_log_correction_red': float(np.median(logfield[masks[i] & raw_masks[i]])) if (masks[i] & raw_masks[i]).any() else None,
            'median_log_correction_nonred': float(np.median(logfield[masks[i] & ~raw_masks[i]])) if (masks[i] & ~raw_masks[i]).any() else None,
            'anchor_weight_sum_in_cap': float(arrays['field_anchor_weight'][i][masks[i]].sum())}
    byname = {s['sfm_image']: i for i, s in enumerate(samples)}
    T = np.array(metadata['resolution']['pixel_center_matrix'])
    expanded = np.stack([cv2.dilate(m.astype(np.uint8), np.ones((5, 5), np.uint8)).astype(bool) for m in masks])
    tracks = []
    for point in read_json(sfm/'points.json'):
        inside = []
        for o in point['observations']:
            i = byname[o['image']]
            xy = (T @ [*o['xy'], 1])[:2]
            x, y = np.rint(xy).astype(int)
            if 0 <= x < expanded.shape[2] and 0 <= y < expanded.shape[1] and expanded[i, y, x]:
                inside.append({'index': i, 'image': o['image'], 'clip': samples[i]['sourceClipHash'],
                               'xy_processed': xy.tolist(),
                               'normalized_cap_uv': ((xy-np.array(selected[i]['bbox'][:2]))/selected[i]['bbox'][2:]).tolist(),
                               'raw_red_pixel': bool(raw_masks[i][y, x]), 'reprojection_error_native_px': o['error_px']})
        if len(inside) >= 3:
            tracks.append({'point_id': point['id'], 'xyz': point['xyz'], 'rgb': point['rgb'],
                'track_length': len(point['observations']), 'inside_cap_views': inside,
                'inside_fraction': len(inside)/len(point['observations']), 'parallax_deg': point['max_parallax_deg'],
                'distance_to_common_center_over_cap_width': float(np.linalg.norm(np.array(point['xyz'])-X)/cap_width_world)})
    labels = cluster_points([t['xyz'] for t in tracks], eps=.15*cap_width_world)
    for t, label in zip(tracks, labels):
        t['cluster'] = int(label)
    clusters = []
    for label in sorted(set(labels)):
        subset = [t for t in tracks if t['cluster'] == label]
        xyz = np.array([t['xyz'] for t in subset])
        uv = np.array([o['normalized_cap_uv'] for t in subset for o in t['inside_cap_views']])
        primary_uv = {}
        for i in primary:
            obs = [o for t in subset for o in t['inside_cap_views'] if o['index'] == i]
            if obs:
                values = np.array([o['normalized_cap_uv'] for o in obs])
                primary_uv[str(samples[i]['sourceVideoFrame'])] = {'count': len(obs), 'uv_p10_median_p90': np.percentile(values, [10, 50, 90], axis=0).tolist()}
        clusters.append({'label': int(label), 'points': len(subset), 'median_xyz': np.median(xyz, axis=0).tolist(),
                         'radius_from_median': stats(np.linalg.norm(xyz-np.median(xyz, axis=0), axis=1)),
                         'normalized_cap_uv_p10_median_p90': np.percentile(uv, [10, 50, 90], axis=0).tolist(),
                         'primary_frame_uv': primary_uv,
                         'primary_source_frame_observations': dict(Counter(str(samples[o['index']]['sourceVideoFrame']) for t in subset for o in t['inside_cap_views'] if o['clip'] == '020c1001')),
                         'source_clip_observations': dict(Counter(o['clip'] for t in subset for o in t['inside_cap_views']))})
    main_clusters = sorted([c for c in clusters if c['label'] >= 0], key=lambda c: -c['points'])[:2]
    group_fits = []
    if len(main_clusters) == 2:
        counts = [{i: sum(o['index'] == i for t in tracks if t['cluster'] == c['label'] for o in t['inside_cap_views']) for i in good} for c in main_clusters]
        for k, c in enumerate(main_clusters):
            ids = [i for i in good if counts[k][i] >= 3 and counts[k][i] >= 2*max(1, counts[1-k][i])]
            row = {'cluster': c['label'], 'indices': ids, 'policy': 'Uncropped views with >=3 inside-cap observations in this cluster and >=2x the other large cluster'}
            if len(ids) >= 3:
                try:
                    Xgroup, fit = fit_center([selected[i]['center'] for i in ids], K[ids], poses[ids])
                    row.update(fit=fit, all_uncropped_cross_errors_px=[float(np.linalg.norm(project(Xgroup, K[i], poses[i])[0]-selected[i]['center'])) for i in good])
                except ValueError as exc:
                    row['failure'] = str(exc)
            group_fits.append(row)
    cluster_separation = []
    cross_cluster_pixel_pairs = []
    for j, a in enumerate(main_clusters):
        for b in main_clusters[j+1:]:
            distance = float(np.linalg.norm(np.array(a['median_xyz'])-b['median_xyz']))
            cluster_separation.append({'clusters': [a['label'], b['label']], 'distance_arbitrary': distance,
                                       'distance_over_cap_width': distance/cap_width_world})
            for i in good:
                obs_a = [(t, o) for t in tracks if t['cluster'] == a['label'] for o in t['inside_cap_views'] if o['index'] == i]
                obs_b = [(t, o) for t in tracks if t['cluster'] == b['label'] for o in t['inside_cap_views'] if o['index'] == i]
                if not obs_a or not obs_b:
                    continue
                interior = cv2.erode(masks[i].astype(np.uint8), np.ones((7, 7), np.uint8)).astype(bool)
                d, nearest = cKDTree([o['xy_processed'] for t, o in obs_b]).query([o['xy_processed'] for t, o in obs_a])
                for j, (distance_px, k) in enumerate(zip(d, nearest)):
                    if distance_px > 2:
                        continue
                    ta, oa = obs_a[j]; tb, ob = obs_b[int(k)]
                    x, y = np.rint(oa['xy_processed']).astype(int)
                    if not interior[y, x]:
                        continue
                    separation = float(np.linalg.norm(np.array(ta['xyz'])-tb['xyz']))
                    cross_cluster_pixel_pairs.append({'index': i, 'image': samples[i]['sfm_image'],
                        'point_ids': [ta['point_id'], tb['point_id']], 'xy': [oa['xy_processed'], ob['xy_processed']],
                        'pixel_distance': float(distance_px), 'world_distance': separation,
                        'world_distance_over_cap_width': separation/cap_width_world})
    perclip = {}
    for clip in sorted({s['sourceClipHash'] for s in samples}):
        rows = [r for r in selections if r['sample']['sourceClipHash'] == clip and r['selected']]
        perclip[clip] = {'selected_views': len(rows),
            'centroid_reprojection_px': stats([r['reprojection_error_px'] for r in rows]),
            'centroid_reprojection_over_cap_width': stats([r['reprojection_error_over_cap_width'] for r in rows]),
            'primary_center_reprojection_px': stats([r['primary_reprojection_error_px'] for r in rows]),
            'uncropped_centroid_reprojection_px': stats([r['reprojection_error_px'] for r in rows if not r['clipped']]),
            'cropped_views': sum(r['clipped'] for r in rows),
            'median_depth_to_center_ratios': {stage: float(np.median([r['depth_stages'][stage]['ratio_to_centroid_z'] for r in rows])) if rows else None
                 for stage in ('raw_scale_only_in_sfm_gauge', 'global_calibrated', 'field')},
            'uncropped_median_depth_to_center_ratios': {stage: float(np.median([r['depth_stages'][stage]['ratio_to_centroid_z'] for r in rows if not r['clipped']])) if any(not r['clipped'] for r in rows) else None
                 for stage in ('raw_scale_only_in_sfm_gauge', 'global_calibrated', 'field')}}
    out = BASE/('object-consistency-'+time.strftime('%Y%m%dT%H%M%SZ', time.gmtime())+'-'+uuid.uuid4().hex[:8])
    out.mkdir(mode=0o700)
    contacts(out, rgb, masks, selections)
    examples = [primary[0], primary[10], primary[-1], 20, 44, 49]
    sheet = np.zeros((2*285, 3*336, 3), np.uint8)
    colors = {0: (0, 255, 255), 1: (255, 80, 255), 2: (80, 255, 80), 3: (255, 200, 0), -1: (180, 180, 180)}
    for j, i in enumerate(examples):
        image = rgb[i].copy()
        for t in tracks:
            for o in t['inside_cap_views']:
                if o['index'] == i:
                    xy = tuple(np.rint(o['xy_processed']).astype(int))
                    cv2.circle(image, xy, 2, colors.get(t['cluster'], (255, 255, 255)), 1)
        y, x = (j//3)*285, (j % 3)*336
        sheet[y:y+252, x:x+336] = image
        cv2.putText(sheet, f"{i}: {samples[i]['sourceClipHash']} f{samples[i]['sourceVideoFrame']}", (x+3, y+270), cv2.FONT_HERSHEY_SIMPLEX, .43, (255,255,255), 1)
    cv2.imwrite(str(out/'cap-track-clusters.png'), cv2.cvtColor(sheet, cv2.COLOR_RGB2BGR))
    np.savez_compressed(out/'masks.npz', cap_masks=masks, raw_red_masks=np.stack(raw_masks), source_frames=np.array([s['sourceFrame'] for s in samples]))
    write_json(out/'selections.json', selections)
    write_json(out/'cap-tracks.json', tracks)
    report = {'input_sha256': hashes, 'settings': SETTINGS, 'selected_views': len(selected_indices), 'centroid_fit_views': len(good), 'total_views': len(samples),
        'primary_fit': primary_fit, 'all_fit': all_fit, 'approximate_cap_world_width': cap_width_world,
        'primary_vs_all_center_distance_over_cap_width': float(np.linalg.norm(X-Xprimary)/cap_width_world),
        'per_clip': perclip, 'cap_tracks': len(tracks), 'track_clusters': clusters,
        'large_cluster_separation': cluster_separation, 'cluster_dominant_view_centroid_fits': group_fits,
        'cross_cluster_same_view_interior_pairs_within2px': cross_cluster_pixel_pairs,
        'cluster_interpretation_caution': 'Separated cap clusters can be real near/far portions of one horizontal cap. Check SAME-view normalized UV/support and projected interior overlap before interpreting them as duplicate geometry or state changes.',
        'track_clustering_policy': 'DBSCAN-like radius .15*approximatecapwidth, min3; diagnostic arbitrary threshold, NOT asset/state proof',
        'track_distance_over_cap_width': stats([t['distance_to_common_center_over_cap_width'] for t in tracks]),
        'field_fit_anchors_in_cap': sum(r['field_diagnostic']['reliable_fit_anchors_in_cap'] for r in selections if r['selected']),
        'field_fit_anchors_on_raw_red': sum(r['field_diagnostic']['fit_anchors_on_red'] for r in selections if r['selected']),
        'positive_camera_depth_all': all_fit['all_positive_depth'],
        'limitations': 'Diagnostic color heuristic for this known red cap only, not general production segmentation. Silhouette centroids are view dependent and cap surface depth need not equal object centerZ. Raw neural batch depths have different gauges; only scale-calibrated, global-calibrated and field stages share SfM gauge. No geometry editing, surface construction, state assertion or ground-truth claim.',
        'elapsed_seconds': time.monotonic()-started}
    report['inputs_unchanged'] = all(digest(p) == h for p, h in hashes.items())
    report['peak_rss_mib'] = next(int(line.split()[1])/1024 for line in Path('/proc/self/status').read_text().splitlines() if line.startswith('VmHWM:'))
    if report['peak_rss_mib'] >= 1024 or not report['inputs_unchanged']:
        raise RuntimeError('Input hash or memory budget failed')
    write_json(out/'report.json', report)
    print({'output': str(out), 'selected': len(selected_indices), 'centroid_fit_views': len(good), 'center': X.tolist(), 'center_fit': all_fit['all_reprojection_px'],
           'condition': all_fit['ray_condition_number'], 'cap_width_world': cap_width_world, 'tracks': len(tracks),
           'clusters': [(r['label'], r['points']) for r in clusters], 'fit_anchors_in_cap': report['field_fit_anchors_in_cap'],
           'fit_anchors_red': report['field_fit_anchors_on_raw_red'], 'perclip': perclip,
           'seconds': report['elapsed_seconds'], 'memory_mib': report['peak_rss_mib']}, flush=True)


if __name__ == '__main__':
    main()

#!/usr/bin/env python3
"""One conditional navigation-informed initialization on frozen temporal503."""
import argparse
from collections import defaultdict
from contextlib import closing
import json
import math
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys
import time
import uuid

import cv2
import numpy as np
import pycolmap
from scipy.optimize import brentq
from scipy.spatial.transform import Rotation

import world_selected_sfm_corrected as corrected
from world_selected_sfm_temporal import backup_ro, feature_bank
from world_selected_sfm import DATA, GRAPH, PROJECT, SELECTED, finalize
from world_selected_sfm_merge import export_merged
from world_sparse import dump, sha256, stats
from world_selected_safe_bundle import safe_bundle_adjustment

SOURCE = DATA / 'selected-sfm-temporal-f190-20261025T154042Z-0a3670eb'
MAIN_CYCLE = ['006a6200', '1181c800', '00080044', '01094000', '00084242', '000860c0']
PRIOR = ('INITIALIZATION ONLY: a complete engine RIGHT cycle is conditionally one optical winding, '
         'with rotation-dominant native horizontal pan. NOT measured calibration, equal state angles, '
         'zero translation, optical-center equality, a panorama-scrolling claim, or a final BA constraint.')


def wrap(angle):
    return (angle + np.pi) % (2 * np.pi) - np.pi


def yaw_rotation(angle):
    c, s = np.cos(angle), np.sin(angle)
    return np.array([[c, 0., -s], [0., 1., 0.], [s, 0., c]])


def navigation_cycles(graph):
    right = {e['from']: e for e in graph['edges'] if e.get('kind') == 'right' and e.get('videoId') in SELECTED}
    seen, cycles = set(), []
    for start in sorted(right):
        if start in seen:
            continue
        node, edges = start, []
        while node in right and node not in seen:
            seen.add(node)
            edge = right[node]
            edges.append(edge)
            node = edge['to']
        if node != start:
            raise ValueError('Selected RIGHT navigation does not form a complete cycle')
        cycles.append(edges)
    return cycles


def native_intervals(snapshot, names, raw_features, lk):
    ids = {n: i for i, n in names.items()}
    movies = defaultdict(list)
    for row in snapshot['uniqueImages']:
        if row['file'] not in ids:
            continue
        for a in row['aliases']:
            movies[a['videoId']].append((a['frame'], ids[row['file']]))
    lookup = {tuple(r['image_ids']): np.array(r['matches'], int).reshape(-1, 2) for r in lk['pairs']}
    result = {}
    for video, entries in movies.items():
        entries.sort()
        intervals = []
        for (fa, a), (fb, b) in zip(entries, entries[1:]):
            m = lookup.get(tuple(sorted((a, b))), np.empty((0, 2), int))
            if a == b:
                pa = pb = raw_features[a][:, :2].astype(float)
            else:
                pa = raw_features[a][m[:, int(a > b)], :2].astype(float)
                pb = raw_features[b][m[:, int(a < b)], :2].astype(float)
            intervals.append(dict(frames=[fa, fb], image_ids=[a, b], pa=pa, pb=pb))
        result[video] = intervals
    return result, movies


def interval_angle(interval, focal):
    a, b = interval['pa'][:, 0], interval['pb'][:, 0]
    return float(np.median(np.arctan((a - 160.) / focal) - np.arctan((b - 160.) / focal)))


def focal_from_loop(intervals, videos=MAIN_CYCLE):
    rows = [r for v in videos for r in intervals[v]]
    if any(len(r['pa']) < 8 for r in rows):
        raise ValueError('Full six-clip loop has an unsupported native interval')
    if any(np.median(r['pb'][:, 0] - r['pa'][:, 0]) >= 0 for r in rows):
        raise ValueError('Complete RIGHT loop contradicts monotone leftward native pan')
    objective = lambda f: sum(interval_angle(r, f) for r in rows) - 2 * np.pi
    lo, hi = objective(160.), objective(1600.)
    if not np.isfinite([lo, hi]).all() or lo * hi >= 0:
        raise ValueError(f'No conditional full-loop focal root in [160,1600]: {lo}, {hi}')
    focal = brentq(objective, 160., 1600., xtol=1e-9)
    pixels, xerrors, counts = [], [], []
    for r in rows:
        delta = interval_angle(r, focal)
        rays = np.column_stack([(r['pa'] - [160., 120.]) / focal, np.ones(len(r['pa']))])
        q = rays @ yaw_rotation(delta).T
        valid = q[:, 2] > 0
        uv = q[valid, :2] / q[valid, 2, None] * focal + [160., 120.]
        errors = uv - r['pb'][valid]
        pixels.extend(np.linalg.norm(errors, axis=1).tolist())
        xerrors.extend(np.abs(errors[:, 0]).tolist())
        counts.append(len(r['pa']))
    report = dict(prior=PRIOR, videos=videos, interval_count=len(rows), ties_per_interval=counts,
        bracket=[160., 1600.], bracket_objective_rad=[lo, hi], focal_initial_px=focal,
        summed_angle_rad=sum(interval_angle(r, focal) for r in rows),
        rotation_only_native_pixel_error=stats(pixels), horizontal_native_pixel_error=stats(xerrors),
        translations_assumed_zero=False, fit_scope='Diagnostic pure-yaw approximation only; subsequent centers and XYZ entirely free.')
    if not pixels or np.median(pixels) > 3.:
        raise ValueError('Conditional pure-yaw initialization fails median native 3px fit; abort, no solve')
    return focal, report


def monotone_progress(rows, focal, sign):
    rates = []
    for r in rows:
        value = sign * interval_angle(r, focal) if len(r['pa']) >= 8 else np.nan
        if np.isfinite(value) and value > 0:
            rates.append(value / (r['frames'][1] - r['frames'][0]))
    fallback = float(np.median(rates)) if rates else np.nan
    weights, uncertain = [], []
    for r in rows:
        value = sign * interval_angle(r, focal) if len(r['pa']) >= 8 else np.nan
        if not np.isfinite(value) or value < 0:
            uncertain.append(r['frames'])
            value = (fallback if np.isfinite(fallback) else 1.) * (r['frames'][1] - r['frames'][0])
        weights.append(max(0., value))
    total = float(sum(weights))
    if total <= 0:
        weights = [r['frames'][1] - r['frames'][0] for r in rows]
        total = float(sum(weights))
    progress = np.concatenate([[0.], np.cumsum(weights) / total])
    return progress, total, uncertain


def frame_yaw(R):
    return float(np.arctan2(R[2, 0], R[2, 2]))


def old_basis(rec, movies):
    good = [im.cam_from_world().rotation.matrix() for i, im in rec.images.items()
            if i in set(rec.reg_image_ids()) and im.num_points3D >= 8]
    up = -np.median(np.array([R[1] for R in good]), axis=0)
    up /= np.linalg.norm(up)
    anchor = movies[MAIN_CYCLE[0]][0][1]
    z = rec.images[anchor].cam_from_world().rotation.matrix()[2]
    z = z - up * np.dot(up, z)
    z /= np.linalg.norm(z)
    y = -up
    x = np.cross(y, z)
    x /= np.linalg.norm(x)
    return np.column_stack([x, y, z])


def make_seed(graph, intervals, movies, rec, focal):
    cycles = navigation_cycles(graph)
    local, right_deltas, cycle_reports = {}, {}, []
    for cycle in cycles:
        totals, reports = [], []
        for e in cycle:
            p, total, uncertain = monotone_progress(intervals[e['videoId']], focal, 1)
            totals.append(total)
            reports.append(dict(videoId=e['videoId'], raw_integrated_rad=total,
                uncertain_or_missing_intervals=uncertain))
        scale = 2 * np.pi / sum(totals)
        heading = 0.
        for e, total in zip(cycle, totals):
            local[e['from']] = heading
            right_deltas[(e['from'], e['to'])] = total * scale
            heading += total * scale
        cycle_reports.append(dict(nodes=[e['from'] for e in cycle], videos=[e['videoId'] for e in cycle],
            integrated_native_angles=reports, initialization_closure_scale=scale,
            prior='One winding initialization; incomplete cycles use monotone native pan weights with explicit imputation uncertainty, NOT measured state angles.'))
    basis = old_basis(rec, movies)
    aligned = {i: im.cam_from_world().rotation.matrix() @ basis for i, im in rec.images.items()
               if i in set(rec.reg_image_ids())}
    constraints = []
    for e in graph['edges']:
        if e.get('kind') != 'walk' or e.get('videoId') not in movies or e['to'] not in local:
            continue
        a, b = movies[e['videoId']][0][1], movies[e['videoId']][-1][1]
        if a not in aligned or b not in aligned:
            continue
        delta = wrap(frame_yaw(aligned[b]) - frame_yaw(aligned[a]))
        rotation = float(np.degrees(np.arccos(np.clip((np.trace(aligned[b] @ aligned[a].T) - 1) / 2, -1, 1))))
        if rotation > 60:
            continue
        constraints.append(dict(videoId=e['videoId'], a=e['from'].split('-')[0], b=e['to'].split('-')[0],
            offset_delta=wrap(delta + local[e['from']] - local[e['to']]),
            old_relative_yaw_rad=delta, old_relative_rotation_deg=rotation))
    offsets, used = {'s1': 0.}, []
    while len(offsets) < len(cycles):
        choices = [c for c in constraints if (c['a'] in offsets) != (c['b'] in offsets)]
        if not choices:
            raise ValueError('No reasonable native walking orientation links for all scene offsets')
        c = min(choices, key=lambda r: (r['old_relative_rotation_deg'], r['videoId']))
        if c['a'] in offsets:
            offsets[c['b']] = offsets[c['a']] + c['offset_delta']
        else:
            offsets[c['a']] = offsets[c['b']] - c['offset_delta']
        used.append(c['videoId'])
    predictions, movie_reports = defaultdict(list), []
    edges = [e for e in graph['edges'] if e.get('videoId') in movies]
    for e in edges:
        video, kind = e['videoId'], e['kind']
        start = local[e['from']] + offsets[e['from'].split('-')[0]]
        if kind == 'right':
            delta = right_deltas[(e['from'], e['to'])]
        elif kind == 'left':
            delta = -right_deltas[(e['to'], e['from'])]
        elif e['to'] in local:
            delta = wrap(local[e['to']] + offsets[e['to'].split('-')[0]] - start)
        else:
            a, b = movies[video][0][1], movies[video][-1][1]
            delta = wrap(frame_yaw(aligned[b]) - frame_yaw(aligned[a])) if a in aligned and b in aligned else 0.
        progress, raw_total, uncertain = monotone_progress(intervals[video], focal, 1 if delta >= 0 else -1)
        for (frame, iid), p in zip(movies[video], progress):
            predictions[iid].append(start + delta * p)
        movie_reports.append(dict(videoId=video, kind=kind, start_yaw_rad=start, delta_yaw_rad=delta,
            progress=progress.tolist(), frames=[f for f, i in movies[video]], uncertain_intervals=uncertain,
            raw_integrated_magnitude=raw_total))
    seed, frame_reports = {}, []
    for iid, values in predictions.items():
        mean = float(np.angle(np.mean(np.exp(1j * np.array(values)))))
        disagreement = max(abs(wrap(v - mean)) for v in values)
        if disagreement > np.radians(15):
            raise ValueError('Exact RGB image aliases contradict seeded navigation headings')
        tilt, retained = np.eye(3), False
        if iid in aligned:
            candidate = aligned[iid] @ yaw_rotation(frame_yaw(aligned[iid])).T
            angle = float(np.degrees(np.arccos(np.clip((np.trace(candidate) - 1) / 2, -1, 1))))
            if angle <= 20 and rec.images[iid].num_points3D >= 8:
                tilt, retained = candidate, True
        R = tilt @ yaw_rotation(mean)
        seed[iid] = R
        frame_reports.append(dict(image_id=iid, source_yaw_values_rad=values, seed_yaw_rad=mean,
            retained_observed_tilt=retained, exact_rgb_alias_disagreement_deg=float(np.degrees(disagreement)), R=R.tolist()))
    return seed, dict(prior=PRIOR, cycle_initialization=cycle_reports, state_local_yaw_rad=local,
        scene_offsets_rad=offsets, walk_links=constraints, selected_walk_links=used,
        scene_offset_policy='Spanning links with smallest reasonable old walking orientation change; gauge scene1. Unused walk constraints are diagnostics, NOT hard priors.',
        original_world_basis=basis.tolist(), movies=movie_reports, frames=frame_reports)


def certified_seed_equality(seed, groups):
    members, rows = defaultdict(list), []
    for i in seed:
        members[groups[i]].append(i)
    result = dict(seed)
    for group, ids in members.items():
        if len(ids) < 2:
            continue
        rotations = Rotation.from_matrix(np.array([seed[i] for i in ids]))
        mean = rotations.mean().as_matrix()
        max_change = float(np.degrees(max(Rotation.from_matrix(seed[i] @ mean.T).magnitude() for i in ids)))
        if max_change > 30:
            raise ValueError('Native certified capture identity contradicts navigation rotation initialization')
        for i in ids:
            result[i] = mean
        rows.append(dict(capture_group=group, images=ids, maximum_initial_rotation_change_deg=max_change))
    return result, dict(groups=rows, policy='Conditional native-certified capture rotation equality INITIALIZATION ONLY; translations NOT tied and equality NOT constrained in final BA.')


def seed_native_fit(seed, intervals, focal):
    errors, rows = [], []
    for video in MAIN_CYCLE:
        for r in intervals[video]:
            a, b = r['image_ids']
            rays = np.column_stack([(r['pa'] - [160., 120.]) / focal, np.ones(len(r['pa']))])
            q = rays @ (seed[b] @ seed[a].T).T
            valid = q[:, 2] > 0
            uv = q[valid, :2] / q[valid, 2, None] * focal + [160., 120.]
            e = np.linalg.norm(uv - r['pb'][valid], axis=1)
            errors.extend(e.tolist())
            rows.append(dict(videoId=video, frames=r['frames'], native_pixel_errors=stats(e.tolist())))
    return dict(policy='Relative seeded rotations only, including retained observed tilt; translation remains free in solve.',
                native_pixel_errors=stats(errors), intervals=rows)


def winding(rec, movies, cycles):
    registered = set(rec.reg_image_ids())
    motion = {}
    for video, entries in movies.items():
        rows = [(f, frame_yaw(rec.images[i].cam_from_world().rotation.matrix())) for f, i in entries if i in registered]
        angles = np.unwrap([v for f, v in rows])
        motion[video] = dict(frames=[f for f, v in rows], yaw_degrees=np.degrees(angles).tolist(),
            net_yaw_degrees=float(np.degrees(angles[-1] - angles[0])) if len(angles) > 1 else None)
    result = []
    for cycle in cycles:
        values = [motion[e['videoId']]['net_yaw_degrees'] for e in cycle]
        total = sum(values) if all(v is not None for v in values) else None
        result.append(dict(videos=[e['videoId'] for e in cycle], movie_yaw_degrees=values,
            total_yaw_degrees=total, winding=round(total / 360) if total is not None else None))
    return dict(convention='Fixed initialized world-y-down frame; positive means RIGHT. Diagnostic only, not enforced after BA.', cycles=result, movies=motion)


def prepare(out):
    start = time.monotonic()
    out.mkdir(mode=0o700)
    snapshot = json.loads((SOURCE / 'source-snapshot.json').read_text())
    assert snapshot['selectedVideos'] == SELECTED and len(snapshot['uniqueImages']) == 503
    graph = json.loads(GRAPH.read_text())
    hashes = {str(p): sha256(p) for p in SOURCE.rglob('*') if p.is_file() and not p.name.endswith('-shm')}
    hashes.update({str(GRAPH): sha256(GRAPH), str(PROJECT): sha256(PROJECT)})
    for name in ('source-snapshot.json', 'union.json', 'feature-lineage.json', 'capture-groups.json',
                 'trusted-tracks.json', 'track-audit.json', 'temporal-lk.json'):
        shutil.copy2(SOURCE / name, out / name)
    shutil.copytree(SOURCE / 'images', out / 'images')
    backup_ro(SOURCE / 'database.db', out / 'database.db')
    names, raw_kp, _, _ = feature_bank(SOURCE / 'measurement-source/database.db')
    intervals, movies = native_intervals(snapshot, names, raw_kp, json.loads((SOURCE / 'temporal-lk.json').read_text()))
    focal, focal_report = focal_from_loop(intervals)
    dump(out / 'native-loop-focal-prior.json', focal_report)
    old = pycolmap.Reconstruction(SOURCE / 'component-000/model')
    seed, seed_report = make_seed(graph, intervals, movies, old, focal)
    capture_groups = {int(i): g for i, g in json.loads((SOURCE / 'capture-groups.json').read_text())['groups'].items()}
    seed, equality = certified_seed_equality(seed, capture_groups)
    seed_report['certified_capture_seed_equality'] = equality
    for row in seed_report['frames']:
        row['R'] = seed[row['image_id']].tolist()
    seed_report['native_rotation_pixel_fit'] = seed_native_fit(seed, intervals, focal)
    dump(out / 'navigation-rotation-seed.json', seed_report)
    _, kp, _, _ = feature_bank(out / 'database.db')
    xy = {i: points[:, :2].astype(float) for i, points in kp.items()}
    camera = pycolmap.Camera(model='SIMPLE_PINHOLE', width=320, height=240, params=[focal, 160, 120])
    native_graph = json.loads((SOURCE / 'native-feature-graph.json').read_text())
    verified, rejected = [], []
    with pycolmap.Database.open(out / 'database.db') as db:
        db.clear_two_view_geometries()
        for cam in db.read_all_cameras():
            cam.params = np.array([focal, 160., 120.])
            cam.has_prior_focal_length = True
            db.update_camera(cam)
        for edge in native_graph['edges']:
            a, b = edge['image_ids']
            geom = corrected.verify_geometry(camera, xy, a, b, np.array(edge['matches'], np.uint32))
            if geom is None:
                rejected.append([a, b])
            else:
                db.write_two_view_geometry(a, b, geom)
                verified.append(dict(image_ids=[a, b], verified_matches=len(geom.inlier_matches),
                    config=int(geom.config), tri_angle_deg=float(np.degrees(geom.tri_angle)),
                    matches=geom.inlier_matches.tolist()))
    dump(out / 'native-feature-graph.json', dict(images=names, edges=verified, candidate_paths=0,
        closed_feature_cycles=0, cycle_sampling='Existing conflict-free physical tracks unchanged; relative poses reverified at conditional native-loop K.',
        rejected_new_K_pairs=rejected))
    dump(out / 'source-artifact-sha256.json', hashes)
    dump(out / 'report.json', dict(schemaVersion=1, status='prepared-navigation-initialization', output=str(out),
        source=str(SOURCE), selectedVideos=SELECTED, source_observations=len(snapshot['observations']),
        unique_images=len(names), components=[], settings=dict(common_focal_px=focal,
        focal_initial_px=focal, refine_focal=True, camera='one shared SIMPLE_PINHOLE cx160cy120',
        prior=PRIOR, cpu_threads=2, gpu=False, rotation_averaging=False, global_timeout_seconds=240,
        retriangulation=False, heldout_training_used=False, normalized_pixel_gate=3 / focal,
        first_ba_input='all structurally valid positive-depth trusted observations, NOT3pxfiltered',
        translation_constraints='NONE; all centers and XYZ free in native global positioning and BA'),
        preparation_seconds=time.monotonic() - start, codeSHA256=sha256(Path(__file__)),
        helperSHA256=sha256(Path(__file__).with_name('world_selected_safe_bundle.py')),
        measurement_counts=dict(reverified_pairs=len(verified), rejected_new_K_pairs=len(rejected),
                                trusted_tracks=len(json.loads((out / 'trusted-tracks.json').read_text()))),
        limitations=PRIOR))
    print('NAV_PRIOR_PREPARED', out, 'focal', focal, 'native_pixel_fit', focal_report['rotation_only_native_pixel_error'], flush=True)


def position(out):
    seed_report = json.loads((out / 'navigation-rotation-seed.json').read_text())
    seeds = {r['image_id']: np.array(r['R']) for r in seed_report['frames']}
    tracks = json.loads((out / 'trusted-tracks.json').read_text())
    groups = {int(i): g for i, g in json.loads((out / 'capture-groups.json').read_text())['groups'].items()}
    with pycolmap.Database.open(out / 'database.db') as db:
        cache = pycolmap.DatabaseCache.create(db, pycolmap.DatabaseCacheOptions(min_num_matches=15, load_all_images=True))
    rec, pose_graph = pycolmap.Reconstruction(), pycolmap.PoseGraph()
    rec.load(cache)
    pose_graph.load(cache.correspondence_graph)
    active = {i for track in tracks for i, k in track['observations']}
    for iid in sorted(active):
        if iid not in seeds:
            raise ValueError('A trusted physical observation has no native navigation seed')
        frame = rec.frames[rec.images[iid].frame_id]
        frame.rig_from_world = pycolmap.Rigid3d(pycolmap.Rotation3d(seeds[iid]), np.zeros(3))
        rec.register_frame(frame.frame_id)
    for track in tracks:
        obs = track['observations']
        if len({groups[i] for i, k in obs}) < 3 or len({i for i, k in obs}) != len(obs):
            raise ValueError('Existing physical track violates image/capture identity')
        rec.add_point3D(np.zeros(3), pycolmap.Track([pycolmap.TrackElement(i, k) for i, k in obs]))
    snapshot = json.loads((out / 'source-snapshot.json').read_text())
    names = {i: im.name for i, im in rec.images.items()}
    _, movies = native_intervals(snapshot, names, {i: np.empty((0, 2)) for i in names}, {'pairs': []})
    graph = json.loads(GRAPH.read_text())
    dump(out / 'heading-initialization.json', winding(rec, movies, navigation_cycles(graph)))
    options = pycolmap.GlobalPositionerOptions(use_gpu=False, random_seed=42,
        refine_sensor_from_rig=False, min_num_view_per_track=3, use_parameter_block_ordering=False)
    dump(out / 'global-options.json', dict(positioning=str(options), rotation_averaging=False,
        cpu_affinity=sorted(os.sched_getaffinity(0)), navigation_prior_enforced_after_initialization=False,
        camera_centers_and_landmarks='FREE; initial randomization by native positioner, no tripod constraint'))
    if not pycolmap.run_global_positioning(options, pose_graph, rec):
        raise RuntimeError('Navigation initialized free-center native global positioning failed')
    folder = out / 'component-000'
    folder.mkdir()
    raw = folder / 'raw-positioning-model'
    raw.mkdir()
    rec.write(raw)
    dump(out / 'heading-after-positioning.json', winding(rec, movies, navigation_cycles(graph)))
    removed = corrected.filter_trusted(rec, groups, require_positive=True)
    removed['relative_depth_margin'] = corrected.depth_margin_filter(rec)
    rec.normalize()
    pre = folder / 'pre-bundle-model'
    pre.mkdir()
    rec.write(pre)
    dump(folder / 'pre-bundle-filter.json', dict(rejected=removed, remaining_points=len(rec.points3D),
        policy='Structural and positive depth input selection only; NO reprojection cull before native BA. Raw full positioning checkpoint preserved.'))
    print('NAV_FREE_POSITIONING_READY', out, len(rec.points3D), flush=True)


def bundle_export(out):
    start = time.monotonic()
    report = json.loads((out / 'report.json').read_text())
    snapshot = json.loads((out / 'source-snapshot.json').read_text())
    provenance = {r['file']: r for r in snapshot['uniqueImages']}
    groups = {int(i): g for i, g in json.loads((out / 'capture-groups.json').read_text())['groups'].items()}
    rec = pycolmap.Reconstruction(out / 'component-000/pre-bundle-model')
    components = corrected.observation_components(rec)
    if not components:
        raise ValueError('No physically valid native component after initialization')
    reports, images, budget = [], {}, time.monotonic()
    for index, component in enumerate(components):
        current = pycolmap.Reconstruction(rec)
        for pid in list(current.points3D):
            if current.points3D[pid].track.elements[0].image_id not in component:
                current.delete_point3D(pid)
        for iid in list(current.reg_image_ids()):
            if iid not in component:
                current.deregister_frame(current.images[iid].frame_id)
        folder = out / f'component-{index:03d}'
        folder.mkdir(exist_ok=True)
        raw = folder / 'raw-mapper-model'
        raw.mkdir()
        current.write(raw)
        remaining = 58. - (time.monotonic() - budget)
        if remaining <= .5:
            raise ValueError('Independent components exceed the single safe-BA budget; checkpoint retained')
        frame_groups = {current.images[i].frame_id: groups[i] for i in component}
        ba = safe_bundle_adjustment(current, refine_focal=True, capture_groups=frame_groups,
            max_proposals=32, initial_mode='local', proposal_seconds=4., total_seconds=remaining)
        current = ba.reconstruction
        dump(folder / 'safe-bundle-report.json', dict(ba))
        assert ba['final']['valid'] and ba['final']['invalid_observations'] == 0
        assert ba['initial']['observations'] == ba['final']['observations']
        assert ba['final']['cost'] <= ba['initial']['cost']
        assert not corrected.filter_trusted(current, groups, require_positive=True)
        f = float(next(iter(current.cameras.values())).params[0])
        for point in current.points3D.values():
            rgb = []
            for o in point.track.elements:
                image = current.images[o.image_id]
                if image.name not in images:
                    images[image.name] = cv2.imread(str(out / 'images' / image.name))
                x, y = np.rint(image.points2D[o.point2D_idx].xy).astype(int)
                if 0 <= x < 320 and 0 <= y < 240:
                    rgb.append(images[image.name][y, x, ::-1])
            if rgb:
                point.color = np.rint(np.mean(rgb, axis=0)).astype(np.uint8)
        export_merged(current, folder, provenance, f)
        points = json.loads((folder / 'points.json').read_text())
        for p in points:
            for o in p['observations']:
                image = current.find_image_with_name(o['image'])
                o.update(canonical_keypoint=o['keypoint'], capture_group=groups[image.image_id])
        dump(folder / 'points.json', points)
        support = {o['image'] for p in points for o in p['observations']}
        cameras = json.loads((folder / 'cameras.json').read_text())
        omitted = [c['image'] for c in cameras['cameras'] if c['image'] not in support]
        cameras['cameras'] = [c for c in cameras['cameras'] if c['image'] in support]
        dump(folder / 'cameras.json', cameras)
        metrics = json.loads((folder / 'metrics.json').read_text())
        metrics.update(cameras=len(cameras['cameras']),
            videos=sorted({a['videoId'] for c in cameras['cameras'] for a in c['aliases']}),
            normalized_pixel_gate=3 / f, omitted_registered_cameras_without_accepted_support=omitted,
            independent_native_capture_groups=True, unique_native_xy_per_image=True,
            robust_loss='native SOFT_L1 scale1, free R/T/XYZ and ONE shared refinable focal; navigation INITIALIZATION ONLY')
        dump(folder / 'metrics.json', metrics)
        reports.append(dict(id=folder.name, path=folder.name, **metrics))
        if index == 0:
            names = {i: im.name for i, im in current.images.items()}
            _, movies = native_intervals(snapshot, names, {i: np.empty((0, 2)) for i in names}, {'pairs': []})
            dump(out / 'heading-after-bundle.json', winding(current, movies, navigation_cycles(json.loads(GRAPH.read_text()))))
    report['components'] = reports
    report['settings']['common_focal_px'] = reports[0]['common_focal_px']
    report['settings']['normalized_pixel_gate'] = 3 / reports[0]['common_focal_px']
    report['bundle_export_seconds'] = time.monotonic() - start
    report['elapsed_seconds'] = report['preparation_seconds'] + report['bundle_export_seconds']
    finalize(out, snapshot, report)
    print('NAV_CANDIDATE_EXPORTED_NOT_PROMOTED', out, flush=True)


def finalize_existing_exports(out):
    """Metadata recovery only. Never run positioning, bundle, or alter geometry."""
    start = time.monotonic()
    report = json.loads((out / 'report.json').read_text())
    snapshot = json.loads((out / 'source-snapshot.json').read_text())
    components, support = [], set()
    for folder in sorted(out.glob('component-*')):
        if not (folder / 'model/images.bin').exists():
            continue
        metrics = json.loads((folder / 'metrics.json').read_text())
        metrics['robust_loss'] = 'native SOFT_L1 scale1, free R/T/XYZ and ONE shared refinable focal; navigation INITIALIZATION ONLY'
        dump(folder / 'metrics.json', metrics)
        components.append(dict(id=folder.name, path=folder.name, **metrics))
        cameras = json.loads((folder / 'cameras.json').read_text())['cameras']
        support.update(c['image'] for c in cameras)
    if not components:
        raise ValueError('No completed native export to finalize')
    rec = pycolmap.Reconstruction(out / components[0]['path'] / 'model')
    names = {i: im.name for i, im in rec.images.items()}
    _, movies = native_intervals(snapshot, names, {i: np.empty((0, 2)) for i in names}, {'pairs': []})
    dump(out / 'heading-after-bundle.json', winding(rec, movies, navigation_cycles(json.loads(GRAPH.read_text()))))
    report['components'] = components
    f = components[0]['common_focal_px']
    report['settings'].update(common_focal_px=f, normalized_pixel_gate=3 / f,
        two_view_geometry_verification_focal_px=report['settings']['focal_initial_px'], output_database_focal_px=f)
    with pycolmap.Database.open(out / 'database.db') as db:
        for camera in db.read_all_cameras():
            camera.params = np.array([f, 160., 120.])
            db.update_camera(camera)
    report['unsupported_input_images'] = [r['file'] for r in snapshot['uniqueImages'] if r['file'] not in support]
    dump(out / 'image-coverage.json', [dict(image=r['file'], aliases=r['aliases'],
        status='supported_native_geometry' if r['file'] in support else 'unresolved') for r in snapshot['uniqueImages']])
    stages = json.loads((out / 'stage-report.json').read_text())
    stages['finalize'] = dict(status='metadata-only-completed', seconds=time.monotonic() - start,
        recovery_policy='No repeat of native global positioning or safe BA; original failed bookkeeping retained in stage report')
    dump(out / 'stage-report.json', stages)
    report.update(stage_timings=stages, status='completed-conditional-navigation-initialization-NOT-PROMOTED',
        source_artifact_unchanged=all(sha256(Path(p)) == h for p, h in json.loads((out / 'source-artifact-sha256.json').read_text()).items()),
        metadata_completion_codeSHA256=sha256(Path(__file__)))
    assert report['source_artifact_unchanged']
    report['elapsed_seconds'] = report['preparation_seconds'] + sum(r['seconds'] for r in stages.values())
    finalize(out, snapshot, report)
    report = json.loads((out / 'report.json').read_text())
    report['status'] = 'completed-conditional-navigation-initialization-NOT-PROMOTED'
    dump(out / 'report.json', report)
    summary = json.loads((out / 'summary.json').read_text())
    summary.update(warning=PRIOR + ' NOT PROMOTED: independent heldout/MVS/freeviews must pass.', elapsed_seconds=report['elapsed_seconds'])
    dump(out / 'summary.json', summary)
    print('NAV_CONTROL_READY_NOT_PROMOTED_METADATA_ONLY', out, flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--stage', choices=('position', 'bundle', 'finalize'))
    parser.add_argument('--output', type=Path)
    args = parser.parse_args()
    if hasattr(os, 'sched_getaffinity'):
        os.sched_setaffinity(0, sorted(os.sched_getaffinity(0))[:2])
    cv2.setNumThreads(2)
    if args.stage:
        {'position': position, 'bundle': bundle_export, 'finalize': finalize_existing_exports}[args.stage](args.output.resolve())
        return
    out = (args.output or DATA / ('selected-sfm-nav-seed-' + time.strftime('%Y%m%dT%H%M%SZ', time.gmtime()) + '-' + uuid.uuid4().hex[:8])).resolve()
    print('OUTPUT', out, flush=True)
    try:
        prepare(out)
    except ValueError as exc:
        dump(out / 'abort.json', dict(reason=str(exc), globals_run=0, prior=PRIOR))
        print('NAV_PRIOR_ABORTED_NO_SOLVE', exc, flush=True)
        return
    stages = {}
    env = dict(os.environ, OMP_NUM_THREADS='2', OPENBLAS_NUM_THREADS='2', MKL_NUM_THREADS='2')
    for stage, timeout in (('position', 240), ('bundle', 100)):
        start = time.monotonic()
        try:
            subprocess.run([sys.executable, str(Path(__file__).resolve()), '--stage', stage, '--output', str(out)],
                           check=True, timeout=timeout, env=env)
            stages[stage] = dict(status='completed', seconds=time.monotonic() - start)
        except (subprocess.CalledProcessError, subprocess.TimeoutExpired) as exc:
            stages[stage] = dict(status='failed-checkpoint-retained', error=str(exc), seconds=time.monotonic() - start)
            dump(out / 'stage-report.json', stages)
            print('NAV_STAGE_FAILED_NO_RETRY', out, stage, flush=True)
            return
        dump(out / 'stage-report.json', stages)
    finalize_existing_exports(out)


if __name__ == '__main__':
    main()

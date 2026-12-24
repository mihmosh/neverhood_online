#!/usr/bin/env python3
"""Two fixed-K selected34 controls with canonical, conflict-free native tracks."""
import argparse
from collections import Counter, defaultdict
from contextlib import closing
import importlib
import json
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

from world_selected_sfm import DATA, SELECTED, finalize
from world_selected_sfm_merge import export_merged
from world_sparse import checked_points, dump, sha256, stats

SOURCE = DATA / 'selected-sfm-global-20261025T121003Z-a20cf1f9'
CAPTURES = DATA / 'selected-heldout-20261025T121304Z-d329a251/capture-audit.json'
FOCALS = (190.2863914736595, 800.)


def canonical_features(keypoints, descriptors):
    """Exact float32 native XY identity; preserve every original ID in lineage."""
    if len(keypoints) != len(descriptors):
        raise ValueError('Feature and descriptor row counts differ')
    if not np.isfinite(keypoints).all():
        raise ValueError('Nonfinite native features')
    _, representatives, mapping = np.unique(keypoints[:, :2], axis=0,
                                            return_index=True, return_inverse=True)
    return keypoints[representatives].copy(), descriptors[representatives].copy(), mapping, representatives


class ConflictUnion:
    def __init__(self):
        self.parent, self.views = {}, {}
        self.conflicts = []

    def find(self, obs):
        if obs not in self.parent:
            self.parent[obs] = obs
            self.views[obs] = {obs[0]: obs[1]}
        root = obs
        while self.parent[root] != root:
            root = self.parent[root]
        while self.parent[obs] != obs:
            nxt = self.parent[obs]
            self.parent[obs] = root
            obs = nxt
        return root

    def add(self, a, b):
        ra, rb = self.find(a), self.find(b)
        if ra == rb:
            return True
        va, vb = self.views[ra], self.views[rb]
        conflict = next((i for i in va.keys() & vb.keys() if va[i] != vb[i]), None)
        if conflict is not None:
            self.conflicts.append([list(a), list(b), [conflict, va[conflict], vb[conflict]]])
            return False
        if len(va) < len(vb) or (len(va) == len(vb) and ra > rb):
            ra, rb, va, vb = rb, ra, vb, va
        self.parent[rb] = ra
        va.update(vb)
        del self.views[rb]
        return True

    def tracks(self, capture_groups, min_groups=3):
        groups = defaultdict(list)
        for obs in self.parent:
            groups[self.find(obs)].append(obs)
        accepted, rejected = [], Counter()
        for obs in groups.values():
            obs.sort()
            assert len({i for i, k in obs}) == len(obs)
            if len({capture_groups[i] for i, k in obs}) < min_groups:
                rejected['insufficient_distinct_capture_groups'] += 1
            else:
                accepted.append(obs)
        return sorted(accepted), dict(rejected)


def capture_groups(names, audit):
    ids = {name: iid for iid, name in names.items()}
    parent = {i: i for i in names}
    def find(i):
        while parent[i] != i:
            parent[i] = parent[parent[i]]
            i = parent[i]
        return i
    certified = []
    for row in audit['pairs']:
        # Only native image measurements certify identity; old fitted poses do not.
        if not (row['nativeRGBEquality'] >= .9 and row['visibleFraction'] >= .5
                and row['mutualMatches'] >= 16 and row['nativeMedianDisplacement'] <= .5
                and row['nativeBBoxFraction'] >= .4):
            raise ValueError('Capture audit includes uncertified native pair')
        a, b = [ids[n] for n in row['images']]
        ra, rb = find(a), find(b)
        parent[max(ra, rb)] = min(ra, rb)
        certified.append(tuple(sorted((a, b))))
    return {i: find(i) for i in names}, set(certified)


def edge_priority(a, b, count, provenance, ties):
    if tuple(sorted((a, b))) in ties:
        return 0, 0, -count, a, b
    temporal = [abs(x['frame'] - y['frame'])
                for x in provenance[a]['aliases'] for y in provenance[b]['aliases']
                if x['videoId'] == y['videoId']]
    return (1, min(temporal), -count, a, b) if temporal else (2, 0, -count, a, b)


def build_tracks(geometries, provenance, ties, groups):
    union = ConflictUnion()
    ordered = sorted(geometries, key=lambda row: edge_priority(
        row[0], row[1], len(row[2].inlier_matches), provenance, ties))
    for a, b, geom in ordered:
        for ka, kb in sorted(map(tuple, geom.inlier_matches.tolist())):
            union.add((a, int(ka)), (b, int(kb)))
    tracks, rejected = union.tracks(groups)
    lookup = {obs: index for index, track in enumerate(tracks) for obs in track}
    return tracks, lookup, {'conflicting_merges_rejected': len(union.conflicts),
                            'conflict_witnesses': union.conflicts, 'rejected': rejected}


def verify_geometry(camera, xy, a, b, matches):
    opts = pycolmap.TwoViewGeometryOptions(compute_relative_pose=True)
    opts.ransac.random_seed = 42
    opts.ransac.num_threads = 1
    geom = pycolmap.estimate_two_view_geometry(camera, xy[a], camera, xy[b], matches, opts)
    if geom.cam2_from_cam1 is None or len(geom.inlier_matches) < 15:
        return None
    pose = geom.cam2_from_cam1
    if not np.isfinite(pose.matrix()).all():
        return None
    return geom


def prepare(out, focal):
    out.mkdir(mode=0o700)
    start = time.monotonic()
    snapshot = json.loads((SOURCE / 'source-snapshot.json').read_text())
    assert snapshot['selectedVideos'] == SELECTED
    assert len(snapshot['uniqueImages']) == 272
    for p, h in snapshot['inputSHA256'].items():
        assert sha256(Path(p)) == h, p
    source_hashes = {str(p): sha256(p) for p in SOURCE.rglob('*')
                     if p.is_file() and not p.name.endswith('-shm')}
    source_hashes[str(CAPTURES)] = sha256(CAPTURES)
    for name in ('source-snapshot.json', 'union.json'):
        shutil.copy2(SOURCE / name, out / name)
    shutil.copytree(SOURCE / 'images', out / 'images')
    with closing(sqlite3.connect(f'file:{SOURCE}/database.db?mode=ro', uri=True)) as src:
        with closing(sqlite3.connect(out / 'database.db')) as dst:
            src.backup(dst)
    # All mutation is restricted to this new consistent SQLite backup.
    with closing(sqlite3.connect(out / 'database.db')) as db:
        names = dict(db.execute('SELECT image_id,name FROM images'))
        raw = [(pid, np.frombuffer(data, np.uint32).reshape(n, c).copy())
               for pid, n, c, data in db.execute('SELECT pair_id,rows,cols,data FROM matches') if n]
        rows = list(db.execute('SELECT image_id,rows,cols,data FROM keypoints'))
        maps, xy, lineage = {}, {}, {}
        original_count = 0
        for iid, nr, nc, data in rows:
            kp = np.frombuffer(data or b'', np.float32).reshape(nr, nc)
            dr, dc, dd = db.execute('SELECT rows,cols,data FROM descriptors WHERE image_id=?', (iid,)).fetchone()
            desc = np.frombuffer(dd or b'', np.uint8).reshape(dr, dc)
            ck, cd, mapping, reps = canonical_features(kp, desc)
            original_count += len(kp)
            maps[iid], xy[iid] = mapping, ck[:, :2].astype(float)
            lineage[str(iid)] = dict(image=names[iid], original_count=len(kp), canonical_count=len(ck),
                                    original_to_canonical=mapping.tolist(), canonical_to_original_representative=reps.tolist())
            db.execute('UPDATE keypoints SET rows=?,data=? WHERE image_id=?', (len(ck), ck.tobytes(), iid))
            db.execute('UPDATE descriptors SET rows=?,data=? WHERE image_id=?', (len(cd), cd.tobytes(), iid))
        db.execute('DELETE FROM matches')
        db.execute('DELETE FROM two_view_geometries')
        db.commit()
    audit = json.loads(CAPTURES.read_text())
    groups, ties = capture_groups(names, audit)
    provenance_by_name = {r['file']: r for r in snapshot['uniqueImages']}
    provenance = {i: provenance_by_name[n] for i, n in names.items()}
    dump(out / 'feature-lineage.json', dict(schemaVersion=1, identity='exact native float32 XY; compact canonical ID',
        images=lineage, original_features=original_count, canonical_features=sum(map(len, xy.values())),
        descriptor_policy='Representative original descriptor retained; all original aliases preserved in mapping; raw descriptor matches remapped before new geometric verification. Original DB is immutable.'))
    dump(out / 'capture-groups.json', dict(groups={str(i): g for i, g in groups.items()},
        certified_pairs=[list(p) for p in sorted(ties)], source=str(CAPTURES), sourceSHA256=sha256(CAPTURES),
        native_only=True, group_count=len(set(groups.values()))))
    camera = pycolmap.Camera(model='SIMPLE_PINHOLE', width=320, height=240, params=[focal, 160, 120])
    first, canonical_raw = [], []
    for pid, matches in raw:
        a, b = pycolmap.pair_id_to_image_pair(pid)
        canon = np.unique(np.column_stack([maps[a][matches[:, 0]], maps[b][matches[:, 1]]]), axis=0).astype(np.uint32)
        canonical_raw.append((a, b, canon))
        if len(canon) >= 15:
            geom = verify_geometry(camera, xy, a, b, canon)
            if geom is not None:
                first.append((a, b, geom))
    tracks, lookup, initial_audit = build_tracks(first, provenance, ties, groups)
    final = []
    for a, b, geom in first:
        # Refit the relative pose using only conflict-resolved trusted correspondences.
        matches = np.asarray([(ka, kb) for ka, kb in geom.inlier_matches
                              if (a, int(ka)) in lookup and lookup[(a, int(ka))] == lookup.get((b, int(kb)))], dtype=np.uint32).reshape(-1, 2)
        if len(matches) >= 15:
            clean = verify_geometry(camera, xy, a, b, matches)
            if clean is not None:
                final.append((a, b, clean))
    tracks, lookup, final_audit = build_tracks(final, provenance, ties, groups)
    with pycolmap.Database.open(out / 'database.db') as db:
        for cam in db.read_all_cameras():
            cam.params = np.array([focal, 160., 120.])
            cam.has_prior_focal_length = True
            db.update_camera(cam)
        for a, b, matches in canonical_raw:
            db.write_matches(a, b, matches)
        for a, b, geom in final:
            db.write_two_view_geometry(a, b, geom)
    track_rows = [dict(id=j, observations=[list(o) for o in track],
                       distinct_capture_groups=len({groups[i] for i, k in track})) for j, track in enumerate(tracks)]
    dump(out / 'trusted-tracks.json', track_rows)
    dump(out / 'track-audit.json', dict(initial=initial_audit, final=final_audit,
        trusted_tracks=len(tracks), trusted_observations=sum(map(len, tracks)),
        support_policy='>=3distinct certified native capture groups and <=1 canonical physical observation per image BEFORE embedding/global positioning',
        order_policy='certified native capture ties; then within-video shortest temporal span; then cross-video support; deterministic conflict-aware union',
        track_group_support=stats([r['distinct_capture_groups'] for r in track_rows])))
    edges = [dict(image_ids=[a, b], images=[names[a], names[b]], verified_matches=len(g.inlier_matches),
                  config=int(g.config), tri_angle_deg=float(np.degrees(g.tri_angle)),
                  matches=g.inlier_matches.tolist()) for a, b, g in final]
    dump(out / 'native-feature-graph.json', dict(images=names, edges=edges, candidate_paths=0,
        closed_feature_cycles=0, cycle_sampling='not sampled; explicit conflict-free canonical tracks archived'))
    dump(out / 'source-artifact-sha256.json', source_hashes)
    report = dict(schemaVersion=1, status='prepared-corrected-measurements', output=str(out), source=str(SOURCE),
        selectedVideos=SELECTED, source_observations=len(snapshot['observations']), unique_images=len(names), components=[],
        settings=dict(common_focal_px=focal, refine_focal=False, camera='shared fixed SIMPLE_PINHOLE cx160cy120',
                      focal_status='baseline conditional lens' if focal == FOCALS[0] else 'long-lens hypothesis, NOT calibrated truth',
                      cpu_threads=2, gpu=False, global_timeout_seconds=240, normalized_pixel_gate=3 / focal,
                      retriangulation=False, prior_verified_pose_reuse=False, heldout_training_used=False),
        measurement_counts=dict(raw_match_rows=sum(len(m) for pid, m in raw),
            canonical_match_rows=sum(len(m) for a, b, m in canonical_raw), first_verified_pairs=len(first),
            conflict_resolved_reverified_pairs=len(final), trusted_tracks=len(tracks)),
        preparation_seconds=time.monotonic() - start,
        limitations='Two predeclared frozen lens controls, not estimated calibration or ground-truth shape. All272inputs/all34videos retained in provenance and coverage; unsupported views explicitly unresolved. No independent gauges fake-placed.')
    dump(out / 'report.json', report)
    print('MEASUREMENTS_READY', out, json.dumps(report['measurement_counts']), flush=True)


def filter_trusted(rec, groups, require_positive=False):
    rejected = Counter()
    for pid in list(rec.points3D):
        point = rec.points3D[pid]
        obs = list(point.track.elements)
        ids = [o.image_id for o in obs]
        reason = None
        if len(ids) != len(set(ids)):
            reason = 'duplicate_image'
        elif len({groups[i] for i in ids}) < 3:
            reason = 'insufficient_distinct_capture_groups'
        elif require_positive:
            for o in obs:
                q = rec.images[o.image_id].cam_from_world() * point.xyz
                if not np.isfinite(q).all() or q[2] <= 0:
                    reason = 'nonpositive_or_nonfinite_native_projection'
                    break
        if reason:
            rejected[reason] += 1
            rec.delete_point3D(pid)
    return dict(rejected)


def observation_components(rec):
    neighbors = defaultdict(set)
    for point in rec.points3D.values():
        ids = sorted({o.image_id for o in point.track.elements})
        for i in ids:
            neighbors[i].update(ids)
    remaining, result = set(neighbors), []
    while remaining:
        pending, component = [min(remaining)], set()
        while pending:
            i = pending.pop()
            if i not in component:
                component.add(i)
                pending.extend(neighbors[i] - component)
        remaining -= component
        result.append(component)
    return sorted(result, key=lambda c: (-len(c), min(c)))


def depth_margin_filter(rec):
    depths, values = defaultdict(list), {}
    for pid, point in rec.points3D.items():
        values[pid] = []
        for o in point.track.elements:
            z = float((rec.images[o.image_id].cam_from_world() * point.xyz)[2])
            depths[o.image_id].append(z)
            values[pid].append((o.image_id, z))
    margins = {i: 1e-5 * float(np.median(v)) for i, v in depths.items()}
    rejected = [pid for pid, rows in values.items() if any(z <= margins[i] for i, z in rows)]
    for pid in rejected:
        rec.delete_point3D(pid)
    return len(rejected)


def worker(out):
    # Direct positioner bindings do not expose Ceres' thread option. Affinity is
    # an actual two-CPU bound, including any internally spawned solver threads.
    if hasattr(os, 'sched_getaffinity'):
        os.sched_setaffinity(0, sorted(os.sched_getaffinity(0))[:2])
    cv2.setNumThreads(2)
    report = json.loads((out / 'report.json').read_text())
    f = report['settings']['common_focal_px']
    groups = {int(i): g for i, g in json.loads((out / 'capture-groups.json').read_text())['groups'].items()}
    tracks = json.loads((out / 'trusted-tracks.json').read_text())
    with pycolmap.Database.open(out / 'database.db') as db:
        cache = pycolmap.DatabaseCache.create(db, pycolmap.DatabaseCacheOptions(min_num_matches=15, load_all_images=True))
    rec = pycolmap.Reconstruction()
    rec.load(cache)
    graph = pycolmap.PoseGraph()
    graph.load(cache.correspondence_graph)
    rot = pycolmap.RotationEstimatorOptions(random_seed=42, refine_sensor_from_rig=False,
                                           max_rotation_error_deg=5., filter_unregistered=False)
    if not pycolmap.run_rotation_averaging(rot, graph, rec, cache.pose_priors):
        raise RuntimeError('Native rotation averaging failed')
    rot.filter_unregistered = True
    if not pycolmap.run_rotation_averaging(rot, graph, rec, cache.pose_priors):
        raise RuntimeError('Native rotation refinement failed')
    registered = set(rec.reg_image_ids())
    embedded = []
    for row in tracks:
        obs = [(i, k) for i, k in row['observations'] if i in registered]
        if len({groups[i] for i, k in obs}) < 3:
            continue
        track = pycolmap.Track([pycolmap.TrackElement(i, k) for i, k in obs])
        pid = rec.add_point3D(np.zeros(3), track)
        embedded.append(dict(point_id=pid, trusted_track_id=row['id'], observations=obs))
    assert not filter_trusted(rec, groups)
    dump(out / 'embedded-tracks.json', embedded)
    pos = pycolmap.GlobalPositionerOptions(use_gpu=False, random_seed=42, refine_sensor_from_rig=False,
                                         min_num_view_per_track=3, use_parameter_block_ordering=False)
    dump(out / 'global-options.json', dict(rotation=str(rot), positioning=str(pos),
        cpu_affinity=sorted(os.sched_getaffinity(0)), normalized_pixel_gate=3 / f,
        explicit_track_embedding=True, retriangulation=False))
    if not pycolmap.run_global_positioning(pos, graph, rec):
        raise RuntimeError('Native global positioning failed')
    folder = out / 'component-000'
    folder.mkdir()
    raw = folder / 'raw-positioning-model'
    raw.mkdir()
    rec.write(raw)
    rejected = filter_trusted(rec, groups, require_positive=True)
    rejected['relative_depth_margin'] = depth_margin_filter(rec)
    rec.normalize()
    before = folder / 'pre-bundle-model'
    before.mkdir()
    rec.write(before)
    dump(folder / 'pre-bundle-filter.json', dict(rejected=rejected, remaining_points=len(rec.points3D),
        policy='Structural/cheirality input selection BEFORE BA, never counted as optimization improvement. Raw full positioning checkpoint retained.'))
    # The helper owns proposal validation on an unchanged full observation set.
    try:
        helper = importlib.import_module('world_selected_safe_bundle')
    except ImportError:
        dump(out / 'worker-ready.json', dict(status='awaiting-safe-bundle', model=str(before.relative_to(out))))
        print('SAFE_BUNDLE_PENDING', before, flush=True)
        return
    finish(out, rec, groups, helper)


def finish(out, rec, groups, helper):
    start = time.monotonic()
    snapshot = json.loads((out / 'source-snapshot.json').read_text())
    report = json.loads((out / 'report.json').read_text())
    provenance = {r['file']: r for r in snapshot['uniqueImages']}
    focal = report['settings']['common_focal_px']
    components = observation_components(rec)
    reports = []
    images = {}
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
        frame_groups = {current.images[i].frame_id: groups[i] for i in component}
        remaining = max(.1, 58. - (time.monotonic() - start))
        if remaining > 1:
            ba = helper.safe_bundle_adjustment(current, refine_focal=False, capture_groups=frame_groups,
                max_proposals=32 if index == 0 else 8, initial_mode='local', proposal_seconds=min(8., remaining),
                total_seconds=min(remaining, 55. if index == 0 else 10.))
            current = ba.reconstruction
            dump(folder / 'safe-bundle-report.json', dict(ba))
            assert ba['final']['valid'] and ba['final']['invalid_observations'] == 0
            assert ba['final']['cost'] <= ba['initial']['cost']
        else:
            dump(folder / 'safe-bundle-report.json', dict(status='budget_exhausted_no_proposal',
                warning='Native positioning retained without claiming BA improvement'))
        assert not filter_trusted(current, groups, require_positive=True)
        for cam in current.cameras.values():
            assert np.array_equal(cam.params, [focal, 160., 120.])
        # Color uses actual source pixels, not a model or a synthesized surface.
        for point in current.points3D.values():
            rgb = []
            for o in point.track.elements:
                im = current.images[o.image_id]
                if im.name not in images:
                    images[im.name] = cv2.imread(str(out / 'images' / im.name))
                x, y = np.rint(im.points2D[o.point2D_idx].xy).astype(int)
                if 0 <= x < 320 and 0 <= y < 240:
                    rgb.append(images[im.name][y, x, ::-1])
            if rgb:
                point.color = np.rint(np.mean(rgb, axis=0)).astype(np.uint8)
        export_merged(current, folder, provenance, focal)
        points = json.loads((folder / 'points.json').read_text())
        for p in points:
            for o in p['observations']:
                im = current.find_image_with_name(o['image'])
                o['canonical_keypoint'] = o['keypoint']
                o['capture_group'] = groups[im.image_id]
        dump(folder / 'points.json', points)
        # Pose registration alone is not observed geometry support.
        supported = {o['image'] for p in points for o in p['observations']}
        cameras_file = folder / 'cameras.json'
        cameras = json.loads(cameras_file.read_text())
        omitted = [c['image'] for c in cameras['cameras'] if c['image'] not in supported]
        cameras['cameras'] = [c for c in cameras['cameras'] if c['image'] in supported]
        dump(cameras_file, cameras)
        metrics_file = folder / 'metrics.json'
        metrics = json.loads(metrics_file.read_text())
        metrics.update(cameras=len(cameras['cameras']),
            videos=sorted({a['videoId'] for c in cameras['cameras'] for a in c['aliases']}),
            omitted_registered_cameras_without_accepted_support=omitted,
            normalized_pixel_gate=3 / focal, independent_native_capture_groups=True,
            unique_native_xy_per_image=True, source_track_lineage='../../feature-lineage.json')
        dump(metrics_file, metrics)
        reports.append(dict(id=folder.name, path=folder.name, **metrics))
    report['components'] = reports
    report['bundle_and_export_seconds'] = time.monotonic() - start
    report['elapsed_seconds'] = report['preparation_seconds'] + report['bundle_and_export_seconds']
    finalize(out, snapshot, report)
    report = json.loads((out / 'report.json').read_text())
    report['status'] = 'completed-corrected-native-controls' if report['components'] else 'no-supported-corrected-model'
    dump(out / 'report.json', report)
    dump(out / 'worker-ready.json', dict(status=report['status'], components=report['components']))
    print('NATIVE_CORRECTED_EXPORT_READY', out, flush=True)


def refine_checkpoint(source, out, focal):
    """Native trusted input selection, never a new global or lens experiment."""
    source = source.resolve()
    previous = json.loads((source / 'report.json').read_text())
    assert previous['settings']['common_focal_px'] == focal
    out.mkdir(mode=0o700)
    for name in ('source-snapshot.json', 'union.json', 'feature-lineage.json', 'capture-groups.json',
                 'trusted-tracks.json', 'track-audit.json', 'native-feature-graph.json', 'global-options.json'):
        shutil.copy2(source / name, out / name)
    shutil.copytree(source / 'images', out / 'images')
    with closing(sqlite3.connect(f'file:{source}/database.db?mode=ro', uri=True)) as src:
        with closing(sqlite3.connect(out / 'database.db')) as dst:
            src.backup(dst)
    hashes = json.loads((source / 'source-artifact-sha256.json').read_text())
    hashes.update({str(p): sha256(p) for p in source.rglob('*') if p.is_file() and not p.name.endswith('-shm')})
    dump(out / 'source-artifact-sha256.json', hashes)
    report = dict(previous)
    report.update(output=str(out), refinement_source=str(source), components=[], status='native-trusted-input-refinement',
                  global_process_status='reused_archived_positioning_no_new_global_solve',
                  original_global_elapsed_seconds=previous['global_elapsed_seconds'], global_elapsed_seconds=0.,
                  codeSHA256=sha256(Path(__file__)), helperSHA256=sha256(Path(__file__).with_name('world_selected_safe_bundle.py')))
    dump(out / 'report.json', report)
    rec = pycolmap.Reconstruction(source / 'component-000/pre-bundle-model')
    points, selection = checked_points(rec)
    accepted = {p['id'] for p in points}
    input_observations = sum(p.track.length() for p in rec.points3D.values())
    for pid in list(rec.points3D):
        if pid not in accepted:
            rec.delete_point3D(pid)
    groups = {int(i): g for i, g in json.loads((out / 'capture-groups.json').read_text())['groups'].items()}
    assert not filter_trusted(rec, groups, require_positive=True)
    folder = out / 'component-000'
    folder.mkdir()
    pre = folder / 'pre-bundle-model'
    pre.mkdir()
    rec.write(pre)
    dump(folder / 'pre-bundle-filter.json', dict(policy='ONCE before safe BA: native max each error<=3px, max track angle>=1deg, all depths positive, one observation/image, >=3capturegroups. This structural selection is NOT optimization improvement. Full input checkpoint immutable at refinement_source.',
        input_observations=input_observations, selected_observations=sum(len(p['observations']) for p in points),
        selection=selection, accepted_point_ids=sorted(accepted), normalized_pixel_gate=3 / focal))
    finish(out, rec, groups, importlib.import_module('world_selected_safe_bundle'))
    report = json.loads((out / 'report.json').read_text())
    report['source_artifact_unchanged'] = all(sha256(Path(p)) == h for p, h in hashes.items())
    assert report['source_artifact_unchanged']
    dump(out / 'report.json', report)
    print('CHECKPOINT_NATIVE_REFINEMENT_READY', out, flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--focal', type=float, choices=FOCALS, required=True)
    parser.add_argument('--worker', type=Path)
    parser.add_argument('--prepared', type=Path, help='Copy an immutable pre-positioning preparation after a bookkeeping-only failure')
    parser.add_argument('--refine-checkpoint', type=Path, help='Only native BA on a once-selected archived global checkpoint; never another global solve')
    args = parser.parse_args()
    if args.worker:
        worker(args.worker)
        return
    out = DATA / ('selected-sfm-corrected-f' + str(round(args.focal)) + '-' + time.strftime('%Y%m%dT%H%M%SZ', time.gmtime()) + '-' + uuid.uuid4().hex[:8])
    if args.refine_checkpoint:
        refine_checkpoint(args.refine_checkpoint, out, args.focal)
        return
    if args.prepared:
        prior = json.loads((args.prepared / 'report.json').read_text())
        assert prior['settings']['common_focal_px'] == args.focal
        assert not list(args.prepared.glob('component-*')), 'Never repeat a completed positioning solve'
        shutil.copytree(args.prepared, out)
        prior['prepared_from'] = str(args.prepared)
        prior['preparation_failure_history'] = prior.get('global_process_status')
        prior['output'] = str(out)
        prior['status'] = 'prepared-corrected-measurements'
        dump(out / 'report.json', prior)
    else:
        prepare(out, args.focal)
    start = time.monotonic()
    env = dict(os.environ, OMP_NUM_THREADS='2', OPENBLAS_NUM_THREADS='2', MKL_NUM_THREADS='2')
    try:
        subprocess.run([sys.executable, str(Path(__file__).resolve()), '--focal', str(args.focal), '--worker', str(out)],
                       check=True, timeout=240, env=env)
        status = 'worker-completed'
    except subprocess.TimeoutExpired:
        status = 'global-timeout240sec'
    except subprocess.CalledProcessError as exc:
        status = f'worker-failed-exit{exc.returncode}'
    report = json.loads((out / 'report.json').read_text())
    report['global_process_status'] = status
    report['global_elapsed_seconds'] = time.monotonic() - start
    report['source_artifact_unchanged'] = all(sha256(Path(p)) == h for p, h in json.loads((out / 'source-artifact-sha256.json').read_text()).items())
    assert report['source_artifact_unchanged']
    dump(out / 'report.json', report)
    print('CORRECTED_CONTROL_READY', out, status, flush=True)


if __name__ == '__main__':
    main()

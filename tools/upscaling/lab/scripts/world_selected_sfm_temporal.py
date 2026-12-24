#!/usr/bin/env python3
"""One frozen-f190 selected34 temporal-coverage repair, with blind exclusions."""
import argparse
from collections import Counter, defaultdict
from contextlib import closing
import copy
import hashlib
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
from scipy.spatial import cKDTree

import world_selected_sfm_corrected as corrected
from world_selected_sfm import DATA, GRAPH, PROJECT, SELECTED, rgb_digest
from world_sparse import dump, sha256, stats
from world_zone_map_server import Workspace

SOURCE = corrected.SOURCE
FOCAL = corrected.FOCALS[0]
RESERVED = (DATA / 'selected-heldout-20261025T121304Z-d329a251/manifest.json',
            DATA / 'selected-heldout-20261025T143620Z-eb0a529f/manifest.json')


def exclusions(manifests):
    ids, rgb, rows = set(), set(), []
    for path in manifests:
        for row in json.loads(Path(path).read_text())['observations']:
            ids.add((row['videoId'], row['frame']))
            rgb.add(row['rgbSHA256'])
            rows.append(dict(videoId=row['videoId'], frame=row['frame'], rgbSHA256=row['rgbSHA256'],
                             manifest=str(path)))
    return ids, rgb, rows


def midpoint_frames(original, full_index, forbidden_ids, forbidden_rgb, video):
    """Select by metadata only. Never open an excluded native frame."""
    selected, rejected = [], []
    by_frame = {r['frame']: r for r in full_index}
    for a, b in zip(sorted(set(original)), sorted(set(original))[1:]):
        candidates = sorted(range(a + 1, b), key=lambda f: (abs(f - (a + b) / 2), f))
        eligible = [f for f in candidates if (video, f) not in forbidden_ids
                    and by_frame[f]['rgbSHA256'] not in forbidden_rgb]
        if eligible:
            selected.append(dict(frame=eligible[0], gap=[a, b], target=(a + b) / 2))
        else:
            rejected.append(dict(videoId=video, gap=[a, b], reason='no_blind_safe_native_frame_inside_gap'))
    return selected, rejected


def backup_ro(source, destination):
    with closing(sqlite3.connect(f'file:{source}?mode=ro', uri=True)) as src:
        with closing(sqlite3.connect(destination)) as dst:
            src.backup(dst)


def feature_bank(path):
    with closing(sqlite3.connect(f'file:{path}?mode=ro', uri=True)) as db:
        names = dict(db.execute('SELECT image_id,name FROM images'))
        kp, descriptors = {}, {}
        for iid, name in names.items():
            r, c, data = db.execute('SELECT rows,cols,data FROM keypoints WHERE image_id=?', (iid,)).fetchone()
            kp[iid] = np.frombuffer(data or b'', np.float32).reshape(r, c).copy()
            r, c, data = db.execute('SELECT rows,cols,data FROM descriptors WHERE image_id=?', (iid,)).fetchone()
            descriptors[iid] = np.frombuffer(data or b'', np.uint8).reshape(r, c).copy()
        matches = {int(pid): np.frombuffer(data, np.uint32).reshape(r, c).copy()
                   for pid, r, c, data in db.execute('SELECT pair_id,rows,cols,data FROM matches') if r}
    return names, kp, descriptors, matches


def add_native_midpoints(out):
    start = time.monotonic()
    raw_root = out / 'measurement-source'
    raw_root.mkdir()
    images = raw_root / 'images'
    shutil.copytree(SOURCE / 'images', images)
    snapshot = copy.deepcopy(json.loads((SOURCE / 'source-snapshot.json').read_text()))
    assert snapshot['selectedVideos'] == SELECTED and len(snapshot['uniqueImages']) == 272
    project_hash = sha256(PROJECT)
    project = json.loads(PROJECT.read_text())
    assert project['revision'] == 1 and project['anchors'] == [] and project['selectedVideos'] == SELECTED
    forbidden_ids, forbidden_rgb, excluded = exclusions(RESERVED)
    assert all((a['videoId'], a['frame']) not in forbidden_ids and a['rgbSHA256'] not in forbidden_rgb
               for a in snapshot['observations'])
    expected = dict(snapshot['inputSHA256'])
    expected.update({str(p): sha256(p) for p in (*RESERVED, GRAPH, PROJECT)})
    for path, digest in expected.items():
        assert sha256(Path(path)) == digest, path
    source_hashes = {str(p): sha256(p) for p in SOURCE.rglob('*') if p.is_file() and not p.name.endswith('-shm')}
    source_hashes.update({str(p): sha256(p) for p in (*RESERVED, GRAPH, PROJECT, corrected.CAPTURES)})
    # Verify every original image's PNG and decoded native RGB before extension.
    for record in snapshot['uniqueImages']:
        path = SOURCE / 'images' / record['file']
        digest, shape = rgb_digest(path)
        assert digest == record['rgbSHA256'] and shape == record['shape']
        expected[str(path)] = sha256(path)
    workspace = Workspace(GRAPH, output=raw_root / 'source-cache')
    grouped = {(r['rgbSHA256'], tuple(r['shape'])): r for r in snapshot['uniqueImages']}
    new_names, additions, skipped, chosen = [], [], [], []
    originals = defaultdict(list)
    for a in snapshot['observations']:
        originals[a['videoId']].append(a['frame'])
    for video in SELECTED:
        metadata = workspace.video(video)
        smk = workspace.verify_source(metadata)
        expected[str(smk)] = metadata['sourceSHA256']
        frames, missing = midpoint_frames(originals[video], metadata['fullFrameIndex'],
                                          forbidden_ids, forbidden_rgb, video)
        skipped.extend(missing)
        for selection in frames:
            frame = selection['frame']
            assert (video, frame) not in forbidden_ids
            indexed = next(r for r in metadata['fullFrameIndex'] if r['frame'] == frame)
            assert indexed['rgbSHA256'] not in forbidden_rgb
            native = workspace.frame(video, frame)
            assert native['rgbSHA256'] == indexed['rgbSHA256'] and native['rgbSHA256'] not in forbidden_rgb
            path = workspace.local_url(native['imageUrl'])
            assert sha256(path) == native['pngSHA256']
            rgb, shape = rgb_digest(path)
            assert rgb == native['rgbSHA256'] and shape == [240, 320, 3]
            row = dict(videoId=video, clip=video, frame=frame, path=str(path),
                       pngSHA256=native['pngSHA256'], rgbSHA256=rgb, shape=shape,
                       sourceSHA256=native['sourceSHA256'], sourceClipTime=native['sourceClipTime'],
                       selection='one closest eligible native midpoint per ORIGINAL gap', originalGap=selection['gap'])
            key = rgb, tuple(shape)
            if key not in grouped:
                name = f'{video}-{frame:05d}.png'
                shutil.copy2(path, images / name)
                grouped[key] = dict(file=name, rgbSHA256=rgb, shape=shape, aliases=[])
                snapshot['uniqueImages'].append(grouped[key])
                new_names.append(name)
            grouped[key]['aliases'].append(row)
            snapshot['observations'].append(row)
            additions.append(row)
            chosen.append(dict(videoId=video, image=grouped[key]['file'], **selection))
            expected[str(path)] = native['pngSHA256']
    assert len(additions) <= 7 * 34 and len(snapshot['observations']) <= 510
    assert sha256(PROJECT) == project_hash
    snapshot.update(inputSHA256=expected, temporalExtension=dict(original_observations=272,
        added_observations=len(additions), added_unique_images=len(new_names), selections=chosen,
        skipped_gaps=skipped, excluded_observations=excluded,
        blind_policy='Reserved metadata ID/RGB only; reserved PNGs NEVER read. Exact RGB aliases retained.',
        source_manifest_sha256={str(p): sha256(p) for p in RESERVED}))
    dump(raw_root / 'source-snapshot.json', snapshot)
    dump(raw_root / 'union.json', snapshot['uniqueImages'])
    dump(out / 'source-artifact-sha256.json', source_hashes)
    backup_ro(SOURCE / 'database.db', raw_root / 'database.db')
    old_names, old_kp, old_desc, old_matches = feature_bank(raw_root / 'database.db')
    feature = pycolmap.FeatureExtractionOptions(num_threads=2, use_gpu=False)
    feature.sift.max_num_features = 1500
    reader = pycolmap.ImageReaderOptions(camera_model='SIMPLE_PINHOLE', existing_camera_id=1,
                                          camera_params=f'{FOCAL},160,120')
    if new_names:
        pycolmap.extract_features(raw_root / 'database.db', images, sorted(new_names),
            camera_mode=pycolmap.CameraMode.SINGLE, reader_options=reader,
            extraction_options=feature, device=pycolmap.Device.cpu)
    names, kp, desc, matches = feature_bank(raw_root / 'database.db')
    assert all(names[i] == n and np.array_equal(kp[i], old_kp[i]) and np.array_equal(desc[i], old_desc[i])
               for i, n in old_names.items())
    assert all(np.array_equal(matches[pid], m) for pid, m in old_matches.items())
    dump(out / 'temporal-source-audit.json', dict(original_images=len(old_names), original_features_preserved=True,
        old_raw_matches_preserved=True, old_raw_match_rows=sum(map(len, old_matches.values())),
        new_unique_images=len(new_names), added_observations=len(additions), observations=len(snapshot['observations']),
        unique_images=len(names), all_selected_videos=SELECTED, skipped_gaps=skipped,
        old_image_ids={n: i for i, n in old_names.items()}, preparation_seconds=time.monotonic() - start))
    print('NATIVE_TEMPORAL_SOURCE_READY', len(snapshot['observations']), len(names), 'new_unique', len(new_names), flush=True)
    return raw_root, snapshot, names, kp, desc, matches, set(old_names)


def guided_pairs(names, snapshot, old_ids, appearance):
    ids = {name: i for i, name in names.items()}
    temporal = defaultdict(list)
    for row in snapshot['uniqueImages']:
        for a in row['aliases']:
            temporal[a['videoId']].append((a['frame'], ids[row['file']]))
    guided, adjacent = set(), set()
    for entries in temporal.values():
        entries.sort()
        for j, (frame, a) in enumerate(entries):
            for distance in (1, 2):
                if j + distance >= len(entries):
                    continue
                b = entries[j + distance][1]
                if a == b:
                    continue
                pair = tuple(sorted((a, b)))
                if distance == 1:
                    adjacent.add(pair)
                if a not in old_ids or b not in old_ids:
                    guided.add(pair)
    ordered = sorted(names)
    vectors = np.array([appearance[i] for i in ordered])
    for a in ordered:
        if a in old_ids:
            continue
        distances = np.sum((vectors - appearance[a]) ** 2, axis=1)
        nearest = sorted(zip(distances, ordered), key=lambda p: (p[0], p[1]))
        for _, b in [p for p in nearest if p[1] != a][:6]:
            guided.add(tuple(sorted((a, b))))
    return sorted(guided), sorted(adjacent)


def descriptor_pairs(a, b):
    if min(len(a), len(b)) < 2:
        return np.empty((0, 2), np.uint32)
    matcher = cv2.BFMatcher(cv2.NORM_L2)
    a, b = a.astype(np.float32), b.astype(np.float32)
    reverse = {m.queryIdx: m.trainIdx for m, n in matcher.knnMatch(b, a, k=2) if m.distance < .75 * n.distance}
    return np.asarray([(m.queryIdx, m.trainIdx) for m, n in matcher.knnMatch(a, b, k=2)
                       if m.distance < .75 * n.distance and reverse.get(m.trainIdx) == m.queryIdx],
                      np.uint32).reshape(-1, 2)


def lk_pairs(gray_a, gray_b, features_a, features_b):
    """FB<=.5px, then <=1px unique snap to actual unmodified SIFT XY."""
    if not len(features_a) or not len(features_b):
        return np.empty((0, 2), np.uint32), []
    xa, ia = np.unique(features_a[:, :2], axis=0, return_index=True)
    xb, ib = np.unique(features_b[:, :2], axis=0, return_index=True)
    points = xa.astype(np.float32).reshape(-1, 1, 2)
    options = dict(winSize=(21, 21), maxLevel=4,
                   criteria=(cv2.TERM_CRITERIA_EPS | cv2.TERM_CRITERIA_COUNT, 30, .01))
    forward, status_f, _ = cv2.calcOpticalFlowPyrLK(gray_a, gray_b, points, None, **options)
    if forward is None:
        return np.empty((0, 2), np.uint32), []
    backward, status_b, _ = cv2.calcOpticalFlowPyrLK(gray_b, gray_a, forward, None, **options)
    if backward is None:
        return np.empty((0, 2), np.uint32), []
    flowed = forward.reshape(-1, 2)
    fb = np.linalg.norm(backward.reshape(-1, 2) - xa, axis=1)
    finite = np.isfinite(flowed).all(axis=1) & np.isfinite(fb)
    distance, target = cKDTree(xb).query(np.where(finite[:, None], flowed, 0.))
    valid = status_f.ravel().astype(bool) & status_b.ravel().astype(bool) & finite & (fb <= .5) & (distance <= 1.)
    used, result, evidence = set(), [], []
    for j in sorted(np.flatnonzero(valid), key=lambda j: (distance[j], fb[j], int(ia[j]))):
        k = int(ib[target[j]])
        if k in used:
            continue
        used.add(k)
        result.append((int(ia[j]), k))
        evidence.append(dict(source_keypoint=int(ia[j]), target_keypoint=k, fb_px=float(fb[j]),
                             target_sift_snap_px=float(distance[j]), flow_target=flowed[j].tolist()))
    return np.asarray(result, np.uint32).reshape(-1, 2), evidence


def add_guided_matches(out, raw_root, snapshot, names, kp, desc, raw_matches, old_ids):
    gray, appearance = {}, {}
    for i, name in names.items():
        bgr = cv2.imread(str(raw_root / 'images' / name))
        gray[i] = cv2.cvtColor(bgr, cv2.COLOR_BGR2GRAY)
        thumb = cv2.resize(bgr, (16, 12), interpolation=cv2.INTER_AREA).astype(np.float32) / 255
        appearance[i] = thumb.reshape(-1)
    guided, adjacent = guided_pairs(names, snapshot, old_ids, appearance)
    additions, lk_records, pair_reports = {}, [], []
    for a, b in guided:
        m = descriptor_pairs(desc[a], desc[b])
        additions[(a, b)] = m
        pair_reports.append(dict(image_ids=[a, b], descriptor_matches=len(m)))
    for a, b in adjacent:
        matches, evidence = lk_pairs(gray[a], gray[b], kp[a], kp[b])
        lk_records.append(dict(image_ids=[a, b], matches=matches.tolist(), observations=evidence))
        if len(matches):
            additions[(a, b)] = np.unique(np.vstack([additions.get((a, b), np.empty((0, 2), np.uint32)), matches]), axis=0)
    combined = dict(raw_matches)
    with pycolmap.Database.open(raw_root / 'database.db') as db:
        db.clear_two_view_geometries()
        for (a, b), m in additions.items():
            if not len(m):
                continue
            pid = pycolmap.image_pair_to_pair_id(a, b)
            old = combined.get(pid, np.empty((0, 2), np.uint32))
            merged = np.unique(np.vstack([old, m]), axis=0).astype(np.uint32)
            if db.exists_matches(a, b):
                db.delete_matches(a, b)
            db.write_matches(a, b, merged)
            combined[pid] = merged
    for pid, m in raw_matches.items():
        if pid in combined:
            assert set(map(tuple, m)) <= set(map(tuple, combined[pid]))
    dump(out / 'temporal-lk.json', dict(policy='Adjacent native training photos only; FB<=.5px and unique actual-SIFT snap<=1px; trusted only after pair geometric verification',
        pairs=lk_records, candidate_matches=sum(len(r['matches']) for r in lk_records)))
    dump(out / 'guided-pairs.json', dict(policy='New-image temporal adjacency/+/-2 plus six nearest training native16x12appearance photos. No new exhaustive descriptor sweep.',
        descriptor_pairs=pair_reports, adjacent_lk_pairs=[list(p) for p in adjacent],
        guided_pair_count=len(guided), adjacent_pair_count=len(adjacent),
        total_raw_pairs=len(combined), raw_match_rows=sum(map(len, combined.values()))))
    print('GUIDED_TEMPORAL_MATCHES_READY', len(guided), 'LKpairs', len(adjacent), 'LKmatches', sum(len(r['matches']) for r in lk_records), flush=True)
    return combined, lk_records


def prioritized_tracks(geometries, provenance, ties, groups, lk):
    union = corrected.ConflictUnion()
    candidates = []
    lk_verified = 0
    for a, b, geom in geometries:
        ep = corrected.edge_priority(a, b, len(geom.inlier_matches), provenance, ties)
        for ka, kb in geom.inlier_matches:
            ka, kb = int(ka), int(kb)
            is_lk = (ka, kb) in lk.get((a, b), set())
            lk_verified += is_lk
            tier = 0 if ep[0] == 0 else 1 if is_lk else 2 if ep[0] == 1 else 3
            candidates.append(((tier, *ep[1:], ka, kb), (a, ka), (b, kb)))
    for priority, a, b in sorted(candidates):
        union.add(a, b)
    tracks, rejected = union.tracks(groups)
    lookup = {obs: j for j, t in enumerate(tracks) for obs in t}
    return tracks, lookup, dict(conflicting_merges_rejected=len(union.conflicts),
        conflict_witnesses=union.conflicts, rejected=rejected, geometrically_verified_lk_matches=int(lk_verified))


def canonical_graph(out, raw_root, snapshot, names, kp, desc, raw_matches, lk_records):
    backup_ro(raw_root / 'database.db', out / 'database.db')
    shutil.copytree(raw_root / 'images', out / 'images')
    for name in ('source-snapshot.json', 'union.json'):
        shutil.copy2(raw_root / name, out / name)
    maps, xy, lineage = {}, {}, {}
    with closing(sqlite3.connect(out / 'database.db')) as db:
        for i, name in names.items():
            ck, cd, mapping, reps = corrected.canonical_features(kp[i], desc[i])
            maps[i], xy[i] = mapping, ck[:, :2].astype(float)
            lineage[str(i)] = dict(image=name, original_count=len(kp[i]), canonical_count=len(ck),
                original_to_canonical=mapping.tolist(), canonical_to_original_representative=reps.tolist())
            db.execute('UPDATE keypoints SET rows=?,data=? WHERE image_id=?', (len(ck), ck.tobytes(), i))
            db.execute('UPDATE descriptors SET rows=?,data=? WHERE image_id=?', (len(cd), cd.tobytes(), i))
        db.execute('DELETE FROM matches')
        db.execute('DELETE FROM two_view_geometries')
        db.commit()
    dump(out / 'feature-lineage.json', dict(schemaVersion=1, identity='exact native float32 XY; compact canonical ID',
        images=lineage, original_features=sum(map(len, kp.values())), canonical_features=sum(map(len, xy.values())),
        raw_feature_bank=str(raw_root / 'database.db'), old272_original_features_unchanged=True))
    lk = defaultdict(set)
    for r in lk_records:
        a, b = r['image_ids']
        for ka, kb in r['matches']:
            lk[(a, b)].add((int(maps[a][ka]), int(maps[b][kb])))
    audit = json.loads(corrected.CAPTURES.read_text())
    groups, ties = corrected.capture_groups(names, audit)
    dump(out / 'capture-groups.json', dict(groups={str(i): g for i, g in groups.items()},
        certified_pairs=[list(p) for p in sorted(ties)], source=str(corrected.CAPTURES),
        sourceSHA256=sha256(corrected.CAPTURES), native_only=True, group_count=len(set(groups.values()))))
    byname = {r['file']: r for r in snapshot['uniqueImages']}
    provenance = {i: byname[n] for i, n in names.items()}
    camera = pycolmap.Camera(model='SIMPLE_PINHOLE', width=320, height=240, params=[FOCAL, 160, 120])
    # Same F/H verification and actual-K pose decomposition as the corrected control.
    canonical_raw, first = [], []
    for pid, m in sorted(raw_matches.items()):
        a, b = pycolmap.pair_id_to_image_pair(pid)
        matches = np.unique(np.column_stack([maps[a][m[:, 0]], maps[b][m[:, 1]]]), axis=0).astype(np.uint32)
        canonical_raw.append((a, b, matches))
        if len(matches) >= 15:
            geom = corrected.verify_geometry(camera, xy, a, b, matches)
            if geom is not None:
                first.append((a, b, geom))
    tracks, lookup, initial = prioritized_tracks(first, provenance, ties, groups, lk)
    final = []
    for a, b, geom in first:
        matches = np.array([(ka, kb) for ka, kb in geom.inlier_matches
                            if (a, int(ka)) in lookup and lookup[(a, int(ka))] == lookup.get((b, int(kb)))],
                           np.uint32).reshape(-1, 2)
        if len(matches) >= 15:
            verified = corrected.verify_geometry(camera, xy, a, b, matches)
            if verified is not None:
                final.append((a, b, verified))
    tracks, lookup, last = prioritized_tracks(final, provenance, ties, groups, lk)
    with pycolmap.Database.open(out / 'database.db') as db:
        for cam in db.read_all_cameras():
            cam.params = np.array([FOCAL, 160., 120.])
            cam.has_prior_focal_length = True
            db.update_camera(cam)
        for a, b, matches in canonical_raw:
            db.write_matches(a, b, matches)
        for a, b, geom in final:
            db.write_two_view_geometry(a, b, geom)
    dump(out / 'trusted-tracks.json', [dict(id=j, observations=[list(o) for o in t],
        distinct_capture_groups=len({groups[i] for i, k in t})) for j, t in enumerate(tracks)])
    dump(out / 'track-audit.json', dict(initial=initial, final=last, trusted_tracks=len(tracks),
        trusted_observations=sum(map(len, tracks)),
        order_policy='certified capture ties; geometrically verified adjacent FB-LK matches; within-video SIFT; cross-video SIFT',
        support_policy='one physical XY/image and >=3distinct certified capture groups BEFORE positioning'))
    edges = [dict(image_ids=[a, b], images=[names[a], names[b]], verified_matches=len(g.inlier_matches),
        config=int(g.config), tri_angle_deg=float(np.degrees(g.tri_angle)), matches=g.inlier_matches.tolist()) for a, b, g in final]
    dump(out / 'native-feature-graph.json', dict(images=names, edges=edges, candidate_paths=0,
        closed_feature_cycles=0, cycle_sampling='explicit conflict-aware physical tracks, no cycle sampling'))
    print('TEMPORAL_TRUSTED_GRAPH_READY', len(final), 'edges', len(tracks), 'tracks', last['geometrically_verified_lk_matches'], 'verifiedLK', flush=True)
    return dict(raw_match_rows=sum(map(len, raw_matches.values())), canonical_match_rows=sum(len(m) for a, b, m in canonical_raw),
                first_verified_pairs=len(first), conflict_resolved_reverified_pairs=len(final), trusted_tracks=len(tracks))


def prepare_worker(out):
    start = time.monotonic()
    raw_root, snapshot, names, kp, desc, raw, old_ids = add_native_midpoints(out)
    combined, lk = add_guided_matches(out, raw_root, snapshot, names, kp, desc, raw, old_ids)
    counts = canonical_graph(out, raw_root, snapshot, names, kp, desc, combined, lk)
    source_hashes = json.loads((out / 'source-artifact-sha256.json').read_text())
    source_hashes.update(snapshot['inputSHA256'])
    # The extended raw feature/match bank is frozen before the canonical solve.
    source_hashes[str(raw_root / 'database.db')] = sha256(raw_root / 'database.db')
    dump(out / 'source-artifact-sha256.json', source_hashes)
    report = dict(schemaVersion=1, status='prepared-native-temporal-repair', output=str(out), source=str(raw_root),
        original_source=str(SOURCE), selectedVideos=SELECTED, source_observations=len(snapshot['observations']),
        unique_images=len(names), components=[], settings=dict(common_focal_px=FOCAL, refine_focal=False,
        camera='shared fixed SIMPLE_PINHOLE cx160cy120; same conditional f190 lens', cpu_threads=2, gpu=False,
        global_timeout_seconds=360, normalized_pixel_gate=3 / FOCAL, retriangulation=False,
        prior_verified_pose_reuse=False, heldout_training_used=False, first_ba_input='all structural/positive trusted points; NO3px initialization filter'),
        measurement_counts=counts, preparation_seconds=time.monotonic() - start,
        codeSHA256=sha256(Path(__file__)), corrected_backendSHA256=sha256(Path(corrected.__file__)),
        helperSHA256=sha256(Path(__file__).with_name('world_selected_safe_bundle.py')),
        limitations='One temporal coverage/association repair on selected34 only. Frozen conditional lens, not known calibration. No volume/isotropy constraints. All input aliases retained and unsupported views explicitly reported; no fake component placement.')
    dump(out / 'report.json', report)
    assert all(sha256(Path(p)) == h for p, h in source_hashes.items())
    print('TEMPORAL_PREPARATION_COMPLETE', out, report['preparation_seconds'], flush=True)


def completion_audit(out, stage_report):
    """Add accurate timing and explicit unresolved-view metadata, not geometry."""
    report = json.loads((out / 'report.json').read_text())
    snapshot = json.loads((out / 'source-snapshot.json').read_text())
    support = defaultdict(list)
    for component in report['components']:
        for camera in json.loads((out / component['path'] / 'cameras.json').read_text())['cameras']:
            support[camera['image']].append(component['path'])
    coverage = [dict(image=r['file'], aliases=r['aliases'],
        status='supported_native_geometry' if support[r['file']] else 'unresolved_no_exported_native_support',
        components=support[r['file']]) for r in snapshot['uniqueImages']]
    dump(out / 'temporal-image-coverage.json', coverage)
    report['status'] = 'completed-native-temporal-repair'
    report['stage_timings'] = stage_report
    report['elapsed_seconds'] = sum(s['seconds'] for s in stage_report.values())
    report['unsupported_input_images'] = [r['image'] for r in coverage if not r['components']]
    report['completion_audit_codeSHA256'] = sha256(Path(__file__))
    report['source_artifact_unchanged'] = all(sha256(Path(p)) == h for p, h in json.loads((out / 'source-artifact-sha256.json').read_text()).items())
    assert report['source_artifact_unchanged']
    dump(out / 'report.json', report)
    summary = json.loads((out / 'summary.json').read_text())
    summary['elapsed_seconds'] = report['elapsed_seconds']
    summary['warning'] = ('One joint observation-connected component at a frozen conditional lens, NOT proof of correct courtyard shape; '
        'requires independent localization and strict free-view inspection. Unsupported input images explicitly archived. '
        'No independent roots were fake-placed.') if len(report['components']) == 1 else (
        'Multiple disconnected observation components; NOT one joint courtyard. No independent roots were fake-placed.')
    dump(out / 'summary.json', summary)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--stage', choices=('prepare', 'solve'))
    parser.add_argument('--output', type=Path)
    args = parser.parse_args()
    if hasattr(os, 'sched_getaffinity'):
        os.sched_setaffinity(0, sorted(os.sched_getaffinity(0))[:2])
    cv2.setNumThreads(2)
    cv2.setRNGSeed(42)
    if args.stage:
        if args.stage == 'prepare':
            prepare_worker(args.output.resolve())
        else:
            corrected.worker(args.output.resolve())
        return
    out = args.output or DATA / ('selected-sfm-temporal-f190-' + time.strftime('%Y%m%dT%H%M%SZ', time.gmtime()) + '-' + uuid.uuid4().hex[:8])
    out = out.resolve()
    out.mkdir(mode=0o700)
    print('OUTPUT', out, flush=True)
    env = dict(os.environ, OMP_NUM_THREADS='2', OPENBLAS_NUM_THREADS='2', MKL_NUM_THREADS='2')
    stage_report = {}
    for stage in ('prepare', 'solve'):
        start = time.monotonic()
        try:
            subprocess.run([sys.executable, str(Path(__file__).resolve()), '--stage', stage, '--output', str(out)],
                           timeout=360, check=True, env=env)
            stage_report[stage] = dict(status='completed', seconds=time.monotonic() - start)
        except (subprocess.TimeoutExpired, subprocess.CalledProcessError) as exc:
            stage_report[stage] = dict(status='failed', error=str(exc), seconds=time.monotonic() - start)
            dump(out / 'stage-report.json', stage_report)
            print('TEMPORAL_STAGE_FAILED', stage, out, flush=True)
            return
        dump(out / 'stage-report.json', stage_report)
    completion_audit(out, stage_report)
    print('TEMPORAL_MODEL_READY', out, flush=True)


if __name__ == '__main__':
    main()

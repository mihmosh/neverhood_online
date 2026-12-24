#!/usr/bin/env python3
"""Offline rigid-only correction of the existing selected JOINT102 prediction."""
import os

for _name in ('OMP_NUM_THREADS', 'OPENBLAS_NUM_THREADS', 'MKL_NUM_THREADS', 'NUMEXPR_NUM_THREADS'):
    os.environ[_name] = '2'

import argparse
import hashlib
import json
from pathlib import Path
import time
import uuid

import numpy as np
from scipy.optimize import least_squares
from scipy.sparse import lil_matrix
from scipy.spatial.transform import Rotation

from world_selected_auto import bilinear_native, export, save

ROOT = Path(__file__).resolve().parents[1]
SOURCE = ROOT / 'data/world-reconstruction/selected-auto-20261025T080749Z'
LOCAL_FIELDS = ('pts3d_cam', 'ray_directions', 'depth_along_ray', 'depth_z')
MAX_SAMPLE_DEPTH_JUMP = .05


class Union:
    def __init__(self, count):
        self.parent = list(range(count))

    def find(self, i):
        while self.parent[i] != i:
            self.parent[i] = self.parent[self.parent[i]]
            i = self.parent[i]
        return i

    def join(self, i, j):
        a, b = self.find(i), self.find(j)
        self.parent[max(a, b)] = min(a, b)


def digest(array):
    return hashlib.sha256(np.ascontiguousarray(array).tobytes()).hexdigest()


def transform(pose, points):
    return points @ pose[:3, :3].T + pose[:3, 3]


def rigid_fit(source, target):
    """Proper rigid transform only: no scale or reflection."""
    a, b = source.mean(0), target.mean(0)
    u, _, vt = np.linalg.svd((source-a).T @ (target-b))
    rot = vt.T @ np.diag([1., 1., np.linalg.det(vt.T @ u.T)]) @ u.T
    pose = np.eye(4)
    pose[:3, :3], pose[:3, 3] = rot, b-rot @ a
    return pose


def rigid_ransac(a, b, depth, seed=2300):
    """a/b are local coordinates; returns the transform b -> a."""
    if len(a) < 12:
        return None, np.zeros(len(a), bool), None
    rng = np.random.default_rng(seed)
    best = np.zeros(len(a), bool)
    for _ in range(96):
        s = rng.choice(len(a), 3, replace=False)
        if np.linalg.norm(np.cross(b[s[1]]-b[s[0]], b[s[2]]-b[s[0]])) < 1e-7:
            continue
        pose = rigid_fit(b[s], a[s])
        good = np.linalg.norm(transform(pose, b)-a, axis=1)/depth < .035
        if good.sum() > best.sum():
            best = good
    if best.sum() < 12:
        return None, best, None
    pose = rigid_fit(b[best], a[best])
    errors = np.linalg.norm(transform(pose, b)-a, axis=1)/depth
    best = errors < .035
    if best.sum() >= 12:
        pose = rigid_fit(b[best], a[best])
        errors = np.linalg.norm(transform(pose, b)-a, axis=1)/depth
    return pose, best, errors


def native_identity(a, b):
    """Identity evidence is native textured pixel support, never graph node IDs."""
    if a.shape != b.shape:
        return False, {}
    equal = np.all(a == b, axis=-1)
    gray = a.astype(float).mean(-1)
    gy, gx = np.gradient(gray)
    textured = (np.hypot(gx, gy) > 6) & np.any(a != 0, axis=-1)
    cells = []
    for rows in np.array_split(np.arange(a.shape[0]), 4):
        for cols in np.array_split(np.arange(a.shape[1]), 4):
            t = textured[np.ix_(rows, cols)]
            e = equal[np.ix_(rows, cols)]
            cells.append(bool(t.sum() >= 12 and e[t].mean() >= .80))
    evidence = dict(equal_fraction=float(equal.mean()), textured_pixels=int(textured.sum()),
                    textured_equal_fraction=float(equal[textured].mean()) if textured.any() else 0.,
                    supported_cells=int(sum(cells)), total_cells=16)
    verified = (evidence['equal_fraction'] >= .90 and evidence['textured_pixels'] >= 1500
                and evidence['textured_equal_fraction'] >= .88 and sum(cells) >= 12)
    return verified, evidence


def canonical_features(keypoints, descriptors):
    """One descriptor per native XY (1e-4 pixel), stable best-response orientation."""
    representatives = {}
    for i, k in enumerate(keypoints):
        xy = tuple(np.round(k.pt, 4))
        rank = (-k.response, k.size, k.angle, k.octave, i)
        if xy not in representatives or rank < representatives[xy][0]:
            representatives[xy] = (rank, i)
    keep = np.array(sorted(v[1] for v in representatives.values()), dtype=int)
    xy = np.array([keypoints[i].pt for i in keep], float).reshape(-1, 2)
    desc = np.empty((0, 128), np.float32) if descriptors is None else descriptors[keep]
    return xy, desc, keep


def verify_native_matches(xy_a, xy_b, wh_a, wh_b):
    """Predeclared 2D-only conditioning, BEFORE tracks/split and any 3D access."""
    import cv2
    good = np.zeros(len(xy_a), bool)
    if len(xy_a) >= 16:
        fundamental, mask = cv2.findFundamentalMat(xy_a.astype(np.float32), xy_b.astype(np.float32),
                                                  cv2.FM_RANSAC, 1.5, .999, 1000)
        if fundamental is not None and mask is not None:
            good = mask.ravel().astype(bool)
    coverage = [float(np.prod(np.ptp(xy[good], axis=0))/np.prod(wh)) if good.any() else 0.
                for xy, wh in ((xy_a, wh_a), (xy_b, wh_b))]
    accepted = good.sum() >= 16 and good.mean() >= .35 and min(coverage) >= .06
    evidence = dict(inliers=int(good.sum()), inlier_fraction=float(good.mean()) if len(good) else 0.,
                    native_bbox_fraction=coverage, accepted=bool(accepted))
    return good if accepted else np.zeros(len(good), bool), evidence


def sample_local(field, xy, native_wh):
    """Do not interpolate local geometry across a >5% Z jump in its 2x2 footprint."""
    values, valid = bilinear_native(field, xy, native_wh)
    h, w = field.shape[:2]
    uv = (np.asarray(xy)+.5)*([w, h]/np.asarray(native_wh))-.5
    uv = np.clip(uv, [0, 0], [w-1, h-1])
    lo = np.floor(uv).astype(int)
    hi = np.minimum(lo+1, [w-1, h-1])
    z = np.stack([field[lo[:, 1], lo[:, 0], 2], field[lo[:, 1], hi[:, 0], 2],
                  field[hi[:, 1], lo[:, 0], 2], field[hi[:, 1], hi[:, 0], 2]], axis=1)
    minimum, maximum = z.min(1), z.max(1)
    smooth = np.isfinite(z).all(1) & (minimum > 0) & ((maximum-minimum) <= MAX_SAMPLE_DEPTH_JUMP*minimum)
    return values, valid & smooth


def split_tracks(matches, features):
    """Conflict-aware union of 2D-verified links; never poison an existing track."""
    for xy, _ in features:
        if len(np.unique(np.round(xy, 4), axis=0)) != len(xy):
            raise ValueError('Canonical native XY features required before track splitting')
    offsets = np.cumsum([0] + [len(f[0]) for f in features])
    union = Union(int(offsets[-1]))
    views = {int(offsets[i]+k): {i} for i, f in enumerate(features) for k in range(len(f[0]))}
    filtered, rejected = {}, []
    # More supported 2D pairs enter first; ordering has no local-depth/pose input.
    for (i, j), pairs in sorted(matches.items(), key=lambda item: (-len(item[1]), item[0])):
        keep = []
        for a, b in pairs:
            ra, rb = union.find(int(offsets[i]+a)), union.find(int(offsets[j]+b))
            if ra != rb:
                if views[ra] & views[rb]:
                    rejected.append([i, j, int(a), int(b)])
                    continue
                merged = views.pop(ra) | views.pop(rb)
                union.join(ra, rb)
                views[union.find(ra)] = merged
            keep.append([a, b])
        filtered[i, j] = np.asarray(keep, dtype=int).reshape(-1, 2)
    ids = [np.array([union.find(int(offsets[i]+k)) for k in range(len(f[0]))])
           for i, f in enumerate(features)]
    return ids, filtered, rejected


def track_holdout(track):
    return (int(track)*2654435761 % 4294967291) % 5 == 0


def summarize(values):
    values = np.asarray(values)
    return dict(count=int(values.size), median=float(np.median(values)),
                p90=float(np.percentile(values, 90))) if values.size else dict(count=0)


def solve_poses(initial, edges, identity_pairs=(), deadline=None, max_nfev=45):
    """Joint robust common-point residuals, one fixed SE3 gauge per component."""
    n = len(initial)
    identity = Union(n)
    for i, j in identity_pairs:
        identity.join(i, j)
    groups = [identity.find(i) for i in range(n)]
    graph = Union(n)
    for i, j in identity_pairs:
        graph.join(i, j)
    for edge in edges:
        graph.join(edge['i'], edge['j'])
    components = {}
    for i in range(n):
        components.setdefault(graph.find(i), []).append(i)
    anchors = {min(members) for members in components.values()}
    reps = sorted(set(groups))
    poses = {i: initial[i].copy() for i in reps}
    # A minimum-error rigid spanning tree recovers large initial pose mistakes.
    tree = Union(n)
    adjacency = {i: [] for i in reps}
    for edge in sorted(edges, key=lambda e: e['fit_median']):
        i, j = groups[edge['i']], groups[edge['j']]
        if i == j or tree.find(i) == tree.find(j):
            continue
        tree.join(i, j)
        adjacency[i].append((j, edge['relative']))
        adjacency[j].append((i, np.linalg.inv(edge['relative'])))
    visited = set()
    for anchor in sorted(anchors):
        queue = [groups[anchor]]
        visited.add(groups[anchor])
        while queue:
            i = queue.pop()
            for j, relative in adjacency[i]:
                if j not in visited:
                    poses[j] = poses[i] @ relative
                    visited.add(j)
                    queue.append(j)
    variables = [i for i in reps if i not in anchors]
    index = {i: k for k, i in enumerate(variables)}
    active = [e for e in edges if groups[e['i']] != groups[e['j']]]
    offsets = np.cumsum([0] + [len(e['a'])*3 for e in active])
    sparsity = lil_matrix((int(offsets[-1]), len(variables)*6), dtype=int)
    for k, e in enumerate(active):
        for g in (groups[e['i']], groups[e['j']]):
            if g in index:
                sparsity[offsets[k]:offsets[k+1], index[g]*6:(index[g]+1)*6] = 1

    def pack(ps):
        return np.concatenate([np.r_[Rotation.from_matrix(ps[i][:3, :3]).as_rotvec(),
                                      ps[i][:3, 3]] for i in variables]) if variables else np.array([])

    def unpack(x):
        ps = {i: poses[i] for i in anchors}
        for i, k in index.items():
            p = np.eye(4)
            p[:3, :3] = Rotation.from_rotvec(x[k*6:k*6+3]).as_matrix()
            p[:3, 3] = x[k*6+3:k*6+6]
            ps[i] = p
        return ps

    def residual(x):
        ps = unpack(x)
        return np.concatenate([((transform(ps[groups[e['i']]], e['a'])-
                                 transform(ps[groups[e['j']]], e['b'])) /
                                e['depth'][:, None] / np.sqrt(len(e['a']))).ravel()
                               for e in active])

    status = dict(nfev=0, message='Only fixed gauges or identity constraints', success=True)
    if active and variables:
        x = pack(poses)
        original = {i: initial[i] for i in reps}
        x_original = pack(original)
        cost = lambda v: np.sum(np.sqrt(1+(residual(v)/.005)**2)-1)
        if cost(x_original) < cost(x):
            x = x_original

        def callback(_):
            if deadline is not None and time.monotonic() >= deadline:
                raise StopIteration

        result = least_squares(residual, x, jac_sparsity=sparsity.tocsr(),
                               loss='soft_l1', f_scale=.005, x_scale='jac',
                               max_nfev=max_nfev, ftol=1e-5, callback=callback)
        poses = unpack(result.x)
        status = dict(nfev=result.nfev, message=result.message, success=bool(result.success),
                      cost=float(result.cost), optimality=float(result.optimality))
    corrected = np.stack([poses[g] for g in groups])
    for anchor in anchors:
        assert np.array_equal(corrected[anchor], initial[anchor])
    return corrected, list(components.values()), status


def select_pairs(images, manifest):
    import cv2
    small = np.stack([cv2.resize(im, (40, 30), interpolation=cv2.INTER_AREA) for im in images])
    flat = small.reshape(len(images), -1).astype(float)/255
    # JOINT102 is small enough for exhaustive matching, including intra-video links.
    pairs = {(i, j) for i in range(len(images)) for j in range(i+1, len(images))}
    videos = {}
    for i, s in enumerate(manifest['inputs']):
        for alias in s['aliases']:
            videos.setdefault(alias['videoId'], []).append((alias['frame'], i))
    adjacent = set()
    for views in videos.values():
        ordered = sorted(views)
        for (_, i), (_, j) in zip(ordered, ordered[1:]):
            adjacent.add(tuple(sorted((i, j))))
    pairs |= adjacent
    identities = []
    # Native-pixel checks cover ALL pairs, independently of thumbnail retrieval.
    for i in range(len(images)):
        for j in range(i+1, len(images)):
            if np.mean((flat[i]-flat[j])**2) > .003:
                continue
            verified, evidence = native_identity(images[i], images[j])
            if verified:
                identities.append(dict(inputs=[i, j], **evidence))
                pairs.add((i, j))
    return sorted(pairs, key=lambda p: (p not in adjacent, p)), identities, adjacent


def build_edges(images, local, manifest, output, deadline):
    import cv2
    cv2.setNumThreads(2)
    cv2.setRNGSeed(2300)
    sift = cv2.SIFT_create(nfeatures=800)
    features = []
    cache = {}
    for i, im in enumerate(images):
        kp, desc = sift.detectAndCompute(cv2.cvtColor(im, cv2.COLOR_RGB2GRAY), None)
        xy, desc, keep = canonical_features(kp, desc)
        features.append((xy, desc))
        cache[f'xy_{i}'], cache[f'descriptors_{i}'] = xy, desc
        cache[f'raw_representative_{i}'] = keep
    np.savez_compressed(output/'features.npz', **cache)
    candidates, identities, adjacent = select_pairs(images, manifest)
    matcher = cv2.BFMatcher(cv2.NORM_L2)
    matches, native_records = {}, []
    attempted = 0
    for i, j in candidates:
        if time.monotonic() > deadline-65:
            break
        attempted += 1
        da, db = features[i][1], features[j][1]
        if min(len(da), len(db)) < 2:
            continue
        forward = {m.queryIdx: m.trainIdx for m, n in matcher.knnMatch(da, db, k=2)
                   if m.distance < .70*n.distance}
        backward = {m.queryIdx: m.trainIdx for m, n in matcher.knnMatch(db, da, k=2)
                    if m.distance < .70*n.distance}
        pairs = [(a, b) for a, b in forward.items() if backward.get(b) == a]
        if len(pairs) >= 12:
            pairs = np.array(pairs, int)
            mask, evidence = verify_native_matches(features[i][0][pairs[:, 0]], features[j][0][pairs[:, 1]],
                                                     images[i].shape[1::-1], images[j].shape[1::-1])
            native_records.append(dict(inputs=[i, j], mutual_matches=len(pairs), **evidence))
            if evidence['accepted']:
                matches[i, j] = pairs[mask]
    np.savez_compressed(output/'native-matches.npz', **{f'{i:03d}_{j:03d}': p for (i, j), p in matches.items()})
    ids, matches, conflicts = split_tracks(matches, features)
    np.savez_compressed(output/'track-matches.npz', **{f'{i:03d}_{j:03d}': p for (i, j), p in matches.items()})
    split_cache = {f'track_ids_{i}': v for i, v in enumerate(ids)}
    split_cache['rejected_union_links'] = np.array(conflicts, int).reshape(-1, 4)
    np.savez_compressed(output/'feature-tracks.npz', **split_cache)
    edges, records, observations = [], [], {}
    for (i, j), pair in matches.items():
        if len(pair) < 16:
            continue
        track = ids[i][pair[:, 0]]
        assert np.array_equal(track, ids[j][pair[:, 1]])
        heldout = np.array([track_holdout(t) for t in track])
        train = ~heldout
        test = heldout.copy()
        xy_a, xy_b = features[i][0][pair[:, 0]], features[j][0][pair[:, 1]]
        a, va = sample_local(local[i], xy_a, images[i].shape[1::-1])
        b, vb = sample_local(local[j], xy_b, images[j].shape[1::-1])
        depth = (a[:, 2]+b[:, 2])/2
        usable = va & vb & np.isfinite(a).all(1) & np.isfinite(b).all(1) & (depth > 1e-6)
        train &= usable
        test &= usable
        rec = dict(inputs=[i, j], mutual_matches=len(pair), training=int(train.sum()),
                    holdout=int(test.sum()), intra_video_adjacent=(i, j) in adjacent,
                    rejected_local_samples=int((~usable).sum()),
                    accepted=False)
        records.append(rec)
        if train.sum() < 16:
            rec['reason'] = 'insufficient nonconflicting training tracks'
            continue
        # This second verification uses training IDs only. The initial 2D conditioning
        # above used all matches; holdouts are independent of 3D fitting, not of that conditioning.
        _, fmask = cv2.findFundamentalMat(xy_a[train].astype(np.float32), xy_b[train].astype(np.float32),
                                        cv2.FM_RANSAC, 1.5, .999, 1000)
        if fmask is None:
            rec['reason'] = 'native training RANSAC failed'
            continue
        selected = np.flatnonzero(train)[fmask.ravel().astype(bool)]
        if len(selected) < 16:
            rec['reason'] = 'too few native RANSAC inliers'
            continue
        relative, inliers, error = rigid_ransac(a[selected], b[selected], depth[selected], 2300+i*103+j)
        if relative is None:
            rec['reason'] = 'rigid local alignment failed'
            continue
        coverage = [float(np.prod(np.ptp(x[selected][inliers], axis=0))/np.prod(images[k].shape[:2]))
                    if inliers.sum() else 0. for x, k in ((xy_a, i), (xy_b, j))]
        rec.update(local_rigid_training=summarize(error), rigid_inliers=int(inliers.sum()),
                   rigid_inlier_fraction=float(inliers.mean()), native_bbox_fraction=coverage)
        # Shape disagreement is rejected rather than absorbed into scale/depth/ray warps.
        accepted = (inliers.sum() >= 16 and inliers.mean() >= .55 and min(coverage) >= .06
                    and np.median(error) <= .025)
        if not accepted:
            rec['reason'] = 'local shape mismatch or insufficient rigid support/spread'
            continue
        selected = selected[inliers]
        selected = selected[np.linspace(0, len(selected)-1, min(48, len(selected)), dtype=int)]
        fit_median = float(np.median(error[inliers]))
        edges.append(dict(i=i, j=j, a=a[selected], b=b[selected], depth=depth[selected],
                          relative=relative, fit_median=fit_median))
        rec.update(accepted=True, relative_b_to_a=relative.tolist())
        key = f'{i:03d}_{j:03d}'
        observations[key] = dict(i=i, j=j, train_a=a[selected], train_b=b[selected],
                                 train_depth=depth[selected], train_ids=track[selected],
                                 train_xy_a=xy_a[selected], train_xy_b=xy_b[selected],
                                 test_a=a[test], test_b=b[test], test_depth=depth[test],
                                 test_xy_a=xy_a[test], test_xy_b=xy_b[test],
                                 test_ids=track[test])
    arrays = {}
    for key, obs in observations.items():
        for field, value in obs.items():
            arrays[f'{key}__{field}'] = np.asarray(value)
    np.savez_compressed(output/'constraints.npz', **arrays)
    save(output/'pairs.json', dict(candidate_pairs=len(candidates), attempted_pairs=attempted, matched_pairs=len(matches),
                                  candidate_policy='All 5151 JOINT102 pairs, intra-video adjacent pairs first; no thumbnail retrieval restriction',
                                  canonicalization='One best-response representative per native XY rounded to 1e-4 pixel; ties size/angle/octave/raw-index',
                                  rejected_union_links=len(conflicts),
                                  native_2d_verification=native_records,
                                  split='Global canonical feature-track hash: 20% held out AFTER 2D-only RANSAC/spread conditioning, BEFORE every 3D fit',
                                  local_sampling=dict(max_relative_2x2_depth_jump=MAX_SAMPLE_DEPTH_JUMP,
                                                      policy='Reject crossings before 3D training AND test; no interpolated depth across discontinuities'),
                                  records=records, native_identity=identities))
    return edges, identities, observations, records


def evaluate(observations, before, after):
    pairs, pooled = [], {k: [] for k in ('train_before', 'train_after', 'test_before', 'test_after')}
    for obs in observations.values():
        i, j = obs['i'], obs['j']
        row = dict(inputs=[i, j])
        for split in ('train', 'test'):
            for label, poses in (('before', before), ('after', after)):
                errors = np.linalg.norm(transform(poses[i], obs[split+'_a'])-
                                        transform(poses[j], obs[split+'_b']), axis=1)/obs[split+'_depth']
                key = split+'_'+label
                pooled[key].extend(errors.tolist())
                row[key] = summarize(errors)
        pairs.append(row)
    return dict(pooled={k: summarize(v) for k, v in pooled.items()}, pairs=pairs,
                holdout_policy='Conditioned on shared native 2D RANSAC/spread and predeclared local depth-footprint validity; independent of 3D RANSAC/pose fitting. All heldouts on training-accepted edges, no post-fit holdout filtering.')


def export_component(directory, members, manifest, arrays, poses, source):
    directory.mkdir()
    subset = dict(manifest)
    subset['inputs'] = [dict(manifest['inputs'][i], file=str(source/manifest['inputs'][i]['file']),
                             originalInputIndex=i) for i in members]
    videos = {a['videoId'] for s in subset['inputs'] for a in s['aliases']}
    subset['selectedVideos'] = [v for v in manifest['selectedVideos'] if v in videos]
    subset['componentOriginalInputIndices'] = members
    subset['cameraSemantics'] = 'Rigid-only corrected poses; independent component gauge; K is approximate'
    subset['geometryConstruction'] = ('Original JOINT102 pts3d_cam transformed only by corrected rigid SE3 cam2world; '
                                      'original rays/depth/local arrays byte-exact; finite nonblack RGB export; '
                                      'no individual scale, depth/ray warp, fusion, mesh, or arbitrary component merge')
    subset['sourceJointRun'] = str(source)
    subset['observations'] = [dict(o, inputIndex=members.index(o['inputIndex']))
                              for o in manifest['observations'] if o['inputIndex'] in members]
    subset['observationCount'] = len(subset['observations'])
    subset['coverage'] = dict(representedVideos=len(videos), perVideo={
        v: [o['frame'] for o in subset['observations'] if o['videoId'] == v] for v in videos})
    data = {k: value[members] for k, value in arrays.items()}
    data['camera_poses'] = poses[members]
    data['cam_trans'] = poses[members, :3, 3]
    # Vendor quaternion convention is wxyz; SciPy defaults to xyzw.
    data['cam_quats'] = Rotation.from_matrix(poses[members, :3, :3]).as_quat(scalar_first=True)
    data['pts3d'] = np.stack([transform(poses[i], arrays['pts3d_cam'][i]) for i in members]).astype(np.float32)
    invariance = {k: dict(before=digest(arrays[k][members]), after=digest(data[k]),
                           exactly_equal=bool(np.array_equal(arrays[k][members], data[k]))) for k in LOCAL_FIELDS}
    assert all(v['exactly_equal'] for v in invariance.values())
    np.savez_compressed(directory/'predictions.npz', **data)
    save(directory/'manifest.json', subset)
    cloud = export(directory, data, subset)
    (directory/'pointcloud.ply').rename(directory/'cloud.ply')
    cameras = json.loads((directory/'cameras.json').read_text())
    height, width = data['pts3d_cam'].shape[1:3]
    yy, xx = np.mgrid[:height, :width]
    grid = np.stack([xx, yy], axis=-1)
    for local_index, i in enumerate(members):
        projected = data['pts3d_cam'][local_index].astype(float) @ data['intrinsics'][local_index].T
        error = np.linalg.norm(projected[..., :2]/projected[..., 2:]-grid, axis=-1)
        cameras['cameras'][local_index]['nonpinhole_selfprojection_pixels'] = summarize(error.ravel())
    cameras.update(semantics='OpenCV RDF cam2world; SE3 only; K is least-squares fit to nonpinhole rays, NOT an exact source-render camera',
                   gaugeOriginalInput=members[0], sourceJointRun=str(source), localGeometryInvariance=invariance)
    save(directory/'cameras.json', cameras)
    return dict(path=str(directory), originalInputs=members, views=len(members), points=cloud['points'],
                localGeometryInvariance=invariance, gaugeOriginalInput=members[0])


def run(source, output, seconds):
    import cv2
    started = time.monotonic()
    deadline = started+seconds-20
    if source.resolve() != SOURCE.resolve():
        raise ValueError('This correction is restricted to the existing selected JOINT102 run')
    output.mkdir(exist_ok=False)
    with (source/'predictions.npz').open('rb') as stream:
        source_hash = hashlib.file_digest(stream, 'sha256').hexdigest()
    manifest_hash = hashlib.sha256((source/'manifest.json').read_bytes()).hexdigest()
    manifest = json.loads((source/'manifest.json').read_text())
    with np.load(source/'predictions.npz', allow_pickle=False) as archive:
        arrays = {k: archive[k] for k in archive.files if not k.startswith('view_')}
    if len(arrays['pts3d_cam']) != 102:
        raise ValueError('Expected existing JOINT102 arrays')
    before = arrays['camera_poses'].astype(float)
    images = [cv2.cvtColor(cv2.imread(str(source/s['file'])), cv2.COLOR_BGR2RGB)
              for s in manifest['inputs']]
    edges, identity, observations, records = build_edges(images, arrays['pts3d_cam'], manifest,
                                                       output, deadline)
    after, components, solver = solve_poses(before, edges, [x['inputs'] for x in identity], deadline)
    solve_seconds = time.monotonic()-started
    results = evaluate(observations, before, after)
    train_ids = {int(t) for obs in observations.values() for t in obs['train_ids']}
    test_ids = {int(t) for obs in observations.values() for t in obs['test_ids']}
    assert not train_ids & test_ids
    results['featureTrackSplit'] = dict(uniqueTrainingIDs=len(train_ids), uniqueHoldoutIDs=len(test_ids),
                                        overlap=0, trainingIDs=sorted(train_ids), holdoutIDs=sorted(test_ids))
    results['hardestHoldoutPairs'] = sorted(
        [p for p in results['pairs'] if p['test_after']['count'] >= 6],
        key=lambda p: p['test_after']['median'], reverse=True)[:12]
    results['rejectedShapeCases'] = sorted(
        [r for r in records if not r['accepted'] and 'local_rigid_training' in r],
        key=lambda r: r['local_rigid_training'].get('median', 0), reverse=True)[:12]
    examples = []
    for i, j in ((88, 94), (43, 76)):
        mask = np.all(arrays['rgb'][i] == arrays['rgb'][j], axis=-1) & np.any(arrays['rgb'][i] != 0, axis=-1)
        depth = (arrays['depth_z'][i, ..., 0]+arrays['depth_z'][j, ..., 0])/2
        row = dict(inputs=[i, j], nativeIdentityVerified=any(x['inputs'] == [i, j] for x in identity),
                   identicalNonblackProcessedPixels=int(mask.sum()), posesExactlyEqual=bool(np.array_equal(after[i], after[j])))
        for label, poses in (('before', before), ('after', after)):
            error = np.linalg.norm(transform(poses[i], arrays['pts3d_cam'][i])-
                                   transform(poses[j], arrays['pts3d_cam'][j]), axis=-1)/depth
            row[label] = summarize(error[mask])
        examples.append(row)
    pose_changes = [dict(input=i, translation=float(np.linalg.norm(after[i, :3, 3]-before[i, :3, 3])),
                         rotationDegrees=float(np.degrees(Rotation.from_matrix(after[i, :3, :3] @ before[i, :3, :3].T).magnitude())))
                    for i in range(len(before))]
    save(output/'poses.json', dict(before=before.tolist(), after=after.tolist(), changes=pose_changes))
    summaries = []
    for k, members in enumerate(sorted(components, key=lambda c: (-len(c), c))):
        summaries.append(export_component(output/f'component-{k:03d}', members, manifest, arrays, after, source))
    with (source/'predictions.npz').open('rb') as stream:
        final_source_hash = hashlib.file_digest(stream, 'sha256').hexdigest()
    source_unchanged = (source_hash == final_source_hash and manifest_hash ==
                        hashlib.sha256((source/'manifest.json').read_bytes()).hexdigest())
    assert source_unchanged
    report = dict(source=str(source), output=str(output), method='Robust shared-point SE3 solve, hard native-pixel identity groups; no scales or shape changes',
                  scriptSHA256=digest(np.frombuffer(Path(__file__).read_bytes(), dtype=np.uint8)),
                  sourcePredictionsSHA256=source_hash, sourceManifestSHA256=manifest_hash,
                  sourceFilesUnchanged=source_unchanged,
                  componentCount=len(components), componentSizes=[c['views'] for c in summaries], components=summaries,
                  acceptedEdges=len(edges), rejectedEdges=sum(not r['accepted'] for r in records),
                  nativeIdentityGroups=identity, examples=examples, validation=results, solver=solver,
                  solveAndMatchingSeconds=solve_seconds, totalSeconds=time.monotonic()-started,
                  cpuThreads=2, budgetSeconds=seconds, claim='Independent pose-corrected components, NOT a complete map; local shape discrepancies remain')
    save(output/'report.json', report)
    print(json.dumps({k: report[k] for k in ('output', 'componentSizes', 'acceptedEdges', 'rejectedEdges',
                                            'examples', 'solveAndMatchingSeconds', 'totalSeconds')}, indent=2))
    print(json.dumps(results['pooled'], indent=2))
    return report


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--source', type=Path, default=SOURCE)
    parser.add_argument('--output', type=Path)
    parser.add_argument('--seconds', type=float, default=160)
    args = parser.parse_args()
    if not 30 <= args.seconds <= 180:
        parser.error('CPU budget must be between 30 and 180 seconds')
    output = args.output or SOURCE.parent/('selected-pose-refined-'+time.strftime('%Y%m%dT%H%M%SZ', time.gmtime())+'-'+uuid.uuid4().hex[:8])
    run(args.source, output, args.seconds)

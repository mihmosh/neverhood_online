#!/usr/bin/env python3
"""CPU-only native cross-clip overlap evidence, not poses or a 3D world map."""
import os

for _name in ('OPENBLAS_NUM_THREADS', 'OMP_NUM_THREADS', 'MKL_NUM_THREADS',
              'NUMEXPR_NUM_THREADS', 'VECLIB_MAXIMUM_THREADS'):
    os.environ[_name] = '1'

import argparse
from collections import Counter, defaultdict
from functools import lru_cache
import hashlib
from itertools import combinations
import json
from pathlib import Path
import resource
import struct
import time
import uuid

import cv2
import numpy as np

ROOT = Path(__file__).resolve().parents[1]
NAV = {'navigation_motion', 'navigation_hold'}
POLICY = ('Pair-specific 2D shared-scene evidence only. H/F and exact images do not '
          'prove 3D pose, triangulation, static state, or global connectivity. '
          'Engine lists/modules are candidate metadata only; state remains unresolved.')
CONFIG = dict(features=600, ratio=.75, min_inliers=20, min_inlier_ratio=.35,
              min_coverage=.035, min_grid_cells=4, ransac_pixels=2.,
              ransac_iterations=2000, representatives=3, global_neighbors=6,
              max_pairs=15000, cpu_threads=2)


def sha(path):
    h = hashlib.sha256()
    with open(path, 'rb') as f:
        for block in iter(lambda: f.read(1024 * 1024), b''):
            h.update(block)
    return h.hexdigest()


def dump(path, data):
    path.write_text(json.dumps(data, sort_keys=True, indent=2, allow_nan=False)+'\n')


def lines(path):
    return [json.loads(line) for line in path.read_text().splitlines() if line]


def jsonl(path, rows):
    with open(path, 'w') as f:
        for row in rows:
            f.write(json.dumps(row, sort_keys=True, allow_nan=False)+'\n')


def eligible(role):
    return role in NAV


def pixel_key(rgb):
    h, w, _ = rgb.shape
    return hashlib.sha256(b'native-rgb24-v1\0'+struct.pack('>II', w, h)+rgb.tobytes()).hexdigest()


def verified_image(record):
    path = Path(record['path'])
    if sha(path) != record['png_sha256']:
        raise ValueError('PNG hash mismatch: '+str(path))
    image = cv2.imread(str(path), cv2.IMREAD_COLOR)
    if image is None:
        raise ValueError('Unreadable PNG: '+str(path))
    rgb = cv2.cvtColor(image, cv2.COLOR_BGR2RGB)
    if (list(rgb.shape[1::-1]) != record['native_wh'] or
            hashlib.sha256(rgb.tobytes()).hexdigest() != record['rgb_sha256'] or
            pixel_key(rgb) != record['content_key']):
        raise ValueError('Native pixel identity mismatch: '+str(path))
    return image


def appearance(image):
    gray = cv2.cvtColor(image, cv2.COLOR_BGR2GRAY)
    # Global std alone admits uniform-color checker/dither noise. Require a
    # substantial intensity range and non-negligible gradient support as well.
    std = float(gray.std())
    lo, hi = np.percentile(gray, [1, 99])
    gx = cv2.Sobel(gray, cv2.CV_32F, 1, 0)
    gy = cv2.Sobel(gray, cv2.CV_32F, 0, 1)
    edge_fraction = float(np.mean(np.hypot(gx, gy) > 16))
    reason = ('black' if float(gray.max()) < 8 else
              'near_uniform' if std < 4 or hi-lo < 12 or edge_fraction < .005 else None)
    small = cv2.resize(gray, (32, 32), interpolation=cv2.INTER_AREA).astype(np.float32)
    dct = cv2.dct(small)[:8, :8].ravel()[1:]
    dct /= max(float(np.linalg.norm(dct)), 1e-6)
    phash = (dct > np.median(dct)).astype(np.float32)
    hist = np.concatenate([np.histogram(image[:, :, c], bins=16, range=(0, 256))[0]
                           for c in range(3)]).astype(np.float32)
    hist /= max(float(hist.sum()), 1)
    return dict(gray_std=std, percentile_range=float(hi-lo), edge_fraction=edge_fraction,
                rejection=reason), np.concatenate((dct, phash/np.sqrt(63)*.5,
                                                   np.sqrt(hist)*.8)).astype(np.float32)


def representatives(samples):
    ordered = sorted(samples, key=lambda s: (s['frame'], s['content_key']))
    if not ordered:
        return []
    positions = sorted({0, (len(ordered)-1)//2, len(ordered)-1})
    return list(dict.fromkeys(ordered[i]['content_key'] for i in positions))


def crossclip(a, b):
    return any(x != y for x in a for y in b)


def candidates(images, jobs, groups, signatures, config=CONFIG):
    """Deterministic bounded union; record every proposed pair, including cap drops."""
    proposed = defaultdict(set)
    owners = {k: {a['source_id'] for a in r['aliases'] if eligible(a['role'])}
              for k, r in images.items()}
    reps = {j['source_id']: representatives(j['samples']) for j in jobs
            if eligible(j['role'])}
    for list_id, sources in sorted(groups.items()):
        for sa, sb in combinations(sorted(set(sources) & reps.keys()), 2):
            for a in reps[sa]:
                for b in reps[sb]:
                    if a != b:
                        proposed[tuple(sorted((a, b)))].add('engine_list:'+list_id)
    # All cached nav images enter retrieval, not only the three list representatives.
    keys = sorted(k for k in signatures if not images[k]['appearance']['rejection'])
    matrix = np.array([signatures[k] for k in keys], np.float32)
    for i, a in enumerate(keys):
        distances = np.sum((matrix-matrix[i])**2, axis=1)
        count = 0
        for n in np.argsort(distances, kind='stable'):
            b = keys[int(n)]
            if a == b or not crossclip(owners[a], owners[b]):
                continue
            proposed[tuple(sorted((a, b)))].add('global_appearance_nn')
            count += 1
            if count == config['global_neighbors']:
                break
    # Exact aliases are self-image evidence and do not consume arbitrary-image budget.
    exact = [dict(a=k, b=k, reasons=['exact_content_alias'], selected=True)
             for k in sorted(images) if len(owners[k]) > 1]
    # Round-robin list/global quotas prevent a large list from starving retrieval.
    engine = sorted((p for p in proposed if any(r.startswith('engine_list:') for r in proposed[p])),
                    key=lambda p: hashlib.sha256(('|'.join(p)).encode()).hexdigest())
    global_pairs = sorted((p for p in proposed if 'global_appearance_nn' in proposed[p]),
                          key=lambda p: hashlib.sha256(('|'.join(p)).encode()).hexdigest())
    order = list(dict.fromkeys(p for pair in zip(engine, global_pairs) for p in pair))
    seen = set(order)
    order += [p for p in engine+global_pairs if p not in seen]
    selected = set(order[:max(0, config['max_pairs']-len(exact))])
    rows = exact + [dict(a=a, b=b, reasons=sorted(proposed[(a, b)]),
                         selected=(a, b) in selected) for a, b in sorted(proposed)]
    return sorted(rows, key=lambda r: (r['a'], r['b']))


def spread(xy, wh):
    if len(xy) < 3:
        return dict(hull_coverage=0., grid_cells=0)
    w, h = wh
    area = float(cv2.contourArea(cv2.convexHull(np.asarray(xy, np.float32)))) / (w*h)
    cells = np.minimum((xy / np.array([w, h]) * 4).astype(int), 3)
    return dict(hull_coverage=area, grid_cells=len(set(map(tuple, cells.tolist()))))


def verify_pair(a, b, fa, fb, config=CONFIG):
    """Retain all ratio matches, native coordinates, indices, and both fitted models."""
    result = dict(status='rejected', rejection=None, models={}, ratio_matches=0)
    if a['appearance']['rejection'] or b['appearance']['rejection']:
        return dict(result, rejection='uniform_or_black')
    pa, da = fa
    pb, db = fb
    if a['content_key'] == b['content_key']:
        # Identity has no baseline. Even a single unique image can preserve a
        # nonblank alias joint, without pretending that it has been triangulated.
        indices = [[i, i] for i in range(len(pa))]
        return dict(result, status='accepted_exact_alias_2d', rejection=None,
                    ratio_matches=len(pa), matches=indices, xy_a=pa.tolist(), xy_b=pb.tolist(),
                    models={'identity': dict(matrix=np.eye(3).tolist(),
                        inlier_indices=list(range(len(pa))), inliers=len(pa), inlier_ratio=1.,
                        spread_a=spread(pa, a['native_wh']), spread_b=spread(pb, b['native_wh']))},
                    triangulatable=False)
    if len(da) < 2 or len(db) < 2:
        return dict(result, rejection='insufficient_features')
    matcher = cv2.BFMatcher(cv2.NORM_L2)
    reverse = {m.queryIdx: m.trainIdx for m in matcher.match(db, da)}
    matches = []
    for pair in matcher.knnMatch(da, db, k=2):
        if len(pair) != 2:
            continue
        m, n = pair
        if m.distance < config['ratio']*n.distance and reverse.get(m.trainIdx) == m.queryIdx:
            matches.append((m.queryIdx, m.trainIdx))
    result['ratio_matches'] = len(matches)
    result['matches'] = matches
    xa = np.array([pa[i] for i, _ in matches], np.float32).reshape(-1, 2)
    xb = np.array([pb[j] for _, j in matches], np.float32).reshape(-1, 2)
    result.update(xy_a=xa.tolist(), xy_b=xb.tolist())
    if len(matches) < config['min_inliers']:
        return dict(result, rejection='insufficient_ratio_matches')
    seed = int(hashlib.sha256((a['content_key']+b['content_key']).encode()).hexdigest()[:7], 16)
    cv2.setRNGSeed(seed)
    hm, hmask = cv2.findHomography(xa, xb, cv2.RANSAC, config['ransac_pixels'],
                                 maxIters=config['ransac_iterations'], confidence=.995)
    cv2.setRNGSeed(seed)
    fm, fmask = cv2.findFundamentalMat(xa, xb, cv2.FM_RANSAC, config['ransac_pixels'],
                                     .995, config['ransac_iterations'])
    accepted = []
    for name, matrix, mask in [('H', hm, hmask), ('F', fm, fmask)]:
        if matrix is None or mask is None or matrix.shape != (3, 3) or not np.isfinite(matrix).all():
            result['models'][name] = dict(fit_status='failed')
            continue
        ids = np.flatnonzero(mask.ravel()).tolist()
        sa, sb = spread(xa[ids], a['native_wh']), spread(xb[ids], b['native_wh'])
        ratio = len(ids)/len(matches)
        good = (len(ids) >= config['min_inliers'] and ratio >= config['min_inlier_ratio'] and
                min(sa['hull_coverage'], sb['hull_coverage']) >= config['min_coverage'] and
                min(sa['grid_cells'], sb['grid_cells']) >= config['min_grid_cells'])
        result['models'][name] = dict(matrix=matrix.tolist(), inlier_indices=ids,
                inliers=len(ids), inlier_ratio=ratio, spread_a=sa, spread_b=sb,
                fit_status='accepted_2d' if good else 'insufficient_inliers_ratio_or_spread')
        if good:
            accepted.append(name)
    return dict(result, status='accepted_geometric_2d' if accepted else 'rejected',
                rejection=None if accepted else 'geometric_inliers_ratio_or_spread',
                accepted_models=accepted, triangulatable='requires_later_pose_and_baseline_test')


def components(nodes, edges):
    parent = {n: n for n in nodes}

    def root(x):
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    for a, b in edges:
        ra, rb = root(a), root(b)
        parent[max(ra, rb)] = min(ra, rb)
    groups = defaultdict(list)
    for n in sorted(nodes):
        groups[root(n)].append(n)
    return sorted(groups.values(), key=lambda g: (-len(g), g))


def execute(cache, catalog_path, output):
    start = time.monotonic()
    cv2.setNumThreads(2)
    cv2.ocl.setUseOpenCL(False)
    output.mkdir(exist_ok=True)
    if any(output.iterdir()):
        raise ValueError('Output must be new/empty; never overwrite a completed run')
    print('OUTPUT_PATH', output, flush=True)
    features = output/'features'
    features.mkdir()
    (output/'contacts').mkdir()
    input_paths = [cache/n for n in ('ready-queue.jsonl', 'image-cache.jsonl',
                   'navigation-candidate-groups.json', 'input-snapshot.json')] + [catalog_path]
    inputs = {str(p): sha(p) for p in input_paths}
    catalog = json.loads(catalog_path.read_text())
    snapshot = json.loads((cache/'input-snapshot.json').read_text())
    if snapshot['catalog_sha256'] != inputs[str(catalog_path)]:
        raise ValueError('Catalog differs from verified frame extraction snapshot')
    jobs = sorted(lines(cache/'ready-queue.jsonl'), key=lambda j: j['source_id'])
    videos = {v['id']: v for v in catalog['videos']}
    assert len(jobs) == len(videos) == 550
    assert {j['source_id'] for j in jobs} == set(videos)
    groups = json.loads((cache/'navigation-candidate-groups.json').read_text())['groups']
    manifest = dict(policy=POLICY, config=CONFIG, inputs=inputs, script_sha256=sha(__file__),
                    versions=dict(opencv=cv2.__version__, numpy=np.__version__),
                    native_pixel_coordinates=True, source_video_redecode=False,
                    gpu_inference_unchanged=True)
    dump(output/'run.json', manifest)
    images = {}
    for record in lines(cache/'image-cache.jsonl'):
        if any(eligible(a['role']) for a in record['aliases']):
            images[record['content_key']] = record
    signatures = {}
    sift = cv2.SIFT_create(nfeatures=CONFIG['features'], contrastThreshold=.025)
    for i, (key, record) in enumerate(sorted(images.items())):
        im = verified_image(record)
        stats, signature = appearance(im)
        record['appearance'] = stats
        signatures[key] = signature
        if stats['rejection']:
            xy, descriptors = np.empty((0, 2), np.float32), np.empty((0, 128), np.float32)
        else:
            kp, descriptors = sift.detectAndCompute(cv2.cvtColor(im, cv2.COLOR_BGR2GRAY), None)
            # OpenCV may return more than nfeatures at tied response boundaries.
            kp = kp[:CONFIG['features']]
            xy = np.array([k.pt for k in kp], np.float32).reshape(-1, 2)
            descriptors = (descriptors[:len(kp)] if descriptors is not None else
                           np.empty((0, 128), np.float32))
        np.savez_compressed(features/(key+'.npz'), xy=xy, descriptors=descriptors,
                            appearance=signature)
        record['feature_count'] = len(xy)
        record['feature_path'] = str(features/(key+'.npz'))
        record['feature_sha256'] = sha(record['feature_path'])
        if i % 200 == 0:
            print('FEATURES', i+1, '/', len(images), flush=True)
    jsonl(output/'images.jsonl', [images[k] for k in sorted(images)])
    statuses = []
    for job in jobs:
        sid = job['source_id']
        v = videos[sid]
        assert job['role'] == v['role']
        statuses.append(dict(source_id=sid, role=v['role'], source_path=v['sourcePath'],
            source_sha256=v['expectedSHA256'], source_verified_in_catalog=v['sourceVerified'],
            status='included_navigation' if eligible(v['role']) else 'excluded_world_non_navigation',
            reason='navigation_candidate_state_unresolved' if eligible(v['role']) else
                   'non_navigation_role:'+v['role'], gpu_inference_eligibility='unchanged',
            engine_list_ids=job['candidate_engine_list_ids'],
            engine_navigation_calls=v.get('engineNavigationCalls', {}),
            navigation_references=v.get('navigationReferences', []),
            state_policy=v.get('statePolicy'), samples=job['samples'],
            representative_content_keys=representatives(job['samples']) if eligible(v['role']) else []))
    jsonl(output/'jobs.jsonl', statuses)
    pairs = candidates(images, jobs, groups, signatures)
    jsonl(output/'candidate-pairs.jsonl', pairs)
    print('CANDIDATES', len(pairs), 'SELECTED', sum(p['selected'] for p in pairs), flush=True)

    @lru_cache(maxsize=48)
    def load(key):
        with np.load(features/(key+'.npz'), allow_pickle=False) as f:
            return f['xy'], f['descriptors']

    counts = Counter()
    source_edges = defaultdict(list)
    examples = defaultdict(list)
    lists = {s['source_id']: set(s['engine_list_ids']) for s in statuses}
    # Stream results: all candidates retained, with bounded feature working set.
    with open(output/'pair-results.jsonl', 'w') as f:
        for i, pair in enumerate(pairs):
            a, b = pair['a'], pair['b']
            if not pair['selected']:
                result = dict(status='not_evaluated', rejection='deterministic_candidate_cap')
            else:
                result = verify_pair(images[a], images[b], load(a), load(b))
            result.update(pair, evidence_policy=POLICY)
            counts[result['status']+':'+str(result['rejection'])] += 1
            f.write(json.dumps(result, sort_keys=True, allow_nan=False)+'\n')
            if result['status'].startswith('accepted'):
                aa = {x['source_id'] for x in images[a]['aliases'] if eligible(x['role'])}
                bb = {x['source_id'] for x in images[b]['aliases'] if eligible(x['role'])}
                shared = any(lists[sa] & lists[sb] for sa in aa for sb in bb if sa != sb)
                category = ('exact-alias' if a == b else 'same-list' if shared else 'cross-list')
                score = max((m.get('inliers', 0) for m in result['models'].values()), default=0)
                examples[category].append((score, result))
                examples[category].sort(key=lambda v: (-v[0], v[1]['a'], v[1]['b']))
                del examples[category][96:]
                for sa in sorted(aa):
                    for sb in sorted(bb):
                        if sa != sb:
                            edge = tuple(sorted((sa, sb)))
                            evidence = dict(a=a, b=b, status=result['status'],
                                            reasons=pair['reasons'])
                            if evidence not in source_edges[edge]:
                                source_edges[edge].append(evidence)
            if i % 500 == 0:
                print('MATCHED', i+1, '/', len(pairs), dict(counts), flush=True)
    nav_ids = sorted(j['source_id'] for j in jobs if eligible(j['role']))
    edges = [dict(source_a=a, source_b=b, evidence=e, state='unresolved',
                  pose_proven=False) for (a, b), e in sorted(source_edges.items())]
    jsonl(output/'source-edges.jsonl', edges)
    clusters = components(nav_ids, source_edges)
    geometric_edges = [edge for edge, ev in source_edges.items()
                       if any(e['status'] == 'accepted_geometric_2d' for e in ev)]
    per_list = {}
    for lid, ids in sorted(groups.items()):
        ids = sorted(set(ids) & set(nav_ids))
        per_list[lid] = dict(source_ids=ids,
            components=components(ids, [e for e in source_edges if set(e) <= set(ids)]))
    modules = defaultdict(set)
    for sid in nav_ids:
        for calls in videos[sid].get('engineNavigationCalls', {}).values():
            for call in calls:
                modules[Path(call['path']).stem].add(sid)
    per_module = {m: dict(source_ids=sorted(ids), components=components(ids,
                    [e for e in source_edges if set(e) <= ids])) for m, ids in sorted(modules.items())}
    dump(output/'graph.json', dict(policy=POLICY, nodes=nav_ids, edges_path='source-edges.jsonl',
        components=clusters, geometric_only_components=components(nav_ids, geometric_edges),
        per_list=per_list, per_module=per_module, isolated_sources=[c[0] for c in clusters if len(c) == 1]))
    # Diverse contacts: strongest cross-list views, strongest same-list views,
    # and aliases. These are inspection examples, never ground-truth room labels.
    contacts = []
    for category, rows in sorted(examples.items()):
        selected, used = [], set()
        for score, r in sorted(rows, key=lambda v: (-v[0], v[1]['a'], v[1]['b'])):
            if r['a'] in used or r['b'] in used:
                continue
            selected.append((score, r))
            used.update((r['a'], r['b']))
            if len(selected) == 12:
                break
        for n, (score, r) in enumerate(selected):
            a, b = r['a'], r['b']
            ia, ib = cv2.imread(images[a]['path']), cv2.imread(images[b]['path'])
            model = max(r['models'].values(), key=lambda m: m.get('inliers', 0))
            canvas = np.zeros((max(ia.shape[0], ib.shape[0])+44, ia.shape[1]+ib.shape[1], 3), np.uint8)
            canvas[:ia.shape[0], :ia.shape[1]] = ia
            canvas[:ib.shape[0], ia.shape[1]:] = ib
            for idx in model.get('inlier_indices', [])[::max(1, score//45)]:
                xa, xb = r['xy_a'][idx], r['xy_b'][idx]
                p = tuple(np.rint(xa).astype(int))
                q = (int(round(xb[0]))+ia.shape[1], int(round(xb[1])))
                cv2.line(canvas, p, q, (60, 230, 90), 1, cv2.LINE_AA)
            cv2.putText(canvas, f'{category} {score} inliers; 2D ONLY / state unresolved',
                        (4, canvas.shape[0]-26), cv2.FONT_HERSHEY_SIMPLEX, .4, (255, 255, 255), 1)
            cv2.putText(canvas, a[:12]+' / '+b[:12], (4, canvas.shape[0]-8),
                        cv2.FONT_HERSHEY_SIMPLEX, .4, (255, 255, 255), 1)
            name = f'contacts/{category}-{n:02}.jpg'
            assert cv2.imwrite(str(output/name), canvas)
            contacts.append(dict(path=name, a=a, b=b, inliers=score, category=category))
    dump(output/'contacts.json', contacts)
    # Detect mutation of the immutable manifests; hash every artifact for handoff.
    assert inputs == {str(p): sha(p) for p in input_paths}
    summary = dict(status='complete', policy=POLICY, sources=len(jobs), navigation_sources=len(nav_ids),
        excluded_non_navigation=len(jobs)-len(nav_ids), nav_unique_images=len(images),
        rejected_uniform_images=sum(bool(r['appearance']['rejection']) for r in images.values()),
        candidate_pairs=len(pairs), selected_pairs=sum(p['selected'] for p in pairs),
        result_counts=dict(counts), source_edges=len(edges), components=len(clusters),
        component_sizes=[len(c) for c in clusters], geometric_source_edges=len(geometric_edges),
        contacts=len(contacts), elapsed_seconds=time.monotonic()-start,
        peak_rss_mib=resource.getrusage(resource.RUSAGE_SELF).ru_maxrss/1024)
    dump(output/'summary.json', summary)
    dump(output/'artifact-hashes.json', {str(p.relative_to(output)): sha(p)
         for p in sorted(output.rglob('*')) if p.is_file() and p.name != 'artifact-hashes.json'})
    print('COMPLETE', json.dumps(summary, sort_keys=True), flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--cache', type=Path, default=ROOT/'data/world-reconstruction/game-frames-20261024T101550Z-ce37b38c')
    parser.add_argument('--catalog', type=Path, default=ROOT/'data/world-reconstruction/allgame-catalog-20261024T094448Z-51f98630/catalog.json')
    parser.add_argument('--output', type=Path)
    args = parser.parse_args()
    output = args.output or ROOT/'data/world-reconstruction'/('game-overlap-'+
        time.strftime('%Y%m%dT%H%M%SZ', time.gmtime())+'-'+uuid.uuid4().hex[:8])
    execute(args.cache.resolve(), args.catalog.resolve(), output.resolve())


if __name__ == '__main__':
    main()

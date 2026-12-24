#!/usr/bin/env python3
"""CPU, NAVLIST-scoped camera foundations. No neural geometry or global pose grafting.

Public API: build_plan, collect_calibrations, run_job, load_component. Coordinates
are native pixels and independent arbitrary-scale component roots, never metres.
"""
import os
for _name in ('OMP_NUM_THREADS', 'OPENBLAS_NUM_THREADS', 'MKL_NUM_THREADS', 'NUMEXPR_NUM_THREADS'):
    os.environ[_name] = '2'

import argparse
from collections import Counter, defaultdict
import hashlib
import itertools
import json
from pathlib import Path
import resource
import shutil
import time

import numpy as np
from PIL import Image
import pycolmap

ROOT = Path(__file__).resolve().parents[1]
BASE = ROOT/'data/world-reconstruction'
FRAMES = BASE/'game-frames-20261024T101550Z-ce37b38c'
OVERLAP = BASE/'game-overlap-20261024T113000Z-a81d4e62'
GPU = BASE/'allgame-gpu-full-20261024'
CATALOG = BASE/'allgame-catalog-20261024T094448Z-51f98630/catalog.json'
GIB = 1024**3
POLICY = ('NAVLIST snapshot is candidate/state scope, not geometry proof. All poses '
          'require calibrated feature SfM. State labels remain unresolved; static '
          'background tracks may support cameras, not changed-object fusion. Each '
          'component has its own arbitrary units and unknown relation to other roots.')


def sha(path):
    h = hashlib.sha256()
    with open(path, 'rb') as f:
        for block in iter(lambda: f.read(1024*1024), b''):
            h.update(block)
    return h.hexdigest()


def fingerprint(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(',', ':')).encode()).hexdigest()


def read(path):
    return json.loads(Path(path).read_text())


def rows(path):
    with open(path) as f:
        for line in f:
            if line.strip():
                yield json.loads(line)


def dump(path, value):
    path = Path(path)
    temporary = path.with_suffix(path.suffix+'.tmp')
    temporary.write_text(json.dumps(value, sort_keys=True, indent=2, allow_nan=False)+'\n')
    temporary.replace(path)


def check_hashes(expected):
    for p, h in expected.items():
        if not Path(p).is_file() or sha(p) != h:
            raise ValueError('Input/artifact hash drift: '+p)


def guard(output):
    if shutil.disk_usage(output).free < 12*GIB:
        raise RuntimeError('Disk reserve below 12 GiB')
    size = sum(p.stat().st_size for p in Path(output).rglob('*') if p.is_file())
    if size > GIB-32*1024**2:
        raise RuntimeError('Camera output/cache budget approaching 1 GiB')
    if resource.getrusage(resource.RUSAGE_SELF).ru_maxrss*1024 > 1.5*GIB:
        raise RuntimeError('Memory budget exceeded')


def verify_image(row):
    if sha(row['path']) != row['png_sha256']:
        raise ValueError('Source PNG hash mismatch')
    with Image.open(row['path']) as im:
        rgb = np.asarray(im.convert('RGB'))
    if list(rgb.shape[1::-1]) != row['native_wh'] or hashlib.sha256(rgb.tobytes()).hexdigest() != row['rgb_sha256']:
        raise ValueError('Source pixels mismatch')
    # The source cache content ID includes dimensions, independently of PNG encoding.
    return rgb


def build_plan(frames=FRAMES, overlap=OVERLAP, catalog=CATALOG, cap=150):
    """Retain every list membership and alias; never union lists by source identity."""
    if not 2 <= cap <= 150:
        raise ValueError('Image cap must be between 2 and 150')
    frames, overlap, catalog = Path(frames), Path(overlap), Path(catalog)
    inputs = [frames/'image-cache.jsonl', frames/'input-snapshot.json',
              frames/'navigation-candidate-groups.json', overlap/'images.jsonl',
              overlap/'pair-results.jsonl', catalog]
    videos = {v['id']: v for v in read(catalog)['videos']}
    groups = read(frames/'navigation-candidate-groups.json')['groups']
    membership = defaultdict(list)
    for lid, sources in groups.items():
        for sid in sources:
            membership[sid].append(lid)
    features = {r['content_key']: r for r in rows(overlap/'images.jsonl')}
    images = list(rows(frames/'image-cache.jsonl'))
    aliases = {}
    for r in images:
        aliases[r['content_key']] = [dict(a, list_memberships=sorted(membership.get(a['source_id'], [])),
            navigationReferences=videos[a['source_id']].get('navigationReferences', []),
            statePolicy=videos[a['source_id']].get('statePolicy'),
            geometryPolicy=videos[a['source_id']].get('geometryPolicy')) for a in r['aliases']]
    # Cached H/F only selects bounded candidate pairs; raw ratio matches are reverified.
    edges = [dict(a=r['a'], b=r['b'], matches=r['matches'])
             for r in rows(overlap/'pair-results.jsonl')
             if r.get('status') == 'accepted_geometric_2d' and r.get('matches')]
    jobs = []
    snapshot = sha(frames/'input-snapshot.json')
    for lid, sources in sorted(groups.items()):
        source_set = set(sources)
        candidates = [r for r in images if any(a['source_id'] in source_set for a in r['aliases'])]
        available = {r['content_key'] for r in candidates if r['content_key'] in features}
        degree = Counter(x for e in edges if e['a'] in available and e['b'] in available for x in (e['a'], e['b']))
        # Round-robin across clips before filling by measured visual degree.
        byclip = defaultdict(list)
        for r in candidates:
            if r['content_key'] in available:
                for a in r['aliases']:
                    if a['source_id'] in source_set:
                        byclip[a['source_id']].append(r['content_key'])
        ordered = []
        for sid in sorted(byclip):
            byclip[sid] = sorted(set(byclip[sid]), key=lambda k: (-degree[k], k))
        for index in range(max(map(len, byclip.values()), default=0)):
            for sid in sorted(byclip):
                if index < len(byclip[sid]) and byclip[sid][index] not in ordered:
                    ordered.append(byclip[sid][index])
        selected = ordered[:cap]
        selected_set = set(selected)
        records = []
        for key in selected:
            r = dict(features[key])
            r['aliases'] = aliases[key]
            r['scope_aliases'] = [a for a in aliases[key] if a['source_id'] in source_set]
            records.append(r)
        calls = {sid: videos[sid].get('engineNavigationCalls', {}).get(lid, []) for sid in sources}
        modules = sorted({Path(c['path']).stem for cs in calls.values() for c in cs})
        jobs.append(dict(id=lid, list_id=lid, snapshot_sha256=snapshot,
            version_label='NAVLIST:'+lid+'@'+snapshot[:12], state='snapshot_scoped_state_unresolved',
            modules=modules, engine_calls=calls, source_ids=sources, images=records,
            candidate_image_count=len(candidates), feature_missing=sorted({r['content_key'] for r in candidates}-available),
            cap=cap, cap_deferred=ordered[cap:],
            edges=[e for e in edges if e['a'] in selected_set and e['b'] in selected_set],
            policy=POLICY))
    navigation = set(membership)
    return dict(schema=1, policy=POLICY, jobs=jobs, image_cap=cap,
        inputs={str(p.resolve()): sha(p) for p in inputs},
        dependencies={str(p.resolve()): sha(p) for p in [Path(__file__),
                      Path(__file__).with_name('world_gpu.py'), Path(__file__).with_name('world_allgame.py'),
                      Path(__file__).with_name('world_mapanything.py')]},
        versions=dict(pycolmap=pycolmap.__version__, numpy=np.__version__),
        non_navigation=[dict(source_id=sid, role=v['role'], status='separate_non_navigation_not_camera_scheduled')
                        for sid, v in sorted(videos.items()) if sid not in navigation],
        navigation_sources=len(navigation), gpu_calls=0)


def native_K(K, native_wh, processed_wh, pixel_matrix=None):
    sx, sy = np.asarray(processed_wh, float)/np.asarray(native_wh, float)
    resize = np.array([[sx, 0, (sx-1)/2], [0, sy, (sy-1)/2], [0, 0, 1.]])
    if pixel_matrix is not None and not np.allclose(resize, pixel_matrix, atol=1e-12):
        raise ValueError('Unknown preprocessing: half-pixel transform mismatch')
    result = np.linalg.solve(resize, np.asarray(K, float))
    if (not np.isfinite(result).all() or min(result[0, 0], result[1, 1]) <= 0 or
            not np.allclose(result[2], [0, 0, 1]) or abs(result[0, 1]) > 1e-6 or abs(result[1, 0]) > 1e-6):
        raise ValueError('Invalid PINHOLE prior')
    return result


def collect_calibrations(gpu=GPU, wanted=None):
    """Only read completed immutable NPZs. Never import a model/backend or neural poses."""
    observations = defaultdict(list)
    for status in sorted((Path(gpu)/'windows').glob('*.json')):
        report = read(status)
        if report.get('status') != 'completed':
            continue
        samples = report['window']['samples']
        if wanted is not None and not any(s['content_key'] in wanted for s in samples):
            continue
        artifact = report['artifact']
        check_hashes({artifact['path']: artifact['sha256']})
        resolution = report['metrics']['resolution']
        if resolution.get('crop') is not None:
            raise ValueError('Cropped calibration unsupported')
        with np.load(artifact['path'], allow_pickle=False) as z:
            Ks, rgb = z['intrinsics'], z['rgb']
            if len(Ks) != len(samples) or len(rgb) != len(samples):
                raise ValueError('NPZ/sample count mismatch')
            for i, sample in enumerate(samples):
                key = sample['content_key']
                if wanted is not None and key not in wanted:
                    continue
                verify_image(sample)
                with Image.open(sample['path']) as im:
                    resized = np.asarray(im.convert('RGB').resize(tuple(resolution['processed_wh']), Image.Resampling.BICUBIC))
                if not np.array_equal(rgb[i], resized):
                    raise ValueError('GPU RGB/source pixel identity mismatch')
                K = native_K(Ks[i], sample['native_wh'], resolution['processed_wh'], resolution['pixel_center_matrix'])
                observations[key].append(dict(K=K.tolist(), native_wh=sample['native_wh'],
                    source_png=sample['path'], source_png_sha256=sample['png_sha256'],
                    report=str(status), report_sha256=sha(status), artifact=artifact,
                    sample_index=i, sample=sample, resolution=resolution,
                    processed_rgb_sha256=hashlib.sha256(rgb[i].tobytes()).hexdigest()))
    return observations


def calibration_for(job, observations):
    bywh = defaultdict(list)
    proof = []
    for row in job['images']:
        found = observations.get(row['content_key'], [])
        if found:
            wh = tuple(row['native_wh'])
            if any(tuple(o['native_wh']) != wh for o in found):
                raise ValueError('Calibration source dimensions mismatch')
            bywh[wh].append(np.median([o['K'] for o in found], axis=0))
            proof.append(dict(content_key=row['content_key'], observations=found))
    required = {tuple(r['native_wh']) for r in job['images']}
    if not required or any(len(bywh[wh]) < 2 for wh in required):
        return None
    return dict(kind='model-inferred PRIOR, NOT GT or known FOV',
                conversion='inverse(exact native-to-processed half-pixel matrix) @ K_processed',
                aggregation='median per distinct source image, then median per NAVLIST/nativeWH',
                cameras={f'{w}x{h}': dict(native_wh=[w, h], K=np.median(bywh[(w, h)], axis=0).tolist(),
                                        distinct_source_images=len(bywh[(w, h)])) for w, h in sorted(required)},
                proof=proof)


def import_database(path, job, calibration):
    """Import native SIFT and raw indices; H/F cache is explicitly not imported."""
    ids, cameras, xy = {}, {}, {}
    verification = []
    with pycolmap.Database.open(path) as db:
        for wh, prior in calibration['cameras'].items():
            K = np.asarray(prior['K'])
            camera = pycolmap.Camera(model='PINHOLE', width=prior['native_wh'][0], height=prior['native_wh'][1],
                                     params=[K[0, 0], K[1, 1], K[0, 2], K[1, 2]], has_prior_focal_length=True)
            camera.camera_id = db.write_camera(camera)
            cameras[wh] = camera
        for row in job['images']:
            verify_image(row)
            check_hashes({row['feature_path']: row['feature_sha256']})
            key = row['content_key']
            camera = cameras['%sx%s' % tuple(row['native_wh'])]
            image_id = db.write_image(pycolmap.Image(name=key+'.png', camera_id=camera.camera_id))
            ids[key] = image_id
            with np.load(row['feature_path'], allow_pickle=False) as z:
                xy[key] = z['xy'].astype(np.float32)
                db.write_keypoints(image_id, xy[key])
                descriptors = pycolmap.FeatureDescriptorsFloat(type=pycolmap.FeatureExtractorType.SIFT,
                                                                data=z['descriptors'].astype(np.float32))
                db.write_descriptors(image_id, pycolmap.FeatureDescriptors.from_float(descriptors))
        opts = pycolmap.TwoViewGeometryOptions(compute_relative_pose=True, min_num_inliers=20)
        opts.ransac.random_seed = 42
        opts.ransac.max_error = 2.
        opts.ransac.num_threads = 2
        bykey = {r['content_key']: r for r in job['images']}
        for edge in job['edges']:
            a, b = edge['a'], edge['b']
            matches = np.asarray(edge['matches'], dtype=np.uint32).reshape(-1, 2)
            if len(matches) and (matches[:, 0].max() >= len(xy[a]) or matches[:, 1].max() >= len(xy[b])):
                raise ValueError('Cached feature index out of range')
            ca = cameras['%sx%s' % tuple(bykey[a]['native_wh'])]
            cb = cameras['%sx%s' % tuple(bykey[b]['native_wh'])]
            geom = pycolmap.estimate_two_view_geometry(ca, xy[a], cb, xy[b], matches, opts)
            db.write_matches(ids[a], ids[b], matches)
            db.write_two_view_geometry(ids[a], ids[b], geom)
            verification.append(dict(a=a, b=b, raw_matches=len(matches), inliers=len(geom.inlier_matches),
                                     configuration=int(geom.config), calibrated_pose=geom.cam2_from_cam1 is not None))
    return verification


def mapping_options(seconds=120):
    opts = pycolmap.IncrementalPipelineOptions()
    opts.num_threads = 2
    opts.random_seed = 42
    opts.max_runtime_seconds = seconds
    opts.min_model_size = 3
    opts.max_num_models = 15
    opts.max_model_overlap = 3
    opts.ba_refine_focal_length = False
    opts.ba_refine_principal_point = False
    opts.ba_refine_extra_params = False
    opts.ba_refine_sensor_from_rig = False
    opts.ba_use_gpu = False
    opts.ba_global_max_num_iterations = 60
    opts.mapper.num_threads = 2
    opts.mapper.random_seed = 42
    opts.mapper.abs_pose_refine_focal_length = False
    opts.mapper.abs_pose_refine_extra_params = False
    opts.mapper.init_min_num_inliers = 30
    opts.mapper.init_min_tri_angle = 2.
    opts.mapper.filter_min_tri_angle = 1.
    opts.mapper.filter_max_reproj_error = 3.
    opts.mapper.abs_pose_max_error = 3.
    opts.triangulation.min_angle = 1.
    opts.structure_less_registration_fallback = False
    return opts


def distribution(values):
    v = np.asarray(values, float)
    return dict(count=len(v), median=float(np.median(v)), p90=float(np.percentile(v, 90)), max=float(v.max())) if len(v) else dict(count=0)


def export_component(rec, job, component_id):
    """Numeric assembler interface, with full native reprojection/cheirality audit."""
    bykey = {r['content_key']: r for r in job['images']}
    cameras, poses = [], {}
    for image in rec.images.values():
        if not image.has_pose:
            continue
        row = bykey[Path(image.name).stem]
        pose = image.cam_from_world()
        W = np.eye(4)
        W[:3, :3], W[:3, 3] = pose.rotation.matrix(), pose.translation
        C = np.linalg.inv(W)
        K = rec.cameras[image.camera_id].calibration_matrix()
        poses[image.image_id] = (W, C, K, row)
        cameras.append(dict(image_id=image.image_id, image=image.name, content_key=row['content_key'],
            native_wh=row['native_wh'], K=K.tolist(), world_to_camera=W.tolist(), camera_to_world=C.tolist(),
            center=C[:3, 3].tolist(), provenance=row, version_label=job['version_label']))
    points, residuals, depths, angles = [], [], [], []
    cross = 0
    for pid, point in rec.points3D.items():
        observations, rays, clips = [], [], set()
        for element in point.track.elements:
            if element.image_id not in poses:
                continue
            W, C, K, row = poses[element.image_id]
            image = rec.images[element.image_id]
            measured = np.asarray(image.points2D[element.point2D_idx].xy)
            p = W[:3, :3]@point.xyz+W[:3, 3]
            pred = K@p
            predicted = pred[:2]/pred[2]
            error = float(np.linalg.norm(predicted-measured))
            residuals.append(error)
            depths.append(float(p[2]))
            ray = point.xyz-C[:3, 3]
            rays.append(ray/np.linalg.norm(ray))
            clips.update(a['source_id'] for a in row['scope_aliases'])
            observations.append(dict(image=image.name, image_id=element.image_id, content_key=row['content_key'],
                point2D_idx=element.point2D_idx, xy=measured.tolist(), projected_xy=predicted.tolist(),
                depth_z=float(p[2]), reprojection_px=error))
        parallax = max((float(np.degrees(np.arccos(np.clip(a@b, -1, 1))))
                        for a, b in itertools.combinations(rays, 2)), default=0.)
        angles.append(parallax)
        cross += len(clips) > 1
        points.append(dict(id=int(pid), xyz=point.xyz.tolist(), color=point.color.tolist(),
                           parallax_deg=parallax, source_ids=sorted(clips), observations=observations))
    support = Counter(a['source_id'] for c in cameras for a in c['provenance']['scope_aliases'])
    nearest = []
    for c in cameras:
        other = [(float(np.linalg.norm(np.asarray(c['center'])-d['center'])), d['content_key']) for d in cameras if d is not c]
        if other:
            distance, key = min(other)
            nearest.append(dict(content_key=c['content_key'], nearest_content_key=key, distance_arbitrary_sfm_units=distance))
    metrics = dict(registered=len(cameras), selected=len(job['images']), points=len(points),
        clip_coverage=dict(support), selected_clips=len(job['source_ids']), registered_clips=len(support),
        tracks_cross_clip=cross, reprojection_px=distribution(residuals), parallax_deg=distribution(angles),
        cheirality_positive_fraction=float(np.mean(np.asarray(depths) > 0)) if depths else None,
        observations=len(depths), nearest_cameras=nearest, evaluation='training consistency, not independent GT')
    accepted = (len(cameras) >= 3 and len(points) >= 30 and depths and min(depths) > 0 and
                np.percentile(residuals, 90) <= 3 and np.median(angles) >= 1.)
    return dict(schema=1, id=component_id, list_id=job['list_id'], version_label=job['version_label'],
        state=job['state'], policy=POLICY, units='arbitrary SfM units; unknown scale',
        root_relation='unknown; never align by image alias alone', status='camera_foundation' if accepted else 'fallback_needed',
        cameras=cameras, points=points, metrics=metrics)


def load_component(path, require_accepted=True):
    """Dense callers must select a root explicitly and keep version labels intact."""
    component = read(path)
    if require_accepted and component['status'] != 'camera_foundation':
        raise ValueError('Component has not passed camera foundation gates')
    return component


def proof_valid(job_path, signature):
    if not Path(job_path).is_file():
        return False
    previous = read(job_path)
    if previous.get('signature') != signature or previous.get('status') not in ('camera_foundation', 'partial_camera_foundation', 'fallback_needed'):
        return False
    try:
        check_hashes(previous['input_hashes'])
        check_hashes(previous['artifact_hashes'])
    except (ValueError, OSError):
        return False
    return previous


def run_job(job, calibration, output, plan, seconds=120, resume=False):
    """Run one scoped CPU job; valid previous proof freezes the original prior."""
    output = Path(output)
    guard(output)
    signature = fingerprint(dict(job=job, inputs=plan['inputs'], dependencies=plan['dependencies'],
                                 versions=plan['versions'], seconds=seconds))
    job_path = output/'jobs'/(job['id']+'.json')
    if resume:
        valid = proof_valid(job_path, signature)
        if valid:
            return dict(valid, resumed=True)
    if calibration is None:
        result = dict(id=job['id'], signature=signature, status='waiting_calibration',
                      reason='Need at least two distinct completed source images per list/nativeWH', components=[])
        dump(job_path, result)
        return result
    folder = output/job['id']
    # New attempt folders preserve old outputs if a proof is invalid; never overwrite evidence.
    folder.mkdir(exist_ok=True)
    attempt = folder/('attempt-'+str(time.time_ns()))
    attempt.mkdir()
    images = attempt/'images'
    images.mkdir()
    expected = dict(plan['inputs'], **plan['dependencies'])
    for r in job['images']:
        expected[r['path']] = r['png_sha256']
        expected[r['feature_path']] = r['feature_sha256']
        verify_image(r)
        (images/(r['content_key']+'.png')).symlink_to(r['path'])
    for source in calibration['proof']:
        for o in source['observations']:
            expected[o['artifact']['path']] = o['artifact']['sha256']
            expected[o['report']] = o['report_sha256']
            expected[o['source_png']] = o['source_png_sha256']
    check_hashes(expected)
    dump(attempt/'calibration.json', calibration)
    db = attempt/'features.db'
    verification = import_database(db, job, calibration)
    dump(attempt/'verification.json', verification)
    opts = mapping_options(seconds)
    models = pycolmap.incremental_mapping(db, images, attempt/'models', options=opts)
    components = []
    registered = set()
    for mid, rec in sorted(models.items()):
        component = export_component(rec, job, f'{job["id"]}:{mid}')
        dest = attempt/f'component-{mid}.json'
        dump(dest, component)
        registered.update(c['content_key'] for c in component['cameras'])
        components.append(dict(path=str(dest), status=component['status'], metrics=component['metrics']))
    check_hashes(expected)
    for r in job['images']:
        verify_image(r)
    good = any(c['status'] == 'camera_foundation' for c in components)
    status = ('camera_foundation' if len(registered) == len(job['images']) and not job['cap_deferred'] and not job['feature_missing']
              else 'partial_camera_foundation') if good else 'fallback_needed'
    result = dict(id=job['id'], signature=signature, status=status, components=components,
        version_label=job['version_label'], modules=job['modules'], selected=len(job['images']),
        registered_unique=len(registered), unregistered=sorted({r['content_key'] for r in job['images']}-registered),
        cap_deferred=job['cap_deferred'], feature_missing=job['feature_missing'],
        calibrated_edges=len(verification), calibrated_pose_edges=sum(v['calibrated_pose'] for v in verification),
        input_hashes=expected, inputs_unchanged=True, source_pixels_verified_before_after=True,
        options=opts.todict(), gpu_calls=0, peak_rss_bytes=resource.getrusage(resource.RUSAGE_SELF).ru_maxrss*1024,
        artifact_hashes={str(p): sha(p) for p in attempt.rglob('*') if p.is_file() and not p.is_symlink()}, resumed=False)
    # pybind enum/set options are represented for audit rather than JSON serialization.
    result['options'] = str(opts)
    dump(job_path, result)
    guard(output)
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--frames', type=Path, default=FRAMES)
    parser.add_argument('--overlap', type=Path, default=OVERLAP)
    parser.add_argument('--catalog', type=Path, default=CATALOG)
    parser.add_argument('--gpu', type=Path, default=GPU, help='Read-only completed intrinsic priors')
    parser.add_argument('--output', type=Path, default=BASE/'game-sfm-cpu-20261024')
    parser.add_argument('--resume', action='store_true')
    parser.add_argument('--all-ready', action='store_true')
    parser.add_argument('--representatives', type=int, default=0, help='Execute N ready lists, prioritize module2600')
    parser.add_argument('--list', action='append', default=[], help='Execute exact NAVLIST ID (repeatable)')
    parser.add_argument('--image-cap', type=int, default=150)
    parser.add_argument('--seconds', type=int, default=120, help='Per-list mapper budget')
    args = parser.parse_args()
    if args.output.exists() and not args.resume:
        raise ValueError('Existing output requires --resume')
    args.output.mkdir(exist_ok=True)
    (args.output/'jobs').mkdir(exist_ok=True)
    guard(args.output)
    plan = build_plan(args.frames, args.overlap, args.catalog, args.image_cap)
    plan_path = args.output/'plan.json'
    if plan_path.exists() and fingerprint(read(plan_path)) != fingerprint(plan):
        raise ValueError('Plan/dependency/input drift: use a new output directory')
    dump(plan_path, plan)
    check_hashes(plan['inputs'])
    wanted = {r['content_key'] for j in plan['jobs'] for r in j['images']}
    observations = collect_calibrations(args.gpu, wanted)
    ready = [(j, calibration_for(j, observations)) for j in plan['jobs']]
    ranked = sorted([(j, c) for j, c in ready if c],
                    key=lambda x: ('module2600' not in x[0]['modules'], -len(x[0]['edges']), x[0]['id']))
    execute = set(args.list)
    if args.all_ready:
        execute.update(j['id'] for j, c in ranked)
    representatives = []
    seen_modules = set()
    for j, c in ranked:
        if not set(j['modules']) <= seen_modules:
            representatives.append(j['id'])
            seen_modules.update(j['modules'])
    representatives.extend(j['id'] for j, c in ranked if j['id'] not in representatives)
    execute.update(representatives[:args.representatives])
    if execute-{j['id'] for j in plan['jobs']}:
        raise ValueError('Unknown list ID')
    summary = dict(policy=POLICY, gpu_calls=0, output=str(args.output), scopes=[],
                   non_navigation=plan['non_navigation'], navigation_sources=plan['navigation_sources'])
    for job, calibration in ready:
        path = args.output/'jobs'/(job['id']+'.json')
        if job['id'] in execute or calibration is None:
            result = run_job(job, calibration, args.output, plan, args.seconds, args.resume)
        elif path.exists() and read(path).get('status') in ('camera_foundation', 'partial_camera_foundation', 'fallback_needed'):
            signature = fingerprint(dict(job=job, inputs=plan['inputs'], dependencies=plan['dependencies'], versions=plan['versions'], seconds=args.seconds))
            result = proof_valid(path, signature) or dict(id=job['id'], status='invalid_proof_needs_rerun', components=[])
        else:
            result = dict(id=job['id'], status='ready_not_executed', components=[])
            dump(path, result)
        summary['scopes'].append(dict(id=job['id'], status=result['status'], modules=job['modules'],
            version_label=job['version_label'], selected=len(job['images']), cap_deferred=len(job['cap_deferred']),
            feature_missing=len(job['feature_missing']), candidate_edges=len(job['edges']),
            calibration_source_images=len(calibration['proof']) if calibration else 0,
            registered=result.get('registered_unique', 0), components=result['components']))
        dump(args.output/'summary.json', summary)
        print('SCOPE', job['id'], result['status'], 'selected', len(job['images']), 'registered', result.get('registered_unique', 0), flush=True)
    check_hashes(plan['inputs'])
    summary['counts'] = dict(Counter(s['status'] for s in summary['scopes']))
    summary['input_hashes_unchanged'] = True
    summary['peak_rss_bytes'] = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss*1024
    summary['output_bytes'] = sum(p.stat().st_size for p in args.output.rglob('*') if p.is_file() and not p.is_symlink())
    dump(args.output/'summary.json', summary)
    print('COMPLETE', json.dumps(summary['counts']), args.output, flush=True)


if __name__ == '__main__':
    main()

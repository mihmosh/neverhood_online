#!/usr/bin/env python3
"""One bounded opening-zone camera solve; cached features/depth only, no fusion."""
import os
for _key in ('OMP_NUM_THREADS', 'OPENBLAS_NUM_THREADS', 'MKL_NUM_THREADS', 'NUMEXPR_NUM_THREADS'):
    os.environ[_key] = '2'
import argparse
from collections import Counter, defaultdict
import hashlib
from pathlib import Path
import time
import uuid

import numpy as np
from PIL import Image
import world_game_sfm as sfm
from world_hybrid_prior import resize_matrix, bilinear, calibrate, apply_model, is_test, unproject

LISTS = ['004b67b8', '004b67e8', '004b6878', '004b68a8']
REFERENCE = '4681889a222e533a7dae88acefae606b670331a878c589fddf56f78643d4809b'
PRIOR = sfm.BASE/'opening-zone-20261024T135634Z-50bdb881'


def similarity(a, b):
    """Native-resolution luminance SSIM plus perceptual difference hash distance."""
    x, y = a.mean(-1).astype(float), b.mean(-1).astype(float)
    cov = np.mean((x-x.mean())*(y-y.mean()))
    ssim = ((2*x.mean()*y.mean()+6.5025)*(2*cov+58.5225)/
            ((x.mean()**2+y.mean()**2+6.5025)*(x.var()+y.var()+58.5225)))
    def dhash(v):
        v = np.asarray(Image.fromarray(v.astype(np.uint8)).resize((9, 8)))
        return v[:, 1:] > v[:, :-1]
    return float(ssim), int(np.count_nonzero(dhash(x) != dhash(y)))


def components(keys, edges):
    graph = {k: set() for k in keys}
    for e in edges:
        if e['a'] in graph and e['b'] in graph:
            graph[e['a']].add(e['b']); graph[e['b']].add(e['a'])
    groups = []
    unseen = set(keys)
    while unseen:
        todo = [min(unseen)]; group = set()
        while todo:
            k = todo.pop()
            if k in group:
                continue
            group.add(k); unseen.discard(k); todo.extend(graph[k]-group)
        groups.append(group)
    return sorted(groups, key=lambda g: (-len(g), min(g)))


def prepare(manifest, prior, output):
    if manifest['allowedListIds'] != LISTS:
        raise ValueError('Unexpected opening scope')
    scoped, aliases = {}, defaultdict(list)
    for video in manifest['videos']:
        for sample in video['samples']:
            key = sample['content_key']; scoped[key] = sample
            for resource in video['resourceHashes']:
                for ref in video['references'][resource]:
                    if ref['listId'] not in LISTS:
                        raise ValueError('Out-of-scope alias')
                    aliases[key].append(dict(source_id=sample['source_id'], sourceClipHash=resource,
                        sourceVideoFrame=sample['frame'], pts_time=sample.get('pts_time'), **ref))
    features = {r['content_key']: r for r in sfm.rows(sfm.OVERLAP/'images.jsonl') if r['content_key'] in scoped}
    edges = [dict(a=r['a'], b=r['b'], matches=r['matches']) for r in sfm.rows(sfm.OVERLAP/'pair-results.jsonl')
             if r.get('status') == 'accepted_geometric_2d' and r.get('matches') and r['a'] in scoped and r['b'] in scoped]
    degree = Counter(k for e in edges for k in (e['a'], e['b']))
    quality, pixels, rejected = {}, {}, {}
    for key, row in features.items():
        rgb = sfm.verify_image(scoped[key]); pixels[key] = rgb
        with np.load(row['feature_path'], allow_pickle=False) as f:
            xy = f['xy']; cells = np.floor(xy/np.array([80, 60])).astype(int)
            coverage = len(set(map(tuple, cells)))
        visible = float((rgb.max(-1)>15).mean())
        red = float(((rgb[..., 0].astype(float)>1.7*(rgb[..., 1]+1.)) & (rgb[..., 0]>80)).mean())
        quality[key] = dict(std=float(rgb.std()), visible=visible, red_fraction=red,
                            features=len(xy), occupied_cells=coverage)
        if rgb.std()<18 or visible<.45 or len(xy)<45 or coverage<6 or red>.75:
            rejected[key] = 'nearblack/nearuniform/isolated closeup: '+str(quality[key])
    rawkeys = {s['cache']['content_key'] for s in manifest['samples']}
    ordered = sorted(set(features)-set(rejected), key=lambda k: (k!=REFERENCE, -degree[k], k not in rawkeys, k))
    kept, held_resources = [], set()
    for key in ordered:
        held = {a['sourceClipHash'] for a in aliases[key] if a['field']=='fileHash'}
        if held & held_resources:
            rejected[key] = 'one held frame per resource'; continue
        duplicate = next((k for k in kept if (lambda q: q[0]>.995 or (q[1]<=2 and q[0]>.97))(similarity(pixels[key], pixels[k]))), None)
        if duplicate:
            rejected[key] = 'native SSIM/dHash near duplicate of '+duplicate; continue
        kept.append(key); held_resources.update(held)
    groups = components(kept, edges)
    # Grow through measured edges, preserving bridge connectivity rather than thumbnail diversity.
    selected = []
    for group in groups:
        frontier = {REFERENCE} if REFERENCE in group else {max(group, key=lambda k: degree[k])}
        while frontier and len(selected)<150:
            k = max(frontier, key=lambda k: (k==REFERENCE, k in rawkeys, degree[k], k))
            frontier.remove(k)
            if k in selected: continue
            selected.append(k)
            for e in edges:
                if e['a']==k and e['b'] in group and e['b'] not in selected: frontier.add(e['b'])
                if e['b']==k and e['a'] in group and e['a'] not in selected: frontier.add(e['a'])
    records = [dict(features[k], aliases=aliases[k], scope_aliases=aliases[k]) for k in selected]
    selected_set = set(selected)
    job = dict(id='opening-combined', list_id='+'.join(LISTS), version_label='Module2300:initial-normal:combined',
        state=manifest['state'], modules=['module2300'], source_ids=sorted({a['source_id'] for k in scoped for a in aliases[k]}),
        images=records, edges=[e for e in edges if e['a'] in selected_set and e['b'] in selected_set],
        cap_deferred=sorted(set(kept)-selected_set), feature_missing=sorted(set(scoped)-set(features)))
    with np.load(prior/'predictions.npz', allow_pickle=False) as z:
        Ks = z['intrinsics']
        for i,sample in enumerate(manifest['samples']):
            rgb = sfm.verify_image(sample['cache'])
            expected = np.asarray(Image.fromarray(rgb).resize((224,168),Image.Resampling.LANCZOS))
            if not np.array_equal(expected,z['rgb'][i]):
                raise ValueError('Raw24 RGB does not match exact native source resize')
        calibration_keys = [(i,s['cache']['content_key']) for i,s in enumerate(manifest['samples'])
                            if s['cache']['content_key'] in quality and s['cache']['content_key'] not in rejected
                            and quality[s['cache']['content_key']]['occupied_cells']>=10
                            and quality[s['cache']['content_key']]['red_fraction']<.5]
        if len(calibration_keys)<2: raise ValueError('Insufficient textured wide-view K priors')
        native = [sfm.native_K(Ks[i], [320,240], [224,168]) for i,k in calibration_keys]
    K = np.median(native, axis=0)
    calibration = dict(kind='model-inferred shared PINHOLE prior, NOT known FOV',
        aggregation='median of distinct textured spatially distributed native local24 K; exact inverse half-pixel resize',
        cameras={'320x240':dict(native_wh=[320,240],K=K.tolist())}, proof=[],
        local24_proof=[dict(index=i,content_key=k,K_native=n.tolist(),quality=quality[k]) for (i,k),n in zip(calibration_keys,native)])
    sfm.dump(output/'selection.json',dict(scoped_images=len(scoped), selected=selected, rejected=rejected,
        feature_graph_components=[len(g) for g in groups], quality=quality, reference_retained=REFERENCE in selected,
        exact_scope=LISTS, scoped_aliases=dict(aliases), selection='native SSIM/dHash pruning and accepted-edge graph growth; no RGB approximation score'))
    return job, calibration


def depth_candidate(component, prior, manifest, output):
    cameras = {c['content_key']:c for c in component['cameras']}
    observations = defaultdict(list)
    for point in component['points']:
        for obs in point['observations']:
            observations[obs['content_key']].append(dict(point_id=point['id'], xy_native=obs['xy'],
                sfm_depth_z=obs['depth_z'], split='test' if is_test(point['id']) else 'fit'))
    depth, poses, Ks, rgbs, worlds, indices, reports, excluded = [], [], [], [], [], [], [], []
    with np.load(prior/'predictions.npz', allow_pickle=False) as z:
        h,w=z['rgb'].shape[1:3]
        resize = resize_matrix(np.array([320,240]), [w,h])
        for i,sample in enumerate(manifest['samples']):
            key=sample['cache']['content_key']
            if key not in cameras:
                excluded.append(dict(index=i,reason='not registered in accepted largest component')); continue
            raw=z['depth_z'][i,...,0].astype(float); rows=[]
            for row in observations[key]:
                xy=(resize@[*row['xy_native'],1])[:2]
                if (xy>=0).all() and (xy<=[w-1,h-1]).all():
                    rows.append(dict(row,xy_processed=xy.tolist(),raw_prior_depth_z=bilinear(raw,xy)))
            try:
                models,_ = calibrate([r['raw_prior_depth_z'] for r in rows], [r['sfm_depth_z'] for r in rows],
                                    [r['split']=='test' for r in rows],raw)
            except ValueError as error:
                excluded.append(dict(index=i,reason=str(error))); continue
            # Model selection uses FIT only. The deterministic test landmarks never select/refit.
            chosen = int(models[1]['solver_success'] and models[1]['fit']['median_abs_relative']<.95*models[0]['fit']['median_abs_relative']
                         and models[1]['fit']['p90_abs_relative']<=models[0]['fit']['p90_abs_relative'])
            d=apply_model(raw,models[chosen]).astype(np.float32)
            cam=cameras[key]; K=resize@cam['K']; pose=np.array(cam['camera_to_world'])
            depth.append(d); poses.append(pose); Ks.append(K); rgbs.append(z['rgb'][i]); worlds.append(unproject(d,K,pose));indices.append(i)
            reports.append(dict(index=i,content_key=key,models=models,selected_method=models[chosen]['method'],correspondences=rows))
        if indices:
            np.savez_compressed(output/'predictions.npz',depth_z=np.array(depth)[...,None],camera_poses=np.array(poses),
                intrinsics=np.array(Ks),rgb=np.array(rgbs),pts3d=np.array(worlds,dtype=np.float32),
                raw_depth_z=z['depth_z'][indices],fusion_observed_mask=z['fusion_observed_mask'][indices],
                source_frames=z['source_frames'][indices],source_clip_hashes=z['source_clip_hashes'][indices],
                source_video_frames=z['source_video_frames'][indices])
    sfm.dump(output/'depth-calibration.json',dict(frames=reports,excluded=excluded,matched_raw_prior_count=len(cameras.keys() & {s['cache']['content_key'] for s in manifest['samples']}),
        calibrated_count=len(indices),selection='FIT ONLY, deterministic globally point-disjoint test; SfM training observations are not independent GT'))
    return indices, reports


def audit_summary(output):
    """Read-only source audit and compact component evidence; never reruns mapping."""
    output=Path(output);run=sfm.read(output/'run.json');sfm.check_hashes(run['source_hashes'])
    manifest=sfm.read(Path(next(p for p in run['source_hashes'] if p.endswith('zone-scope.json'))))
    rawkeys={s['cache']['content_key'] for s in manifest['samples']}
    summaries=[]
    for report in run['components']:
        c=sfm.read(report['path']);keys={v['content_key'] for v in c['cameras']}
        summaries.append(dict(id=c['id'],path=report['path'],status=c['status'],registered=len(keys),
            nodes=sorted({a['listId'] for v in c['cameras'] for a in v['provenance']['scope_aliases']}),
            matched_raw_prior_count=len(keys & rawkeys),reference_registered=REFERENCE in keys,
            reprojection_px=c['metrics']['reprojection_px'],parallax_deg=c['metrics']['parallax_deg'],
            positive_depth_fraction=c['metrics']['cheirality_positive_fraction'],points=len(c['points'])))
    job=sfm.read(output/'jobs/opening-combined.json')
    calibration=sfm.read(Path(run['components'][0]['path']).parent/'calibration.json') if run['components'] else None
    sfm.dump(output/'audit.json',dict(components=summaries,registered_unique=job['registered_unique'],
        unregistered_selected=job['unregistered'],fixed_K=calibration['cameras'] if calibration else {},
        calibration_source_count=len(calibration['local24_proof']) if calibration else 0,
        source_hashes_unchanged=True,source_pixel_hash_scope_proof='combined-job.json image records contain native dimensions, PNG/RGB SHA256 and scope-only source/frame aliases; independently verified by artifact test',
        depth_fit='NOT RUN: no component passes >=3/4-node gate' if not run['calibrated_depth_count'] else 'depth-calibration.json',
        four_nodes_connectable_under_this_configuration=any(len(c['nodes'])==4 for c in summaries),
        no_improvement_claim=True))


def main():
    parser=argparse.ArgumentParser(description=__doc__);parser.add_argument('--prior',type=Path,default=PRIOR)
    args=parser.parse_args(); start=time.monotonic()
    output=sfm.BASE/('opening-zone-cameras-'+time.strftime('%Y%m%dT%H%M%SZ',time.gmtime())+'-'+uuid.uuid4().hex[:8]);output.mkdir();(output/'jobs').mkdir()
    print('OUTPUT',output,flush=True)
    paths=[args.prior/'predictions.npz',args.prior/'zone-scope.json',args.prior/'run.json',sfm.OVERLAP/'images.jsonl',sfm.OVERLAP/'pair-results.jsonl']
    hashes={str(p):sfm.sha(p) for p in paths};manifest=sfm.read(args.prior/'zone-scope.json')
    job,calibration=prepare(manifest,args.prior,output);sfm.dump(output/'combined-job.json',job)
    plan=dict(inputs=hashes,dependencies={str(Path(__file__).resolve()):sfm.sha(__file__)},versions=dict(pycolmap=sfm.pycolmap.__version__))
    result=sfm.run_job(job,calibration,output,plan,seconds=120)
    components_=[sfm.load_component(c['path'],require_accepted=False) for c in result['components']]
    largest=max(components_,key=lambda c:len(c['cameras']),default=None)
    indices=[];reports=[]; nodes=[];accepted=False
    if largest:
        nodes=sorted({a['listId'] for c in largest['cameras'] for a in c['provenance']['scope_aliases']})
        centers=np.array([c['center'] for c in largest['cameras']]);diameter=float(np.linalg.norm(centers[:,None]-centers[None,:],axis=-1).max())
        accepted=largest['status']=='camera_foundation' and len(nodes)>=3 and diameter>1e-5
        sfm.dump(output/'largest-component.json',largest)
        if accepted: indices,reports=depth_candidate(largest,args.prior,manifest,output)
    sfm.check_hashes(hashes)
    summary=dict(status='candidate_unvalidated' if indices else 'failed_no_acceptable_depth_candidate',source_kind='learneddepth+featureSfMcameras',
        output=str(output),registered=len(largest['cameras']) if largest else 0,selected=len(job['images']),registered_nodes=nodes,total_nodes=4,
        all_four_connectable=len(nodes)==4,accepted_camera_component=bool(accepted),calibrated_depth_count=len(indices),
        matched_raw_prior_count=sum(s['cache']['content_key'] in {c['content_key'] for c in largest['cameras']} for s in manifest['samples']) if largest else 0,
        reference_registered=any(c['content_key']==REFERENCE for c in largest['cameras']) if largest else False,
        metrics=largest['metrics'] if largest else {},components=result['components'],source_hashes=hashes,source_hashes_unchanged=True,
        samples=[manifest['samples'][i] for i in indices],resolution=dict(native_wh=[320,240],processed_wh=[224,168],pixel_center_matrix=resize_matrix(np.array([320,240]),[224,168]).tolist()),
        units='arbitrary SfM scale; inferred fixed K, not known FOV',camera_convention='cam2world +Z forward +Y down',
        gpu_calls=0,mapping_budget_seconds=120,elapsed_seconds=time.monotonic()-start,
        caveat='Training camera consistency and sparse depth validation only; no mesh/render improvement claim. All components retained separately; no gauge grafting.')
    sfm.dump(output/'run.json',summary)
    audit_summary(output)
    print('RESULT', {k:summary[k] for k in ('status','registered','selected','registered_nodes','matched_raw_prior_count','calibrated_depth_count','reference_registered')},flush=True)


if __name__=='__main__': main()

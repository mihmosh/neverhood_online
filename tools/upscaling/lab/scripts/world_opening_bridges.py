#!/usr/bin/env python3
"""Fresh native WALK chains, local SIFT matching and ONE fixed-K opening solve."""
import os
for key in ('OMP_NUM_THREADS','OPENBLAS_NUM_THREADS','MKL_NUM_THREADS'):os.environ[key]='2'
from collections import defaultdict,Counter
from pathlib import Path
import subprocess
import time
import uuid
import cv2
import numpy as np
from PIL import Image
import world_opening_cameras as opening
from world_opening_cameras import sfm
from world_hybrid_prior import pooled_quality

WALKS=('0008a0c3','0008c145','000a4145','000c4145','0008484d','000a8249','000d0451','00094245')
PRIOR=sfm.BASE/'opening-zone-20261024T150953Z-dc32c5e6'


def sample_frames(count, mandatory=(), cap=20):
    selected={0,count-1,*mandatory}
    grid=list(range(0,count,4))
    while len(selected)<min(cap,count) and grid:
        frame=max(grid,key=lambda f:min(abs(f-s) for s in selected));grid.remove(frame);selected.add(frame)
    return sorted(selected)


def pairs_for(records, chains, anchors, descriptors):
    pairs=set();reasons=defaultdict(set)
    def add(a,b,reason):
        if a==b:return
        p=tuple(sorted((a,b)))
        if p not in pairs and len(pairs)>=4000:return
        pairs.add(p);reasons[p].add(reason)
    for chain in chains.values():
        for i,a in enumerate(chain):
            for b in chain[i+1:i+5]:add(a,b,'temporal_1_to_4')
        for a in chain[:2]+chain[-2:]:
            for b in anchors:add(a,b,'walk_endpoint_to_anchor')
    keys=sorted(records);D=np.array([descriptors[k] for k in keys]);dist=((D[:,None]-D[None,:])**2).mean(-1)
    for i,a in enumerate(keys):
        for j in np.argsort(dist[i])[1:13]:add(a,keys[j],'appearance_loop')
        ranked=sorted(anchors,key=lambda b:dist[i,keys.index(b)])
        for b in ranked[:8]:add(a,b,'nearest_anchor')
    if len(pairs)>4000:raise ValueError('Local pair cap exceeded')
    return sorted(pairs),reasons


def audit_result(output):
    """Summarize persisted evidence without fitting or changing any camera/depth."""
    output=Path(output);run=sfm.read(output/'run.json');job=sfm.read(output/'combined-job.json')
    sfm.check_hashes(run['source_hashes'])
    manifest=sfm.read(Path(run['source_prior'])/'zone-scope.json')
    for sample in manifest['samples']:sfm.verify_image(sample['cache'])
    for row in job['images']:sfm.verify_image(row)
    largest=sfm.read(output/'largest-component.json');keys={c['content_key'] for c in largest['cameras']}
    selection=sfm.read(output/'selection.json');pairs=sfm.read(output/'fresh-pairs.json')
    verified={(v['a'],v['b']):v for v in sfm.read(output/'verification.json')}
    accepted=[p for p in pairs if (p['a'],p['b']) in verified and verified[(p['a'],p['b'])]['inliers']>=20]
    loops=[p for p in accepted if p['a'] in keys and p['b'] in keys and 'temporal_1_to_4' not in p['reasons']]
    summaries=[]
    for report in run['components']:
        c=sfm.read(report['path']);ckeys={v['content_key'] for v in c['cameras']}
        summaries.append(dict(path=report['path'],registered=len(ckeys),nodes=report['nodes'],
            reference_registered=opening.REFERENCE in ckeys,
            prior_matches=sum(s['cache']['content_key'] in ckeys for s in manifest['samples']),
            metrics=c['metrics']))
    depth=sfm.read(output/'depth-calibration.json') if (output/'depth-calibration.json').exists() else None
    sfm.dump(output/'audit.json',dict(components=summaries,all_four_nodes_one_component=any(len(c['nodes'])==4 for c in summaries),
        largest_registered_loop_edges=len(loops),loop_edges=loops,
        temporal_chains={clip:dict(selected=len(chain),registered_largest=sum(k in keys for k in chain)) for clip,chain in selection['chains'].items()},
        accepted_fresh_calibrated_edges=len(accepted),
        depth_quality=pooled_quality(depth['frames']) if depth and depth['frames'] else None,
        depth_split='Global deterministic point IDs; model and parameters selected using FIT ONLY; test not independent GT because SfM used all keypoints',
        source_hashes_verified=True,raw24_native_pixel_hashes_verified=True,
        artifact_hashes={str(p):sfm.sha(p) for p in (output/'predictions.npz',output/'largest-component.json',output/'combined-job.json') if p.exists()},
        no_mesh_or_render_improvement_claim=True))


def main():
    started=time.monotonic();cv2.setNumThreads(2)
    output=sfm.BASE/('opening-zone-bridges-'+time.strftime('%Y%m%dT%H%M%SZ',time.gmtime())+'-'+uuid.uuid4().hex[:8])
    output.mkdir();(output/'images').mkdir();(output/'features').mkdir();print('OUTPUT',output,flush=True)
    manifest=sfm.read(PRIOR/'zone-scope.json');catalog=sfm.read(sfm.CATALOG)
    source_hashes={str(p):sfm.sha(p) for p in (PRIOR/'predictions.npz',PRIOR/'zone-scope.json',PRIOR/'run.json',sfm.CATALOG)}
    videos={h:v for v in manifest['videos'] for h in v['resourceHashes']}
    catalogs={h:v for v in catalog['videos'] for h in v['resourceHashes'] if h in videos}
    cached={s['rgb_sha256']:s for v in manifest['videos'] for s in v['samples']}
    records={};pixels={};chains={};rejections=[]
    def add(rgb,clip,frame,sample=None):
        rgbsha=opening.hashlib.sha256(rgb.tobytes()).hexdigest();cache=cached.get(rgbsha)
        if cache:source_hashes[cache['path']]=cache['png_sha256']
        key=cache['content_key'] if cache else opening.hashlib.sha256(b'native320x240:'+rgb.tobytes()).hexdigest()
        aliases=[dict(source_id=catalogs[clip]['id'],sourceClipHash=clip,sourceVideoFrame=frame,**ref) for ref in videos[clip]['references'][clip]]
        if key in records:
            records[key]['scope_aliases'].extend(aliases);records[key]['aliases'].extend(aliases);return key
        gray=cv2.cvtColor(rgb,cv2.COLOR_RGB2GRAY);blur=float(cv2.Laplacian(gray,cv2.CV_32F).var())
        if gray.std()<12 or (rgb.max(-1)>15).mean()<.35 or blur<4:
            rejections.append(dict(clip=clip,frame=frame,reason='uniform/black/blur',laplacian_variance=blur));return None
        path=output/'images'/(key+'.png');Image.fromarray(rgb).save(path)
        records[key]=dict(content_key=key,path=str(path),png_sha256=sfm.sha(path),rgb_sha256=rgbsha,native_wh=[320,240],
            source_id=catalogs[clip]['id'],frame=frame,sourceClipHashes=[clip],scope_aliases=aliases,aliases=list(aliases),laplacian_variance=blur)
        pixels[key]=rgb;return key
    # Decode exactly eight allowed native SMKs. No extraction/indexing of other videos.
    for clip in WALKS:
        video=catalogs[clip];source=Path(video['sourcePath']);expected=video['expectedSHA256']
        sfm.check_hashes({str(source):expected});source_hashes[str(source)]=expected
        count=video['decodeMetadata'][0]['frameCount']
        mandatory=[s['sourceVideoFrame'] for s in manifest['samples'] if s['sourceClipHash']==clip]
        wanted=set(sample_frames(count,mandatory));chain=[];last=None
        process=subprocess.Popen(['ffmpeg','-v','error','-threads','2','-i',str(source),'-an','-f','rawvideo','-pix_fmt','rgb24','-threads','2','pipe:1'],stdout=subprocess.PIPE)
        frame=0
        while True:
            data=process.stdout.read(320*240*3)
            if not data:break
            if len(data)!=320*240*3:raise ValueError('Truncated native RGB frame')
            if frame in wanted:
                rgb=np.frombuffer(data,np.uint8).reshape(240,320,3).copy()
                # Keep endpoints/NN frame identities; prune only truly near-held temporal duplicates.
                if last is not None and frame not in {0,count-1,*mandatory} and opening.similarity(rgb,last)[0]>.998:
                    rejections.append(dict(clip=clip,frame=frame,reason='native SSIM temporal near duplicate'))
                else:
                    key=add(rgb,clip,frame)
                    if key:chain.append(key);last=rgb
            frame+=1
        if process.wait(timeout=10)!=0 or frame!=count:raise ValueError('Decode count mismatch')
        chains[clip]=list(dict.fromkeys(chain));print('DECODE',clip,frame,'selected',len(chains[clip]),flush=True)
    # Include all exact new24 priors; fill remaining anchor slots with held/turn endpoints.
    anchors=[]
    for sample in manifest['samples']:
        rgb=sfm.verify_image(sample['cache']);key=add(rgb,sample['sourceClipHash'],sample['sourceVideoFrame'],sample)
        if key and key not in anchors:anchors.append(key)
    pool=[]
    for clip,v in videos.items():
        if clip in WALKS:continue
        for s in v['samples'][:1]:
            if any(r['field']=='fileHash' for r in v['references'][clip]):pool.insert(0,(clip,s))
            else:pool.append((clip,s))
    for clip,s in pool:
        if len(anchors)>=40 or len(records)>=200:break
        rgb=sfm.verify_image(s)
        if any(opening.similarity(rgb,pixels[k])[0]>.995 for k in anchors):continue
        key=add(rgb,clip,s['frame'])
        if key and key not in anchors:anchors.append(key)
    if len(records)>200:raise ValueError('Native image cap exceeded')
    sift=cv2.SIFT_create(nfeatures=1200,contrastThreshold=.025);features={};appearance={}
    for key,row in records.items():
        gray=cv2.cvtColor(pixels[key],cv2.COLOR_RGB2GRAY);kp,d=sift.detectAndCompute(gray,None)
        xy=np.array([p.pt for p in kp],np.float32).reshape(-1,2);d=d if d is not None else np.empty((0,128),np.float32)
        feature=output/'features'/(key+'.npz');np.savez_compressed(feature,xy=xy,descriptors=d)
        row.update(feature_path=str(feature),feature_sha256=sfm.sha(feature));features[key]=(xy,d)
        appearance[key]=cv2.resize(pixels[key],(16,12)).astype(float).ravel()/255
    pairs,reasons=pairs_for(records,chains,anchors,appearance)
    # Cached graph provides only EXTRA local pair proposals, never imported geometry.
    for r in sfm.rows(sfm.OVERLAP/'pair-results.jsonl'):
        if r.get('status')=='accepted_geometric_2d' and r['a'] in records and r['b'] in records:
            pair=tuple(sorted((r['a'],r['b'])))
            if pair not in reasons and len(pairs)<4000:pairs.append(pair)
            reasons[pair].add('cached_neighbor_fresh_rematch')
    bf=cv2.BFMatcher(cv2.NORM_L2);edges=[];pair_report=[];matching_start=time.monotonic()
    for a,b in pairs:
        if time.monotonic()-matching_start>100:raise RuntimeError('Fresh matching budget exceeded')
        da,db=features[a][1],features[b][1]
        if min(len(da),len(db))<2:continue
        forward=bf.knnMatch(da,db,k=2);backward=bf.knnMatch(db,da,k=2)
        reverse={m.queryIdx:m.trainIdx for m,n in backward if m.distance<.8*n.distance}
        matches=[[m.queryIdx,m.trainIdx] for m,n in forward if m.distance<.8*n.distance and reverse.get(m.trainIdx)==m.queryIdx]
        pair_report.append(dict(a=a,b=b,matches=len(matches),reasons=sorted(reasons[(a,b)])))
        if len(matches)>=20:edges.append(dict(a=a,b=b,matches=matches))
    print('FRESH_MATCH',len(records),len(pairs),len(edges),'seconds',time.monotonic()-matching_start,flush=True)
    with np.load(PRIOR/'predictions.npz',allow_pickle=False) as z:
        h,w=z['rgb'].shape[1:3];native=[];proof=[]
        for i,s in enumerate(manifest['samples']):
            key=s['cache']['content_key']
            if key in features and len(features[key][0])>=100:
                K=sfm.native_K(z['intrinsics'][i],[320,240],[w,h]);native.append(K);proof.append(dict(index=i,content_key=key,K_native=K.tolist()))
        K=np.median(native,axis=0)
    calibration=dict(kind='model-inferred native shared PINHOLE, NOT known FOV',cameras={'320x240':dict(native_wh=[320,240],K=K.tolist())},proof=[],local24_proof=proof)
    job=dict(id='opening-dense-walks',list_id='+'.join(opening.LISTS),version_label='Module2300:initial-normal:densewalks',state=manifest['state'],
        modules=['module2300'],images=list(records.values()),edges=edges,source_ids=sorted({r['source_id'] for r in records.values()}),cap_deferred=[],feature_missing=[])
    sfm.dump(output/'combined-job.json',job);sfm.dump(output/'selection.json',dict(chains=chains,anchors=anchors,rejected=rejections,authorized_walks=WALKS))
    sfm.dump(output/'fresh-pairs.json',pair_report);sfm.dump(output/'calibration.json',calibration)
    sfm.check_hashes(source_hashes);verification=sfm.import_database(output/'features.db',job,calibration);sfm.dump(output/'verification.json',verification)
    opts=sfm.mapping_options(75);opts.mapper.init_min_tri_angle=4.;opts.mapper.abs_pose_min_num_inliers=15;opts.mapper.abs_pose_max_error=2.;opts.mapper.filter_max_reproj_error=2.
    mapping_start=time.monotonic();models=sfm.pycolmap.incremental_mapping(output/'features.db',output/'images',output/'models',options=opts)
    allcomponents=[]
    for index,rec in models.items():
        c=sfm.export_component(rec,job,'opening-dense-walks:'+str(index));path=output/f'component-{index}.json';sfm.dump(path,c)
        nodes=sorted({a['listId'] for cam in c['cameras'] for a in cam['provenance']['scope_aliases']})
        allcomponents.append(dict(path=str(path),nodes=nodes,registered=len(c['cameras']),status=c['status'],metrics=c['metrics']))
    largest=max(allcomponents,key=lambda c:c['registered'],default=None);indices=[];reports=[];matched=0;accepted=False
    if largest:
        component=sfm.read(largest['path']);sfm.dump(output/'largest-component.json',component)
        keys={c['content_key'] for c in component['cameras']};matched=sum(s['cache']['content_key'] in keys for s in manifest['samples'])
        accepted=largest['status']=='camera_foundation' and len(largest['nodes'])>=3 and opening.REFERENCE in keys
        if accepted and matched>=4:indices,reports=opening.depth_candidate(component,PRIOR,manifest,output)
        ranked=sorted(component['cameras'],key=lambda c:(c['content_key']!=opening.REFERENCE,-sum(o['content_key']==c['content_key'] for p in component['points'] for o in p['observations'])))
        recommended=[];byclip=Counter()
        for c in ranked:
            alias=c['provenance']['scope_aliases'][0];clip=alias['sourceClipHash']
            if byclip[clip]>=4:continue
            recommended.append(c);byclip[clip]+=1
            if len(recommended)==24:break
        sfm.dump(output/'recommended-registered24.json',dict(cameras=recommended,accepted_component=accepted,not_a_new_inference=True))
    sfm.check_hashes(source_hashes)
    for row in records.values():sfm.verify_image(row)
    summary=dict(status='hybrid_candidate_unvalidated' if indices else 'camera_foundation_only' if accepted else 'failed_zone_connectivity',
        source_kind='learneddepth+featureSfMcameras' if indices else 'freshNativeFeatureSfMcameras',output=str(output),source_prior=str(PRIOR),
        registered=largest['registered'] if largest else 0,selected=len(records),registered_nodes=largest['nodes'] if largest else [],
        reference_registered=opening.REFERENCE in keys if largest else False,matched_raw_prior_count=matched,calibrated_depth_count=len(indices),
        samples=[manifest['samples'][i] for i in indices],resolution=dict(native_wh=[320,240],processed_wh=[w,h]),
        components=allcomponents,source_hashes=source_hashes,source_hashes_unchanged=True,source_pixels_verified=True,
        native_wh=[320,240],decoded_clips=WALKS,fresh_pairs=len(pairs),fresh_match_edges=len(edges),calibrated_edges=len(verification),
        matching_seconds=mapping_start-matching_start,mapping_and_export_seconds=time.monotonic()-mapping_start,elapsed_seconds=time.monotonic()-started,
        options=str(opts),gpu_calls=0,units='arbitrary SfM scale; fixed inferred K; training consistency NOT GT',
        caveat='No forced root joining; no pure-rotation assumptions; no mesh/render validation. All input artifacts immutable.')
    sfm.dump(output/'run.json',summary);audit_result(output)
    print('RESULT',{k:summary[k] for k in ('status','registered','selected','registered_nodes','reference_registered','matched_raw_prior_count','calibrated_depth_count')},flush=True)


if __name__=='__main__':main()

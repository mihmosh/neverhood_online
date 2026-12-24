#!/usr/bin/env python3
"""Estimate a square-pixel focal prior from verified local turning homographies."""
import os
for name in ('OMP_NUM_THREADS','OPENBLAS_NUM_THREADS','MKL_NUM_THREADS'):
    os.environ[name]='2'
import argparse
import hashlib
import json
from pathlib import Path
import time

import cv2
import numpy as np
from scipy.optimize import minimize_scalar

ROOT=Path(__file__).resolve().parents[1]
WORLD=ROOT/'data/world-reconstruction'


def rotation_fit(H,xy_a,xy_b,wh):
    width,height=wh
    if abs(np.linalg.det(H))<1e-14:
        return dict(accepted=False,reason='singular_homography')
    H=H/np.cbrt(np.linalg.det(H))
    def matrix(log_f):
        f=np.exp(log_f)
        K=np.array([[f,0,width/2],[0,f,height/2],[0,0,1.]])
        return K,np.linalg.inv(K)@H@K
    def objective(log_f):
        _,M=matrix(log_f)
        singular=np.linalg.svd(M,compute_uv=False)
        logs=np.log(singular)
        return float(np.sum((logs-logs.mean())**2))
    lower,upper=np.log(width*.25),np.log(width*5.)
    result=minimize_scalar(objective,bounds=(lower,upper),method='bounded',options={'xatol':1e-9})
    K,M=matrix(result.x)
    u,_,vt=np.linalg.svd(M)
    R=u@vt
    angle=float(np.rad2deg(np.arccos(np.clip((np.trace(R)-1)/2,-1,1))))
    rigid=K@R@np.linalg.inv(K)
    points=np.column_stack((xy_a,np.ones(len(xy_a))))@rigid.T
    projected=points[:,:2]/points[:,2:]
    errors=np.linalg.norm(projected-xy_b,axis=1)
    residual=float(np.sqrt(result.fun))
    interior=min(result.x-lower,upper-result.x)>.05
    accepted=bool(interior and angle>=3 and residual<.04 and np.median(errors)<2.)
    return dict(accepted=accepted,focal_native=float(np.exp(result.x)),rotation_degrees=angle,
                rotation_model_residual=residual,rigid_reprojection_median=float(np.median(errors)),
                rigid_reprojection_p90=float(np.percentile(errors,90)),focal_interior=bool(interior),
                rotation=R.tolist(),reason=None if accepted else 'rotation_only_camera_model_not_supported')


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--scope',type=Path,default=WORLD/'opening-zone-20261024T135634Z-50bdb881/zone-scope.json')
    parser.add_argument('--features',type=Path,default=WORLD/'game-overlap-20261024T113000Z-a81d4e62/features')
    args=parser.parse_args()
    scope=json.loads(args.scope.read_text())
    if set(scope['allowedListIds'])!={'004b67b8','004b67e8','004b6878','004b68a8'}:
        raise ValueError('Only the opening courtyard zone is allowed')
    cv2.setNumThreads(2);cv2.setRNGSeed(2300)
    cache={};results=[]
    def features(sample):
        key=sample['content_key']
        if key not in cache:
            path=args.features/(key+'.npz')
            with np.load(path,allow_pickle=False) as data:
                cache[key]=(data['xy'],data['descriptors'])
        return cache[key]
    matcher=cv2.BFMatcher(cv2.NORM_L2)
    for video in scope['videos']:
        turns=[h for h,refs in video['references'].items() if any(r['field'] in ('left','right') for r in refs)]
        if not turns:continue
        samples=sorted(video['samples'],key=lambda s:s['frame'])
        for first,second in zip(samples,samples[1:]):
            row=dict(clips=turns,frames=[first['frame'],second['frame']],
                     images=[first['content_key'],second['content_key']],accepted=False)
            try:
                xa,da=features(first);xb,db=features(second)
            except OSError:
                results.append(dict(row,reason='uncached_features'));continue
            if len(da)<30 or len(db)<30:
                results.append(dict(row,reason='insufficient_features'));continue
            good=[m for m,n in matcher.knnMatch(da,db,k=2) if m.distance<.75*n.distance]
            if len(good)<30:
                results.append(dict(row,reason='insufficient_matches'));continue
            a=np.array([xa[m.queryIdx] for m in good],float)
            b=np.array([xb[m.trainIdx] for m in good],float)
            H,mask=cv2.findHomography(a,b,cv2.USAC_MAGSAC,1.5)
            if H is None:
                results.append(dict(row,reason='no_homography'));continue
            ids=np.flatnonzero(mask.ravel())
            row.update(matches=len(good),inliers=len(ids),inlier_ratio=len(ids)/len(good))
            if len(ids)<30 or len(ids)/len(good)<.6:
                results.append(dict(row,reason='insufficient_homography_support'));continue
            row.update(rotation_fit(H,a[ids],b[ids],first['native_wh']))
            results.append(row)
    accepted=[r for r in results if r['accepted']]
    focals=[r['focal_native'] for r in accepted]
    summary=dict(verified_turn_pairs=len(results),accepted_rotation_pairs=len(accepted),
                 focal_native_median=float(np.median(focals)) if focals else None,
                 focal_native_p10=float(np.percentile(focals,10)) if focals else None,
                 focal_native_p90=float(np.percentile(focals,90)) if focals else None,
                 accepted_clips=sorted({h for r in accepted for h in r['clips']}))
    output=WORLD/('opening-turn-calibration-'+time.strftime('%Y%m%dT%H%M%SZ',time.gmtime()))
    output.mkdir()
    report=dict(summary=summary,pairs=results,scope_sha256=hashlib.sha256(args.scope.read_bytes()).hexdigest(),
                assumptions='Turning clips approximately share an optical center; fixed square pixels and centered principal point. Prior only, not known camera calibration. Pairs failing the rotation model are retained as failures.')
    (output/'report.json').write_text(json.dumps(report,indent=2,allow_nan=False)+'\n')
    print(json.dumps(dict(output=str(output),**summary),indent=2))


if __name__=='__main__':main()

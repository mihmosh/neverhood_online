#!/usr/bin/env python3
"""Audit raw point-map consistency separately from pinhole camera approximations."""
import argparse
import hashlib
import json
from pathlib import Path
import time

import numpy as np

ROOT=Path(__file__).resolve().parents[1]
WORLD=ROOT/'data/world-reconstruction'
LISTS={'004b67b8','004b67e8','004b6878','004b68a8'}


def stats(values):
    values=np.asarray(values,dtype=float)
    values=values[np.isfinite(values)]
    if not len(values):
        return dict(n=0,median=None,p90=None,rmse=None)
    return dict(n=len(values),median=float(np.median(values)),p90=float(np.percentile(values,90)),
                rmse=float(np.sqrt(np.mean(values**2))))


def sample(field,xy):
    xy=np.asarray(xy,dtype=float)
    h,w=field.shape[:2]
    x=np.clip(xy[:,0],0,w-1.000001);y=np.clip(xy[:,1],0,h-1.000001)
    x0=x.astype(int);y0=y.astype(int)
    dx=(x-x0).reshape((-1,)+(1,)*(field.ndim-2))
    dy=(y-y0).reshape((-1,)+(1,)*(field.ndim-2))
    return ((1-dy)*((1-dx)*field[y0,x0]+dx*field[y0,x0+1])+
            dy*((1-dx)*field[y0+1,x0]+dx*field[y0+1,x0+1]))


def project(points,K,pose):
    inverse=np.linalg.inv(pose)
    local=points@inverse[:3,:3].T+inverse[:3,3]
    pixels=local@K.T
    xy=pixels[:,:2]/np.where(abs(pixels[:,2:])>1e-10,pixels[:,2:],np.nan)
    return xy,local[:,2]


def compare_pair(arrays,a,b,xa,xb):
    deptha=sample(arrays['depth_z'][a],xa).reshape(-1)
    depthb=sample(arrays['depth_z'][b],xb).reshape(-1)
    ca,cb=arrays['camera_poses'][a],arrays['camera_poses'][b]
    Ka,Kb=arrays['intrinsics'][a],arrays['intrinsics'][b]
    raw_a=sample(arrays['pts3d'][a],xa)
    raw_b=sample(arrays['pts3d'][b],xb)
    local_a=np.column_stack((xa,np.ones(len(xa))))@np.linalg.inv(Ka).T*deptha[:,None]
    local_b=np.column_stack((xb,np.ones(len(xb))))@np.linalg.inv(Kb).T*depthb[:,None]
    pin_a=local_a@ca[:3,:3].T+ca[:3,3]
    pin_b=local_b@cb[:3,:3].T+cb[:3,3]
    selfa,_=project(raw_a,Ka,ca);selfb,_=project(raw_b,Kb,cb)
    crossraw,zraw=project(raw_a,Kb,cb)
    crosspin,zpin=project(pin_a,Kb,cb)
    denominator=np.maximum((deptha+depthb)/2,1e-8)
    return dict(self_pinhole_px=np.r_[np.linalg.norm(selfa-xa,axis=1),np.linalg.norm(selfb-xb,axis=1)],
                raw_cross_px=np.linalg.norm(crossraw-xb,axis=1),
                pinhole_cross_px=np.linalg.norm(crosspin-xb,axis=1),
                raw_point_relative=np.linalg.norm(raw_a-raw_b,axis=1)/denominator,
                pinhole_point_relative=np.linalg.norm(pin_a-pin_b,axis=1)/denominator,
                behind_target=(zraw<=0)|(zpin<=0))


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--run',type=Path,default=WORLD/'opening-zone-20261024T135634Z-50bdb881')
    parser.add_argument('--overlap',type=Path,default=WORLD/'game-overlap-20261024T113000Z-a81d4e62')
    args=parser.parse_args()
    manifest=json.loads((args.run/'zone-scope.json').read_text())
    if set(manifest['allowedListIds'])!=LISTS:
        raise ValueError('This audit is restricted to the initial outdoor zone')
    rows=manifest['samples']
    bykey={s['cache']['content_key']:i for i,s in enumerate(rows)}
    with np.load(args.run/'predictions.npz',allow_pickle=False) as archive:
        arrays={key:archive[key] for key in ('depth_z','camera_poses','intrinsics','pts3d')}
    _,h,w,_=arrays['depth_z'].shape
    scale=np.array([w/320,h/240])
    summaries=[];allvalues={};edges=[]
    with (args.overlap/'pair-results.jsonl').open() as stream:
        for line in stream:
            pair=json.loads(line)
            if pair.get('status')!='accepted_geometric_2d' or pair['a'] not in bykey or pair['b'] not in bykey:
                continue
            models=[v for v in pair['models'].values() if v.get('fit_status')=='accepted_2d']
            if not models:
                continue
            model=max(models,key=lambda v:v['inliers'])
            ids=model['inlier_indices']
            xa=(np.asarray(pair['xy_a'])[ids]+.5)*scale-.5
            xb=(np.asarray(pair['xy_b'])[ids]+.5)*scale-.5
            a,b=bykey[pair['a']],bykey[pair['b']]
            values=compare_pair(arrays,a,b,xa,xb)
            for key,value in values.items():
                if key!='behind_target':
                    allvalues.setdefault(key,[]).extend(value.tolist())
            summaries.append(dict(a=rows[a]['sourceFrame'],b=rows[b]['sourceFrame'],matches=len(ids),
                                  metrics={key:stats(value) for key,value in values.items() if key!='behind_target'},
                                  behind_target=int(values['behind_target'].sum())))
            edges.append((a,b))
    neighbors={i:set() for i in range(len(rows))}
    for a,b in edges:
        neighbors[a].add(b);neighbors[b].add(a)
    unvisited=set(neighbors);components=[]
    while unvisited:
        pending=[min(unvisited)];component=[]
        while pending:
            i=pending.pop()
            if i not in unvisited:continue
            unvisited.remove(i);component.append(rows[i]['sourceFrame']);pending.extend(neighbors[i])
        components.append(component)
    report=dict(scope=manifest['scope'],selected_images=len(rows),verified_pairs=len(summaries),
                selected_overlap_components=components,
                pooled={key:stats(value) for key,value in allvalues.items()},pairs=summaries,
                limitations='Cached verified 2D matches may contain outliers. Errors are model consistency diagnostics, not ground truth accuracy. Raw and pinhole point maps are evaluated separately.',
                input_sha256={name:hashlib.sha256((args.run/name).read_bytes()).hexdigest() for name in ('predictions.npz','zone-scope.json')})
    output=WORLD/('opening-consistency-'+time.strftime('%Y%m%dT%H%M%SZ',time.gmtime()))
    output.mkdir()
    (output/'audit.json').write_text(json.dumps(report,indent=2,allow_nan=False)+'\n')
    print(json.dumps(dict(output=str(output),selected_images=len(rows),verified_pairs=len(summaries),
                          components=[len(c) for c in components],pooled=report['pooled']),indent=2))


if __name__=='__main__':
    main()

#!/usr/bin/env python3
"""Align overlapping neural reconstructions; preserve rejected components separately."""
import os
for key in ('OMP_NUM_THREADS', 'OPENBLAS_NUM_THREADS', 'MKL_NUM_THREADS'):
    os.environ[key] = '2'

import argparse
import hashlib
import json
from pathlib import Path
import time
import uuid

import numpy as np


def sha256(path):
    digest = hashlib.sha256()
    with Path(path).open('rb') as stream:
        for block in iter(lambda: stream.read(8*1024*1024), b''):
            digest.update(block)
    return digest.hexdigest()


def similarity(source, target):
    """Least-squares positive-scale similarity, never a reflection."""
    source, target = np.asarray(source, float), np.asarray(target, float)
    a, b = source.mean(0), target.mean(0)
    x, y = source-a, target-b
    variance = np.mean(np.sum(x*x, axis=1))
    if variance < 1e-12 or np.linalg.matrix_rank(x) < 2:
        raise ValueError('Degenerate shared geometry')
    u, singular, vt = np.linalg.svd(y.T@x/len(x))
    signs = np.ones(3)
    signs[-1] = np.sign(np.linalg.det(u@vt))
    rotation = (u*signs)@vt
    scale = float(singular@signs/variance)
    if scale <= 0:
        raise ValueError('Invalid similarity scale')
    return scale, rotation, b-scale*rotation@a


def transform(points, alignment):
    scale, rotation, translation = alignment
    return scale*np.asarray(points)@rotation.T+translation


def anchor_points(arrays, indices, stride=12):
    _, h, w, _ = arrays['depth_z'].shape
    yy, xx = np.mgrid[4:h-4:stride, 4:w-4:stride]
    pixels = np.stack((xx, yy, np.ones_like(xx)), -1).reshape(-1,3)
    points = []
    for i in indices:
        rays = pixels@np.linalg.inv(arrays['intrinsics'][i]).T
        local = rays*arrays['depth_z'][i,yy,xx,0].reshape(-1,1)
        pose = arrays['camera_poses'][i]
        points.append(local@pose[:3,:3].T+pose[:3,3])
    return np.vstack(points)


def robust_alignment(source, target):
    valid = np.isfinite(source).all(1)&np.isfinite(target).all(1)
    source, target = source[valid], target[valid]
    if len(source) < 30:
        raise ValueError('Insufficient overlapping anchor samples')
    test = np.arange(len(source))%5 == 0
    x,y = source[~test],target[~test]
    spread = float(np.median(np.linalg.norm(y-np.median(y,axis=0),axis=1)))
    threshold = max(spread*.08,1e-6)
    rng = np.random.default_rng(20261024)
    best = None
    for _ in range(200):
        indices = rng.choice(len(x),3,replace=False)
        try:
            candidate = similarity(x[indices], y[indices])
        except ValueError:
            continue
        if best is None:
            candidate = similarity(x,y)
        errors = np.linalg.norm(transform(x,candidate)-y,axis=1)
        score = (int((errors<threshold).sum()),-float(np.median(errors)))
        if best is None or score>best[0]:
            best=(score,candidate)
    if best is None:
        raise ValueError('Degenerate shared geometry')
    alignment = best[1]
    for _ in range(8):
        errors = np.linalg.norm(transform(x,alignment)-y,axis=1)
        selected = errors<threshold
        if selected.sum()<6:
            raise ValueError('No stable shared geometry alignment')
        alignment = similarity(x[selected],y[selected])
    error = np.linalg.norm(transform(source,alignment)-target,axis=1)
    train_fraction = float(np.mean(error[~test]<threshold))
    p50,p90 = np.percentile(error[test]/max(spread,1e-9),[50,90])
    report = dict(shared_samples=len(source),fit_samples=int((~test).sum()),test_samples=int(test.sum()),
                  reference_spread=spread,fit_threshold=threshold,fit_inlier_fraction=train_fraction,
                  test_relative_median=float(p50),test_relative_p90=float(p90),
                  accepted=bool(train_fraction>=.6 and p50<=.08 and p90<=.25),
                  scale=alignment[0],rotation=alignment[1].tolist(),translation=alignment[2].tolist(),
                  caveat='Agreement between neural predictions, not independent geometry ground truth')
    return alignment,report


def apply_alignment(arrays, alignment):
    scale,rotation,translation = alignment
    result = {k:v.copy() for k,v in arrays.items()}
    result['camera_poses'] = arrays['camera_poses'].astype(float).copy()
    result['camera_poses'][:,:3,:3] = rotation@arrays['camera_poses'][:,:3,:3]
    result['camera_poses'][:,:3,3] = transform(arrays['camera_poses'][:,:3,3],alignment)
    for key in ('depth_z','pts3d_cam'):
        result[key] = arrays[key]*scale
    result['pts3d'] = transform(arrays['pts3d'],alignment)
    return result


def shared_camera_diagnostics(reference, source, shared, alignment):
    first=np.array([i for i,_ in shared])
    second=np.array([j for _,j in shared])
    centers=reference['camera_poses'][first,:3,3]
    transformed=transform(source['camera_poses'][second,:3,3],alignment)
    diameter=float(np.linalg.norm(centers[:,None]-centers[None],axis=-1).max())
    distances=np.linalg.norm(transformed-centers,axis=1)
    rotations=alignment[1]@source['camera_poses'][second,:3,:3]
    relative=np.swapaxes(reference['camera_poses'][first,:3,:3],1,2)@rotations
    angles=np.rad2deg(np.arccos(np.clip((np.trace(relative,axis1=1,axis2=2)-1)/2,-1,1)))
    return dict(reference_trajectory_diameter=diameter,
                center_error_relative_median=float(np.median(distances)/max(diameter,1e-9)),
                center_error_relative_max=float(distances.max()/max(diameter,1e-9)),
                rotation_error_degrees_median=float(np.median(angles)),rotation_error_degrees_max=float(angles.max()),
                caveat='Comparison of shared predicted cameras, not known camera poses')


def cameras_consistent(diagnostic):
    return diagnostic['center_error_relative_median']<=.1 and diagnostic['rotation_error_degrees_median']<=2.


def voxel_fuse(points, colors, size):
    finite=np.isfinite(points).all(1)
    points,colors=points[finite],colors[finite]
    _,inverse,counts=np.unique(np.floor(points/size).astype(np.int64),axis=0,return_inverse=True,return_counts=True)
    centers=np.column_stack([np.bincount(inverse,weights=points[:,i])/counts for i in range(3)])
    rgb=np.column_stack([np.bincount(inverse,weights=colors[:,i])/counts for i in range(3)])
    return centers,np.clip(np.rint(rgb),0,255).astype(np.uint8),counts


def load(directory):
    report=json.loads((directory/'run.json').read_text())
    if report['status']!='completed':
        raise ValueError('Incomplete input reconstruction')
    expected=report['artifacts']['predictions.npz']['sha256']
    if sha256(directory/'predictions.npz')!=expected:
        raise ValueError('Prediction hash mismatch')
    with np.load(directory/'predictions.npz',allow_pickle=False) as archive:
        arrays={key:archive[key] for key in archive.files}
    return report,arrays


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--runs',type=Path,nargs='+',required=True)
    parser.add_argument('--voxel-relative',type=float,default=.002)
    parser.add_argument('--output',type=Path,help='New output directory; must not already exist')
    args=parser.parse_args()
    if not 0<args.voxel_relative<.1:
        parser.error('Voxel relative size must be positive and below .1')
    runs=[p.resolve() for p in args.runs]
    base,arrays=load(runs[0])
    samples=list(base['samples'])
    keys=set(arrays)
    accepted=[str(runs[0])]
    alignments=[]
    next_id=max(100000,int(arrays['source_frames'].max())+1)
    for path in runs[1:]:
        metadata,other=load(path)
        if metadata['resolution']['processed_wh']!=base['resolution']['processed_wh'] or set(other)!=keys:
            raise ValueError('Input shapes or prediction schemas differ')
        current={s['sha256']:i for i,s in enumerate(samples)}
        shared=[(current[s['sha256']],i) for i,s in enumerate(metadata['samples']) if s['sha256'] in current]
        if len(shared)<2:
            alignments.append(dict(run=str(path),accepted=False,reason='Fewer than two exact shared anchor images'))
            continue
        try:
            alignment,diagnostic=robust_alignment(anchor_points(other,[j for _,j in shared]),
                                                   anchor_points(arrays,[i for i,_ in shared]))
        except ValueError as error:
            alignments.append(dict(run=str(path),accepted=False,reason=str(error)))
            continue
        diagnostic.update(run=str(path),shared_images=len(shared))
        diagnostic['shared_cameras']=shared_camera_diagnostics(arrays,other,shared,alignment)
        diagnostic['point_alignment_accepted']=diagnostic['accepted']
        if not cameras_consistent(diagnostic['shared_cameras']):
            diagnostic['accepted']=False
            diagnostic['reason']='Shared camera drift requires image-correspondence refinement'
        diagnostic['camera_tolerances']=dict(median_center_fraction_of_trajectory=.1,median_rotation_degrees=2.)
        alignments.append(diagnostic)
        if not diagnostic['accepted']:
            continue
        aligned=apply_alignment(other,alignment)
        additions=[]
        for i,sample in enumerate(metadata['samples']):
            if sample['sha256'] in current:
                continue
            sample=dict(sample)
            sample['input_sourceFrame']=sample['sourceFrame']
            sample['sourceFrame']=next_id
            aligned['source_frames'][i]=next_id
            next_id+=1
            additions.append(i)
            samples.append(sample)
            current[sample['sha256']]=len(samples)-1
        for key in keys:
            arrays[key]=np.concatenate((arrays[key],aligned[key][additions]),axis=0)
        accepted.append(str(path))
    root=Path(__file__).resolve().parents[1]/'data/world-reconstruction'
    output=args.output or root/('merged-world-'+time.strftime('%Y%m%dT%H%M%SZ',time.gmtime())+'-'+uuid.uuid4().hex[:8])
    output.mkdir(mode=0o700)
    np.savez_compressed(output/'predictions.npz',**arrays)
    size=float(np.median(arrays['depth_z']))*args.voxel_relative
    positions,colors,counts=voxel_fuse(arrays['pts3d'].reshape(-1,3),arrays['rgb'].reshape(-1,3),size)
    np.savez_compressed(output/'world.npz',positions=positions,colors=colors,support_count=counts,
                        camera_poses=arrays['camera_poses'],intrinsics=arrays['intrinsics'],source_frames=arrays['source_frames'])
    (output/'alignment.json').write_text(json.dumps(alignments,indent=2,allow_nan=False)+'\n')
    report=dict(status='completed',mode='train',source_kind='Shared-anchor Sim3 alignment and voxel fusion',
                input_pilot=base.get('input_pilot',str(Path(__file__).resolve().parents[1]/'data/locations/mushroom-approach/020c1001')),
                samples=samples,heldout=base['heldout'],resolution=base['resolution'],accepted_runs=accepted,
                alignments=alignments,voxel_size=size,fused_points=len(positions),source_views=len(samples),
                script_sha256=sha256(Path(__file__)),
                input_hashes={str(p/'predictions.npz'):sha256(p/'predictions.npz') for p in runs},
                limitations='Only accepted connected components merged. Neural overlap agreement is not physical calibration; arbitrary scale. Voxel fusion is an export, not a watertight surface.',
                artifacts={p.name:dict(sha256=sha256(p),bytes=p.stat().st_size) for p in output.iterdir()})
    (output/'run.json').write_text(json.dumps(report,indent=2,allow_nan=False)+'\n')
    evaluation_path=runs[0]/'heldout-evaluation.json'
    if evaluation_path.exists():
        evaluation=json.loads(evaluation_path.read_text())
        evaluation['input_run_sha256']=sha256(output/'run.json')
        evaluation['input_run']=str(output)
        evaluation['reused_from']=str(evaluation_path)
        evaluation['method']='Reused reference-run heldout localization; added components do not refit these cameras. '+evaluation['method']
        (output/'heldout-evaluation.json').write_text(json.dumps(evaluation,indent=2,allow_nan=False)+'\n')
    print(json.dumps(dict(output=str(output),accepted_runs=accepted,views=len(samples),fused_points=len(positions),alignments=alignments),indent=2))


if __name__=='__main__':
    main()

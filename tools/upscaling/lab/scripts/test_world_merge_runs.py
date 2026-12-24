import unittest
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile

import numpy as np

from world_merge_runs import apply_alignment, cameras_consistent, robust_alignment, similarity, transform, voxel_fuse


class MergeTests(unittest.TestCase):
    def test_shared_camera_drift_cannot_be_hidden_by_point_alignment(self):
        self.assertTrue(cameras_consistent(dict(center_error_relative_median=.045,rotation_error_degrees_median=.7)))
        self.assertFalse(cameras_consistent(dict(center_error_relative_median=.194,rotation_error_degrees_median=2.1)))
        self.assertFalse(cameras_consistent(dict(center_error_relative_median=.01,rotation_error_degrees_median=3.)))

    @unittest.skipUnless(os.environ.get('MERGED_WORLD_RUN'),'Set MERGED_WORLD_RUN to audit a real stitched world')
    def test_saved_world_is_one_consistent_coordinate_array(self):
        root=Path(os.environ['MERGED_WORLD_RUN'])
        report=json.loads((root/'run.json').read_text())
        self.assertGreaterEqual(len(report['accepted_runs']),2)
        with np.load(root/'predictions.npz') as predictions, np.load(root/'world.npz') as world:
            poses=predictions['camera_poses']
            self.assertEqual(len(poses),len(report['samples']))
            self.assertEqual(len(set(predictions['source_frames'].tolist())),len(poses))
            np.testing.assert_allclose(np.linalg.det(poses[:,:3,:3]),1.,atol=1e-4)
            camera_points=predictions['pts3d_cam']
            world_points=predictions['pts3d']
            depths=predictions['depth_z']
            total=0
            for i,pose in enumerate(poses):
                local=camera_points[i]
                np.testing.assert_allclose(local@pose[:3,:3].T+pose[:3,3],world_points[i],atol=1e-5,rtol=1e-5)
                np.testing.assert_allclose(local[...,2:3],depths[i],atol=1e-6)
                total+=int(np.isfinite(world_points[i]).all(-1).sum())
            self.assertEqual(int(world['support_count'].sum()),total)
            self.assertEqual(len(world['positions']),report['fused_points'])
            self.assertTrue(np.isfinite(world['positions']).all())
            np.testing.assert_array_equal(world['camera_poses'],poses)
        for path,digest in report['input_hashes'].items():
            self.assertEqual(hashlib.sha256(Path(path).read_bytes()).hexdigest(),digest)
        for name,artifact in report['artifacts'].items():
            self.assertEqual(hashlib.sha256((root/name).read_bytes()).hexdigest(),artifact['sha256'])

    def test_complete_multirun_export(self):
        with tempfile.TemporaryDirectory(dir='/tmp/kilo') as temporary:
            root=Path(temporary)
            h=w=64
            yy,xx=np.indices((h,w))
            K=np.array([[60.,0,31.5],[0,60.,31.5],[0,0,1.]])
            depth=np.repeat((3.+.01*xx+.003*yy)[None,...,None],3,axis=0)
            poses=np.repeat(np.eye(4)[None],3,axis=0)
            poses[:,0,3]=[0.,.4,.8]
            rays=np.stack((xx,yy,np.ones_like(xx)),-1)@np.linalg.inv(K).T
            local=rays[None]*depth
            points=local+poses[:,None,None,:3,3]
            arrays=dict(depth_z=depth,camera_poses=poses,intrinsics=np.repeat(K[None],3,axis=0),
                        pts3d_cam=local,pts3d=points,rgb=np.full((3,h,w,3),127,np.uint8),
                        source_frames=np.array([0,16,100000],np.int32))
            names=['a.png','b.png','extra.png']
            samples=[dict(file=name,sourceFrame=int(i),sha256=hashlib.sha256(name.encode()).hexdigest())
                     for name,i in zip(names,arrays['source_frames'])]
            angle=.2
            R=np.array([[np.cos(angle),0,-np.sin(angle)],[0,1,0],[np.sin(angle),0,np.cos(angle)]])
            s=1.7
            t=np.array([.8,-.3,1.2])
            other=apply_alignment(arrays,(1/s,R.T,-R.T@t/s))
            inputs=[]
            for label,values,n in [('base',arrays,2),('other',other,3)]:
                directory=root/label
                directory.mkdir()
                np.savez_compressed(directory/'predictions.npz',**{k:v[:n] for k,v in values.items()})
                digest=hashlib.sha256((directory/'predictions.npz').read_bytes()).hexdigest()
                metadata=dict(status='completed',mode='train',samples=samples[:n],heldout=[],
                              resolution=dict(processed_wh=[w,h],native_wh=[w,h]),
                              artifacts={'predictions.npz':{'sha256':digest}})
                (directory/'run.json').write_text(json.dumps(metadata))
                inputs.append(directory)
            output=root/'merged'
            result=subprocess.run([sys.executable,str(Path(__file__).with_name('world_merge_runs.py')),
                                   '--runs',*[str(p) for p in inputs],'--output',str(output)],capture_output=True,text=True)
            self.assertEqual(result.returncode,0,result.stdout+result.stderr)
            report=json.loads((output/'run.json').read_text())
            self.assertEqual(report['source_views'],3)
            self.assertEqual(len(report['accepted_runs']),2)
            self.assertTrue(report['alignments'][0]['accepted'])
            with np.load(output/'predictions.npz') as merged:
                np.testing.assert_allclose(merged['camera_poses'],poses,atol=1e-10)
                np.testing.assert_allclose(merged['depth_z'],depth,atol=1e-10)
                np.testing.assert_allclose(merged['pts3d'],points,atol=1e-10)
            with np.load(output/'world.npz') as fused:
                self.assertEqual(int(fused['support_count'].sum()),3*h*w)
            for path,digest in report['input_hashes'].items():
                self.assertEqual(hashlib.sha256(Path(path).read_bytes()).hexdigest(),digest)

    def test_similarity_and_robust_outliers(self):
        rng=np.random.default_rng(10)
        source=rng.normal(size=(500,3))
        angle=.4
        R=np.array([[np.cos(angle),0,-np.sin(angle)],[0,1,0],[np.sin(angle),0,np.cos(angle)]])
        true=(1.8,R,np.array([2.,-1.,3.]))
        target=transform(source,true)
        actual=similarity(source,target)
        np.testing.assert_allclose(transform(source,actual),target,atol=1e-12)
        target[::13]+=10
        fitted,report=robust_alignment(source,target)
        self.assertTrue(report['accepted'])
        np.testing.assert_allclose(transform(source[1:11],fitted),transform(source[1:11],true),atol=1e-10)

    def test_alignment_rejects_unrelated_geometry(self):
        rng=np.random.default_rng(4)
        try:
            _,report=robust_alignment(rng.normal(size=(400,3)),rng.normal(size=(400,3)))
        except ValueError:
            return
        self.assertFalse(report['accepted'])

    def test_degenerate_anchors_rejected(self):
        with self.assertRaises(ValueError):
            similarity(np.ones((4,3)),np.ones((4,3)))

    def test_camera_and_depth_transform_preserve_projection(self):
        pose=np.eye(4)[None]
        points=np.array([[[[1.,2.,5.]]]])
        arrays=dict(camera_poses=pose,pts3d=points,pts3d_cam=points,depth_z=points[...,2:])
        alignment=(2.,np.array([[0.,0.,1.],[0.,1.,0.],[-1.,0.,0.]]),np.array([3.,4.,5.]))
        result=apply_alignment(arrays,alignment)
        p=result['camera_poses'][0]
        camera=(result['pts3d'][0,0,0]-p[:3,3])@p[:3,:3]
        np.testing.assert_allclose(camera,result['pts3d_cam'][0,0,0])
        np.testing.assert_allclose(camera[:2]/camera[2],[.2,.4])

    def test_voxel_fusion_retains_support(self):
        positions,colors,support=voxel_fuse(np.array([[.1,.1,.1],[.2,.2,.2],[2.,2.,2.]]),
                                          np.array([[10,20,30],[30,40,50],[255,0,0]]),1.)
        np.testing.assert_allclose(positions,[[.15,.15,.15],[2.,2.,2.]])
        np.testing.assert_array_equal(colors,[[20,30,40],[255,0,0]])
        np.testing.assert_array_equal(support,[2,1])


if __name__=='__main__':
    unittest.main()

"""Projection, split, scope and source-immutability checks for the bounded solve."""
import os
from pathlib import Path
import tempfile
import unittest
import subprocess
import numpy as np
from PIL import Image
import world_opening_cameras as opening
import world_opening_bridges as bridges


class OpeningCameraTests(unittest.TestCase):
    def test_camera_xy_roundtrip(self):
        K=np.array([[530.,0,159.5],[0,525.,119.5],[0,0,1.]])
        A=opening.resize_matrix(np.array([320,240]),[224,168])
        np.testing.assert_allclose(opening.sfm.native_K(A@K,[320,240],[224,168]),K)
        pose=np.eye(4); pose[:3,3]=[2,-3,1]
        depth=np.full((168,224),4.)
        xyz=opening.unproject(depth,A@K,pose)
        local=(xyz-pose[:3,3])@pose[:3,:3]
        projected=local@(A@K).T
        yy,xx=np.indices(depth.shape)
        np.testing.assert_allclose(projected[...,:2]/projected[...,2:],np.stack((xx,yy),-1),atol=1e-10)

    def test_source_pixels_immutable(self):
        with tempfile.TemporaryDirectory() as folder:
            path=Path(folder)/'source.png'
            rgb=np.random.default_rng(42).integers(0,256,(240,320,3),dtype=np.uint8)
            Image.fromarray(rgb).save(path)
            before=opening.sfm.sha(path)
            row=dict(path=str(path),png_sha256=before,native_wh=[320,240],
                     rgb_sha256=opening.hashlib.sha256(rgb.tobytes()).hexdigest())
            np.testing.assert_array_equal(opening.sfm.verify_image(row),rgb)
            self.assertEqual(opening.similarity(rgb,rgb),(1.,0))
            self.assertEqual(before,opening.sfm.sha(path))

    def test_fit_does_not_use_test_targets(self):
        raw=np.linspace(1,4,60);target=2*raw;test=np.arange(60)%3==0
        a,_=opening.calibrate(raw,target,test,np.linspace(1,4,100).reshape(10,10))
        target[test]*=3
        b,_=opening.calibrate(raw,target,test,np.linspace(1,4,100).reshape(10,10))
        for x,y in zip(a,b):
            for key in ('scale','a','b'):
                if key in x:self.assertEqual(x[key],y[key])

    def test_dense_sequence_and_local_pair_bounds(self):
        frames=bridges.sample_frames(145,[37,72,143])
        self.assertEqual(frames[0],0);self.assertEqual(frames[-1],144)
        self.assertTrue({37,72,143}<=set(frames));self.assertLessEqual(len(frames),20)
        keys=[f'k{i:03d}' for i in range(200)]
        chains={str(i):keys[20*i:20*(i+1)] for i in range(8)}
        descriptors={k:np.random.default_rng(i).random(16) for i,k in enumerate(keys)}
        pairs,reasons=bridges.pairs_for(dict.fromkeys(keys),chains,keys[-40:],descriptors)
        self.assertLessEqual(len(pairs),4000)
        for chain in chains.values():
            for i,a in enumerate(chain):
                for b in chain[i+1:i+5]:self.assertIn('temporal_1_to_4',reasons[tuple(sorted((a,b)))])

    def test_actual_artifact(self):
        folder=os.environ.get('OPENING_CAMERA_RUN')
        if not folder:self.skipTest('Set OPENING_CAMERA_RUN for full artifact audit')
        output=Path(folder);run=opening.sfm.read(output/'run.json')
        opening.sfm.check_hashes(run['source_hashes'])
        prior=Path(next(p for p in run['source_hashes'] if p.endswith('predictions.npz'))).parent
        manifest=opening.sfm.read(prior/'zone-scope.json')
        interpolation=opening.sfm.read(prior/'run.json').get('resolution',{}).get('interpolation','LANCZOS')
        with np.load(prior/'predictions.npz',allow_pickle=False) as source:
            h,w=source['rgb'].shape[1:3]
            for i,sample in enumerate(manifest['samples']):
                rgb=opening.sfm.verify_image(sample['cache'])
                resized=np.asarray(Image.fromarray(rgb).resize((w,h),getattr(Image.Resampling,interpolation)))
                np.testing.assert_array_equal(resized,source['rgb'][i])
        job=opening.sfm.read(output/'combined-job.json')
        self.assertLessEqual(len(job['images']),200 if 'decoded_clips' in run else 150)
        if 'decoded_clips' in run:
            self.assertEqual(set(run['decoded_clips']),set(bridges.WALKS))
            self.assertLessEqual(run['fresh_pairs'],4000)
            catalog=opening.sfm.read(opening.sfm.CATALOG)['videos']
            for clip in bridges.WALKS:
                video=next(v for v in catalog if clip in v['resourceHashes'])
                expected={a['sourceVideoFrame']:r['rgb_sha256'] for r in job['images'] for a in r['scope_aliases'] if a['sourceClipHash']==clip}
                process=subprocess.Popen(['ffmpeg','-v','error','-threads','2','-i',video['sourcePath'],'-an','-f','rawvideo','-pix_fmt','rgb24','-threads','2','pipe:1'],stdout=subprocess.PIPE)
                frame=0;checked=set()
                while True:
                    pixels=process.stdout.read(320*240*3)
                    if not pixels:break
                    self.assertEqual(len(pixels),320*240*3)
                    if frame in expected:
                        self.assertEqual(opening.hashlib.sha256(pixels).hexdigest(),expected[frame]);checked.add(frame)
                    frame+=1
                self.assertEqual(process.wait(timeout=10),0);process.stdout.close()
                self.assertEqual(checked,set(expected))
        for image in job['images']:
            opening.sfm.verify_image(image)
            self.assertTrue(all(a['listId'] in opening.LISTS for a in image['scope_aliases']))
        for report in run['components']:
            component=opening.sfm.read(report['path'])
            cameras={c['content_key']:c for c in component['cameras']}
            if cameras:
                K=next(iter(cameras.values()))['K']
                for camera in cameras.values():np.testing.assert_array_equal(camera['K'],K)
            for point in component['points']:
                for obs in point['observations']:
                    cam=cameras[obs['content_key']];W=np.array(cam['world_to_camera'])
                    p=W[:3,:3]@point['xyz']+W[:3,3]
                    q=np.array(cam['K'])@p;q=q[:2]/q[2]
                    np.testing.assert_allclose(q,obs['projected_xy'],atol=1e-8)
                    self.assertGreater(p[2],0)
                    self.assertAlmostEqual(float(np.linalg.norm(q-obs['xy'])),obs['reprojection_px'],places=7)
        if (output/'predictions.npz').exists():
            calibration=opening.sfm.read(output/'depth-calibration.json')
            with np.load(output/'predictions.npz',allow_pickle=False) as z:
                self.assertTrue(np.isfinite(z['depth_z']).all());self.assertTrue((z['depth_z']>0).all())
                with np.load(prior/'predictions.npz',allow_pickle=False) as source:
                    indices=[r['index'] for r in calibration['frames']]
                    np.testing.assert_array_equal(z['rgb'],source['rgb'][indices])
                    np.testing.assert_array_equal(z['raw_depth_z'],source['depth_z'][indices])
                for i in range(len(z['rgb'])):
                    np.testing.assert_allclose(opening.unproject(z['depth_z'][i,...,0],z['intrinsics'][i],z['camera_poses'][i]),z['pts3d'][i],rtol=1e-6,atol=1e-5)
                    frame=calibration['frames'][i];models=frame['models']
                    chosen=int(models[1]['solver_success'] and models[1]['fit']['median_abs_relative']<.95*models[0]['fit']['median_abs_relative'] and models[1]['fit']['p90_abs_relative']<=models[0]['fit']['p90_abs_relative'])
                    self.assertEqual(frame['selected_method'],models[chosen]['method'])
                    np.testing.assert_allclose(opening.apply_model(z['raw_depth_z'][i,...,0].astype(float),models[chosen]),z['depth_z'][i,...,0],rtol=1e-6)


if __name__=='__main__':unittest.main()

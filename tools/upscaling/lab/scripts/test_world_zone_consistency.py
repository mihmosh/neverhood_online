import unittest
import numpy as np

from world_zone_consistency import compare_pair,sample


class ConsistencyTests(unittest.TestCase):
    def test_bilinear_sampling(self):
        field=np.arange(16,dtype=float).reshape(4,4)
        np.testing.assert_allclose(sample(field,np.array([[1.5,1.5]])),[7.5])

    def test_exact_translated_cameras_have_zero_geometry_error(self):
        K=np.array([[10.,0,10.],[0,10.,10.],[0,0,1.]])
        poses=np.repeat(np.eye(4)[None],2,axis=0);poses[1,0,3]=1.
        yy,xx=np.indices((24,24));local=np.stack((xx,yy,np.ones_like(xx)),-1)@np.linalg.inv(K).T*5
        arrays=dict(depth_z=np.full((2,24,24,1),5.),camera_poses=poses,intrinsics=np.repeat(K[None],2,axis=0),
                    pts3d=np.stack((local,local+np.array([1.,0,0]))))
        result=compare_pair(arrays,0,1,np.array([[14.,10.]]),np.array([[12.,10.]]))
        for key,value in result.items():
            np.testing.assert_allclose(value,0,atol=1e-12,err_msg=key)
        arrays['pts3d'][...,0]+=.2
        result=compare_pair(arrays,0,1,np.array([[14.,10.]]),np.array([[12.,10.]]))
        np.testing.assert_allclose(result['self_pinhole_px'],.4,atol=1e-12)
        np.testing.assert_allclose(result['raw_point_relative'],0,atol=1e-12)


if __name__=='__main__':
    unittest.main()

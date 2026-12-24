import unittest
import numpy as np
from world_tsdf import fuse,observed_support


class SupportTests(unittest.TestCase):
    def test_real_fusion_retains_noisy_observed_plane_without_filling_unknown_border(self):
        depths=np.stack((np.full((48,48),4.,np.float32),np.full((48,48),4.12,np.float32)))
        depths[:,:,:8]=0
        rgb=np.full((2,48,48,3),200,np.uint8)
        K=np.repeat(np.array([[50.,0,24.],[0,50.,24.],[0,0,1.]])[None],2,axis=0)
        poses=np.repeat(np.eye(4)[None],2,axis=0)
        strict=fuse(depths,rgb,K,poses,.02,5.,support_sampling='bilinear-inverse')
        vertices,_,faces,_=fuse(depths,rgb,K,poses,.02,5.,support_sampling='bilinear-inverse',support_relative=.03)
        self.assertGreater(len(faces),len(strict[2]))
        self.assertGreater(len(faces),100)
        # Support retention does not guarantee an average surface or ground truth.
        self.assertGreaterEqual(float(vertices[:,2].min()),4.-.02)
        self.assertLessEqual(float(vertices[:,2].max()),4.12+.02)
        projected_x=vertices[:,0]/vertices[:,2]*50+24
        self.assertGreaterEqual(float(projected_x.min()),8.-1e-5)

    def test_declared_relative_uncertainty_does_not_support_far_or_unknown_geometry(self):
        z=np.array([10.,10.25,10.65,10.,0.])
        observed=np.array([10.,10.,10.,10.,0.])
        valid=np.array([True,True,True,False,True])
        np.testing.assert_array_equal(observed_support(z,observed,valid,.02,0.),[True,False,False,False,False])
        np.testing.assert_array_equal(observed_support(z,observed,valid,.02,.03),[True,True,False,False,False])


if __name__=='__main__':unittest.main()

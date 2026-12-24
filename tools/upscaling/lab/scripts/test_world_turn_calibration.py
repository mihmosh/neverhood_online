import unittest
import numpy as np
from world_turn_calibration import rotation_fit


class CalibrationTests(unittest.TestCase):
    def test_rotation_recovers_focal_without_depth(self):
        K=np.array([[300.,0,160.],[0,300.,120.],[0,0,1.]])
        angle=.2
        R=np.array([[np.cos(angle),0,np.sin(angle)],[0,1,0],[-np.sin(angle),0,np.cos(angle)]])
        H=K@R@np.linalg.inv(K)
        xy=np.array([[30.,30.],[80,60],[150,90],[200,180],[270,200]])
        mapped=np.column_stack((xy,np.ones(len(xy))))@H.T
        actual=rotation_fit(H,xy,mapped[:,:2]/mapped[:,2:],(320,240))
        self.assertTrue(actual['accepted'])
        self.assertAlmostEqual(actual['focal_native'],300.,places=3)

    def test_affine_translation_is_not_calibration_evidence(self):
        H=np.array([[1.,0,20],[0,1,0],[0,0,1.]])
        xy=np.array([[20.,20.],[80,60],[150,90],[200,180],[270,200]])
        actual=rotation_fit(H,xy,xy+np.array([20.,0]),(320,240))
        self.assertFalse(actual['accepted'])


if __name__=='__main__':unittest.main()

"""Check actual high-resolution alpha and the user's rounded/straight constraints."""
import hashlib
import json
import unittest
from pathlib import Path

import numpy as np
from PIL import Image

from cursor_clay_geometry import NAMES,TIP_RADIUS,surfaces,coherent_pose

ROOT=Path(__file__).resolve().parents[1]
STUDY=ROOT/'data/cursor-study'
OUT=STUDY/'blender-sculpt/fitted-v2'


class FittedClay(unittest.TestCase):
    def test_alpha_is_native_1024_grayscale_16_bit_antialiased(self):
        for frame in range(3):
            path=OUT/f'f{frame}-alpha-1024.png'
            header=path.read_bytes()[:26]
            self.assertEqual(header[:8],b'\x89PNG\r\n\x1a\n')
            self.assertEqual((header[24],header[25]),(16,0))
            with Image.open(path) as image:
                self.assertEqual(image.size,(1024,1024))
                alpha=np.asarray(image).astype(np.int32)
            self.assertEqual((int(alpha.min()),int(alpha.max())),(0,65535))
            soft=alpha[(alpha>0)&(alpha<65535)]
            self.assertGreater(len(soft),1000)
            self.assertGreater(len(np.unique(soft)),256)
            with Image.open(OUT/f'f{frame}-clay-1024.png') as image:
                rgba_alpha=np.asarray(image.convert('RGBA'))[:,:,3].astype(np.int32)
            self.assertLessEqual(np.abs(rgba_alpha-np.rint(alpha/257)).max(),1)

    def test_rounded_nose_has_finite_spherical_curvature(self):
        fit=json.loads((OUT/'fit-parameters.json').read_text())
        values=fit['frames'][0]['values']
        vertices,_=surfaces(values,sides=48,rings=36)[0]
        ring=vertices[:48]
        radius=np.linalg.norm(ring-ring.mean(axis=0),axis=1).mean()
        length=np.linalg.norm(np.array([values[2]-values[0],values[3]-values[1],values[4]]))
        inferred_radius=radius**2/(2*length*.00005)
        self.assertAlmostEqual(inferred_radius,TIP_RADIUS,delta=.01)
        self.assertGreater(TIP_RADIUS,.5)

    def test_shaft_centerline_ignores_optimizer_kinks(self):
        fit=json.loads((OUT/'fit-parameters.json').read_text())
        for pose in fit['frames']:
            values=pose['values'][:]
            original=surfaces(values)[1][0]
            values[NAMES.index('stem_bend_x')]=3
            values[NAMES.index('stem_bend_y')]=-3
            np.testing.assert_allclose(surfaces(values)[1][0],original)
            self.assertGreater(pose['parameters']['end_radius'],pose['parameters']['neck_radius'])

    def test_actual_render_scores_and_temporal_stability(self):
        validation=json.loads((OUT/'validation.json').read_text())
        self.assertEqual(len(validation['frames']),3)
        for pose in validation['frames']:
            self.assertGreaterEqual(pose['mask']['iou_vs_nearest'],.85)
            self.assertEqual(pose['mask']['candidate_topology'],{'components':1,'holes':0})
        self.assertGreaterEqual(validation['frames'][0]['mask']['iou_vs_nearest'],.93)
        self.assertGreater(min(validation['temporalAlphaIoU']),.85)

    def test_one_mesh_with_a_fixed_junction_across_all_poses(self):
        report=json.loads((OUT/'scene-check.json').read_text())
        self.assertTrue(report['sharedMesh'])
        self.assertGreater(report['fixedJointVertexCount'],1000)
        for pose in report['poses']:
            self.assertEqual(pose['jointMaxDriftLogicalUnits'],0)
            self.assertLessEqual(pose['maxPoseDisplacementLogicalUnits'],.800001)
        self.assertAlmostEqual(report['poses'][0]['tailLateralOffsetLogicalUnits'],0,places=5)
        self.assertLess(report['poses'][1]['tailLateralOffsetLogicalUnits'],-.7)
        self.assertGreater(report['poses'][2]['tailLateralOffsetLogicalUnits'],.7)

    def test_cone_is_immobile_during_tail_swing(self):
        fit=json.loads((OUT/'fit-parameters.json').read_text())
        p=fit['frames'][0]['parameters']
        vertices=surfaces(fit['frames'][0]['values'])[0][0]
        world=np.column_stack([vertices[:,0]-16,16-vertices[:,1],vertices[:,2]])
        joint=[p['neck_x']-16,16-p['neck_y'],p['head_dz']+.1]
        tip=[p['tip_x']-16,16-p['tip_y'],0]
        end=[p['end_x']-16,16-p['end_y'],p['head_dz']+p['stem_dz']]
        for ordinal in (1,2):
            np.testing.assert_array_equal(coherent_pose(world,joint,tip,ordinal,end),world)

    def test_animation_has_three_distinct_coherent_poses_at_original_timing(self):
        with Image.open(OUT/'cursor-animation.webp') as animation:
            self.assertEqual(animation.n_frames,3)
            durations=[];poses=[]
            for frame in range(3):
                animation.seek(frame);animation.load()
                durations.append(animation.info['duration'])
                poses.append(animation.convert('RGBA').tobytes())
            self.assertEqual(durations,[82,82,82])
            self.assertEqual(len(set(poses)),3)

    def test_full_closed_connected_3d_geometry(self):
        report=json.loads((OUT/'scene-check.json').read_text())
        for pose in report['poses']:
            self.assertEqual(pose['nonManifoldEdges'],0)
            self.assertEqual(pose['componentSizes'],[pose['vertices']])
            self.assertGreater(pose['dimensions'][2],15)
            self.assertGreater(pose['volume'],0)
            self.assertEqual(pose['imageTextureNodes'],[])

    def test_original_source_images_unchanged(self):
        inventory={item['file']:item['sha256'] for item in json.loads((STUDY/'checksums.json').read_text())}
        for ordinal in range(3):
            name=f'sheets/6520a400/r4-f{ordinal}-native.png'
            self.assertEqual(hashlib.sha256((STUDY/name).read_bytes()).hexdigest(),inventory[name])


if __name__=='__main__':
    unittest.main()

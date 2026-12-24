import json
import base64
import re
from pathlib import Path
import tempfile
import unittest

import numpy as np

from world_cloud_viewer import display_indices,export_cloud


class CloudViewerTests(unittest.TestCase):
    def test_display_sampling_preserves_even_a_small_source(self):
        groups=np.array([0]*1000+[1]*2+[2]*200)
        keep=display_indices(groups,90)
        self.assertLessEqual(len(keep),90)
        self.assertEqual(set(groups[keep]),{0,1,2})
        self.assertEqual(len(np.unique(keep)),len(keep))

    def test_cloud_has_no_faces_and_preserves_raw_coordinates(self):
        with tempfile.TemporaryDirectory(dir='/tmp/kilo') as tmp:
            root=Path(tmp)
            vertices=np.array([[0.,0.,2.],[.1,0,2.],[0,.1,2.],[.1,.1,2.]])
            colors=np.full((4,3),128,np.uint8)
            np.savez_compressed(root/'cloud.npz',vertices=vertices,colors=colors,input_indices=np.array([0,0,1,1],np.uint32))
            manifest=dict(selectedVideos=['v1','v2'],inputs=[
                dict(file='a.png',aliases=[dict(videoId='v1',frame=0),dict(videoId='v2',frame=0)]),
                dict(file='b.png',aliases=[dict(videoId='v2',frame=1)])])
            (root/'manifest.json').write_text(json.dumps(manifest))
            (root/'cameras.json').write_text(json.dumps(dict(processed_wh=[8,6],cameras=[dict(
                sample=dict(sourceClipHash='v1',sourceVideoFrame=0,sourceFrame=1000),
                cam2world=np.eye(4).tolist(),intrinsics=[[5,0,4],[0,5,3],[0,0,1]])])))
            raw=(root/'cloud.npz').read_bytes()
            export_cloud(root)
            self.assertEqual((root/'cloud.npz').read_bytes(),raw)
            self.assertFalse((root/'mesh.npz').exists())
            html=(root/'viewer.html').read_text()
            payload=json.loads(re.search(r'const data=(.*);\nconst canvas',html).group(1))
            restored=np.frombuffer(base64.b64decode(payload['vertices']),dtype='<f4').reshape(-1,3)+payload['center']
            np.testing.assert_allclose(restored,vertices,atol=1e-8)
            self.assertEqual(payload['faces'],'')
            np.testing.assert_array_equal(np.frombuffer(base64.b64decode(payload['cloud']['groups']),dtype='<u4'),[0,0,1,1])
            self.assertNotIn('comparison.png',html)
            self.assertIn('video-filter',html)
            self.assertIn("display.value='points'",html)
            self.assertEqual(json.loads((root/'viewer-summary.json').read_text())['raw_points'],4)
            (root/'pointcloud.ply').write_bytes(b'ply\n')
            export_cloud(root,geometry_note='Original local pointmaps with corrected rigid camera poses.')
            html=(root/'viewer.html').read_text()
            self.assertIn('href="pointcloud.ply"',html)
            self.assertIn('corrected rigid camera poses',html)
            self.assertNotIn('href="cloud.ply"',html)
            self.assertEqual((root/'cloud.npz').read_bytes(),raw)


if __name__=='__main__':unittest.main()

import json
from pathlib import Path
import tempfile
import unittest

import numpy as np
from PIL import Image

from world_opening_select import connected_choice


class SelectionTests(unittest.TestCase):
    def test_connected_position_coverage_wins_over_disconnected_visual_diversity(self):
        with tempfile.TemporaryDirectory(dir='/tmp/kilo') as tmp:
            root=Path(tmp);(root/'features').mkdir()
            rng=np.random.default_rng(12);items=[]
            for i,key in enumerate(['a','b','c','d','unrelated','void','duplicate']):
                pixels=rng.integers(50,255,(24,32,3),dtype=np.uint8)
                if key=='void':pixels[:]=0
                path=root/(key+'.png');Image.fromarray(pixels).save(path)
                np.savez_compressed(root/'features'/(key+'.npz'),xy=np.zeros((80,2)))
                descriptor=pixels.astype(np.float32).ravel()/255
                if key=='duplicate':descriptor=items[0]['descriptor'].copy()
                item=dict(sample=dict(content_key=key,path=str(path)),descriptor=descriptor,
                          aliases=[dict(sourceClipHash='same' if key in ('a','duplicate') else key,references=[dict(field='fileHash')])],
                          groups={(i if i<4 else 0,'held')})
                items.append(item)
            edges=[]
            for a,b in [('duplicate','b'),('b','c'),('c','d')]:
                edges.append(dict(a=a,b=b,status='accepted_geometric_2d',models={'F':dict(fit_status='accepted_2d',inliers=60)}))
            (root/'pair-results.jsonl').write_text('\n'.join(json.dumps(e) for e in edges))
            selected,report=connected_choice(items,items[0],4,root)
            self.assertEqual([i['sample']['content_key'] for i in selected],['a','b','c','d'])
            self.assertEqual(report['selected_nodes'],[0,1,2,3])
            self.assertEqual(report['selected_edges'],3)
            self.assertTrue(any(r['reason']=='near_duplicate_held_photo' for r in report['rejected']))
            self.assertTrue(any(r['reason']=='void_or_insufficient_texture' for r in report['rejected']))


if __name__=='__main__':unittest.main()

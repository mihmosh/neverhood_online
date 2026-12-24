import copy
import hashlib
import json
from pathlib import Path
import tempfile
import unittest

import cv2
import numpy as np

from world_zone_map_server import LISTS,Problem,Workspace,range_bounds


class WorkspaceTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory(dir='/tmp/kilo')
        self.root=Path(self.temp.name)
        (self.root/'images').mkdir()
        videos=[]
        for i in (1,2):
            video_id=f'{i:08x}'
            original=self.root/f'{video_id}.smk'
            original.write_bytes(b'SMK2-fixture-'+bytes([i]))
            frames=[]
            for frame in (0,1):
                rgb=np.full((6,8,3),30*i+frame,np.uint8)
                path=self.root/'images'/f'{video_id}-{frame}.png'
                cv2.imwrite(str(path),rgb[...,::-1])
                frames.append(dict(frame=frame,pngUrl='/images/'+path.name,
                    pngSHA256=hashlib.sha256(path.read_bytes()).hexdigest(),rgbSHA256=hashlib.sha256(rgb.tobytes()).hexdigest(),
                    contentKey=f'content-{i}-{frame}',sourceClipTime=frame/15))
            videos.append(dict(id=video_id,sourceSHA256=hashlib.sha256(original.read_bytes()).hexdigest(),sourcePath=str(original),
                nativeWidth=8,nativeHeight=6,frameCount=2,fps='50000/3333',frames=frames,
                fullFrameIndex=[{k:f[k] for k in ('frame','rgbSHA256','contentKey','sourceClipTime')} for f in frames]))
        graph=dict(scope=dict(listIds=sorted(LISTS),state={'V_WALL_BROKEN':0}),initialNode='s0-i1',
                   coordinateContract={},nodes=[dict(id='s0-i1',scene=0,index=1)],edges=[],videos=videos)
        self.graph=self.root/'graph.json';self.graph.write_text(json.dumps(graph))
        self.workspace=Workspace(self.graph,self.root,self.root/'zone-map')

    def tearDown(self):self.temp.cleanup()

    def body(self):
        a=self.workspace.frame('00000001',0);b=self.workspace.frame('00000002',0)
        return dict(revision=0,selectedVideos=['00000001','00000002'],anchors=[
            dict(id='wall-corner',label='Левый скол арки',confirmed=True,geometryStatus='accepted',
                 observations=[dict(a,x=2,y=3),dict(b,x=4,y=2)])])

    def test_exact_frame_and_fps_contract(self):
        exact=self.workspace.frame('00000001',0)
        self.assertEqual((exact['width'],exact['height']),(8,6))
        self.assertEqual(exact['rgbSHA256'],self.workspace.videos['00000001']['fullFrameIndex'][0]['rgbSHA256'])
        self.assertAlmostEqual(self.workspace.videos['00000001']['fps'],50000/3333)
        with self.assertRaises(Problem):self.workspace.frame('00000001',2)
        with self.assertRaises(Problem):self.workspace.frame('deadbeef',0)
        with self.assertRaises(Problem):self.workspace.local_url('/../../secret')

    def test_shared_anchor_export_and_restart_preserve_identity(self):
        saved=self.workspace.save_project(self.body())
        self.assertEqual(saved['revision'],1)
        self.assertEqual(saved['anchors'][0]['geometryStatus'],'pending')
        exported=self.workspace.export(1)
        job=json.loads(self.workspace.local_url(exported['url']).read_text())
        self.assertFalse(job['reconstructionStarted'])
        self.assertEqual(len(job['videos']),2)
        self.assertEqual(len(job['requiredFrames']),2)
        self.assertEqual(job['anchors'][0]['worldVariable'],'landmark:wall-corner')
        self.assertIsNone(job['anchors'][0]['worldPosition'])
        self.assertEqual(len(job['anchors'][0]['observations']),2)
        self.assertEqual(job['jointOptimization']['coordinateSystems'],1)
        self.assertFalse(job['jointOptimization']['allowIndependentVideoScale'])
        self.assertTrue(job['globalFrame']['reuseAnchorCoordinatesAcrossResults'])
        self.assertTrue(job['globalFrame']['validatedAnchorRegistryRequiredBeforeResultAcceptance'])
        self.assertFalse(job['globalFrame']['initialized'])
        self.assertTrue(job['validation']['readyForGeometryValidation'])
        self.assertEqual(job['validation']['geometryStatus'],'pending')
        restored=Workspace(self.graph,self.root,self.root/'zone-map')
        self.assertEqual(restored.get_project(),saved)

    def test_revision_conflict_cannot_overwrite_other_tab(self):
        first=self.body();second=copy.deepcopy(first)
        self.workspace.save_project(first)
        second['anchors'][0]['label']='Другая точка'
        with self.assertRaises(Problem) as caught:self.workspace.save_project(second)
        self.assertEqual(caught.exception.status,409)
        self.assertEqual(self.workspace.get_project()['anchors'][0]['label'],'Левый скол арки')

    def test_bad_coordinates_hashes_and_duplicate_observation_are_rejected(self):
        for change in ('outside','nan','hash','duplicate','unknown'):
            body=self.body()
            observation=body['anchors'][0]['observations'][0]
            if change=='outside':observation['x']=8
            if change=='nan':observation['x']=float('nan')
            if change=='hash':observation['pngSHA256']='bad'
            if change=='duplicate':body['anchors'][0]['observations'].append(dict(observation))
            if change=='unknown':observation['videoId']='deadbeef'
            with self.subTest(change=change),self.assertRaises(Problem):self.workspace.save_project(body)
        self.assertEqual(self.workspace.get_project()['revision'],0)

    def test_original_source_mutation_blocks_export(self):
        self.workspace.save_project(self.body())
        Path(self.workspace.videos['00000001']['sourcePath']).write_bytes(b'changed')
        with self.assertRaises(Problem) as caught:self.workspace.export(1)
        self.assertEqual(caught.exception.status,409)

    def test_disconnected_selection_exports_only_a_draft(self):
        self.workspace.save_project(dict(revision=0,selectedVideos=['00000001','00000002'],anchors=[]))
        exported=self.workspace.export(1)
        self.assertFalse(exported['validation']['readyForGeometryValidation'])
        self.assertEqual(len(exported['validation']['anchorComponents']),2)
        self.assertTrue(exported['validation']['warnings'])

    def test_byte_ranges_are_precise_and_invalid_ranges_rejected(self):
        self.assertEqual(range_bounds(None,100),(0,99,False))
        self.assertEqual(range_bounds('bytes=10-19',100),(10,19,True))
        self.assertEqual(range_bounds('bytes=90-',100),(90,99,True))
        self.assertEqual(range_bounds('bytes=-10',100),(90,99,True))
        self.assertEqual(range_bounds('bytes=90-200',100),(90,99,True))
        for value in ('bytes=100-','bytes=20-10','bytes=-0','bytes=1-2,3-4','bytes=-'):
            with self.subTest(value=value),self.assertRaises(Problem) as caught:range_bounds(value,100)
            self.assertEqual(caught.exception.status,416)

    def test_stills_do_not_advertise_dead_players(self):
        for video in self.workspace.graph['videos']:
            self.assertEqual(video['kind'],'still')
            self.assertFalse(video['playable'])
            self.assertEqual(video['mediaSources'],[])

    def test_overlap_overview_is_visible_without_manually_searching_a_pair(self):
        candidate=dict(id='c',videoA='00000001',videoB='00000002',frameA=0,frameB=1,
                       verified2DMatches=42,label='SIFT',matches=[dict(a=[1,2],b=[3,4])],status='suggested')
        self.workspace.candidate_cache={('00000001','00000002'):[candidate]}
        pairs=self.workspace.overlaps('00000001')['pairs']
        self.assertEqual(len(pairs),1)
        self.assertEqual(pairs[0]['score'],42)
        self.assertIn('frame=1',pairs[0]['thumbnailB'])
        self.assertEqual(pairs[0]['status'],'suggested')
        self.assertEqual(self.workspace.get_project()['anchors'],[])


if __name__=='__main__':unittest.main()

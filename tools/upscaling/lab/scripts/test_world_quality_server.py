import json
from pathlib import Path
import tempfile
import unittest

from world_quality_server import QualityState


class QualityTests(unittest.TestCase):
    def test_live_counts_are_not_world_acceptance_and_failures_are_explicit(self):
        with tempfile.TemporaryDirectory(dir='/tmp/kilo') as tmp:
            root=Path(tmp)
            cache=root/'cache';cache.mkdir()
            batch=root/'batch';(batch/'windows').mkdir(parents=True)
            jobs=[dict(source_id='a',resourceHashes=['020c1001'],role='navigation_motion',
                       samples=[dict(content_key='x',path=str(root/'x.png')),dict(content_key='y',path=str(root/'y.png'))]),
                  dict(source_id='b',resourceHashes=['wide'],role='unclassified_archive_video',
                       samples=[dict(content_key='z',path=str(root/'z.png'))])]
            (cache/'ready-queue.jsonl').write_text('\n'.join(json.dumps(j) for j in jobs))
            (cache/'status.json').write_text(json.dumps(dict(actual_decoded_frames=40)))
            (batch/'status.json').write_text(json.dumps(dict(input_signature='test',status='running',completed_windows=1,failed_windows=1,planned_windows=3)))
            (batch/'windows/a.json').write_text(json.dumps(dict(signature='test',status='completed',elapsed_seconds=4,
                window=dict(clip_ids=['a'],samples=jobs[0]['samples']))))
            (batch/'windows/b.json').write_text(json.dumps(dict(signature='test',status='failed',error='exact aspect preservation required',
                window=dict(clip_ids=['b'],samples=jobs[1]['samples']))))
            state=QualityState(root,batch,cache)
            result=state.snapshot(force=True)
            self.assertEqual(result['progress']['completed_videos'],1)
            self.assertEqual(result['progress']['failed_windows'],1)
            self.assertEqual(result['videos'][1]['status'],'failed')
            self.assertEqual(result['errors'][0]['kind'],'aspect')
            self.assertEqual(result['verdict']['status'],'needs_work')
            self.assertAlmostEqual(result['progress']['progress_percent'],100/3)
            (batch/'windows/b.json').write_text(json.dumps(dict(signature='test',status='completed',elapsed_seconds=5,
                window=dict(clip_ids=['b'],samples=jobs[1]['samples']))))
            self.assertEqual(state.snapshot(force=True)['progress']['completed_videos'],2)

    def test_frozen_plan_extra_views_are_not_mistaken_for_completed_source(self):
        with tempfile.TemporaryDirectory(dir='/tmp/kilo') as tmp:
            root=Path(tmp);cache=root/'cache';cache.mkdir();batch=root/'batch';(batch/'windows').mkdir(parents=True)
            job=dict(source_id='a',resourceHashes=['a'],role='navigation_motion',samples=[dict(content_key='x',path=str(root/'x.png'))])
            (cache/'ready-queue.jsonl').write_text(json.dumps(job))
            planned=dict(job,samples=[*job['samples'],dict(content_key='extra',path=str(root/'extra.png'))])
            (batch/'plan.json').write_text(json.dumps(dict(jobs=[planned])))
            (batch/'status.json').write_text(json.dumps(dict(input_signature='s',planned_windows=2)))
            (batch/'windows/a.json').write_text(json.dumps(dict(signature='s',status='completed',window=dict(clip_ids=['a'],samples=job['samples']))))
            result=QualityState(root,batch,cache).snapshot(force=True)
            self.assertEqual(result['progress']['completed_videos'],0)
            self.assertEqual(result['videos'][0]['selected'],2)
            self.assertEqual(result['videos'][0]['status'],'partial')


if __name__=='__main__':
    unittest.main()

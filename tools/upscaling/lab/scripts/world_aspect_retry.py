#!/usr/bin/env python3
"""Plan exact-aspect supplementary inference without changing a running batch."""
import argparse
import hashlib
import json
import math
from pathlib import Path
import shlex
import subprocess
import time

ROOT=Path(__file__).resolve().parents[1]


def exact_size(native_wh,target=336,patch=14,area_budget=336*252):
    width,height=map(int,native_wh)
    if min(width,height,target,patch,area_budget)<=0:
        raise ValueError('Positive image dimensions and limits required')
    divisor=math.gcd(width,height)
    unit_w,unit_h=width//divisor*patch,height//divisor*patch
    maximum=math.isqrt(area_budget//(unit_w*unit_h))
    if maximum<1:
        raise ValueError('Exact-aspect minimum patch grid exceeds the validated pixel budget')
    multiplier=min(maximum,max(1,round(target/max(unit_w,unit_h))))
    result=[unit_w*multiplier,unit_h*multiplier]
    return dict(native_wh=[width,height],processed_wh=result,size=max(result),
                pixel_count=result[0]*result[1],patch_tokens=result[0]*result[1]//patch**2,
                aspect_preserved=result[0]*height==result[1]*width)


def prepare(frames_root):
    queue=frames_root/'ready-queue.jsonl'
    rows=[json.loads(line) for line in queue.read_text().splitlines()]
    groups={}
    for job in rows:
        shapes={tuple(sample['native_wh']) for sample in job['samples']}
        if len(shapes)!=1:
            raise ValueError('Supplementary job requires one native aspect per source')
        shape=next(iter(shapes))
        profile=exact_size(shape)
        if profile['size']==336:
            continue
        group=groups.setdefault(profile['size'],dict(profile=profile,source_ids=[],resource_hashes=[]))
        group['source_ids'].append(job['source_id'])
        group['resource_hashes'].extend(job['resourceHashes'])
    for size,group in groups.items():
        output=ROOT/'data/world-reconstruction'/f'allgame-gpu-aspect-{size}-20261024'
        base=[str(ROOT/'data/map-anything-gpu-py312/bin/python'),'-B','-u',str(ROOT/'scripts/world_allgame.py'),
              '--frames-root',str(frames_root.resolve()),'--output',str(output),'--size',str(size),
              '--job-ids',*group['source_ids']]
        group.update(output=str(output),smoke_argv=base+['--max-jobs','1','--execute'],
                     complete_argv=base+['--execute','--resume'])
    return dict(frames_root=str(frames_root.resolve()),queue_sha256=hashlib.sha256(queue.read_bytes()).hexdigest(),
                cause='Default size336 is not an exact patch-aligned resize for 448x240. Main batch remains unchanged; retry sources in separate exact-aspect plan.',
                pixel_budget=336*252,groups=list(groups.values()),
                execution_policy='Run only after the main GPU process releases its lock; smoke first, then same-plan resume. This plan performs no inference.')


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--frames-root',type=Path)
    parser.add_argument('--plan',type=Path)
    parser.add_argument('--stage',choices=('smoke','complete'),default='smoke')
    parser.add_argument('--execute',action='store_true')
    args=parser.parse_args()
    if args.plan:
        plan=json.loads(args.plan.read_text())
        queue=Path(plan['frames_root'])/'ready-queue.jsonl'
        if hashlib.sha256(queue.read_bytes()).hexdigest()!=plan['queue_sha256']:
            raise ValueError('Source queue changed')
        for group in plan['groups']:
            command=group[args.stage+'_argv']
            print(shlex.join(command),flush=True)
            if args.execute:
                subprocess.run(command,check=True,cwd=ROOT)
        return
    if args.execute or args.frames_root is None:
        parser.error('Prepare with --frames-root; execute only an explicit saved --plan')
    plan=prepare(args.frames_root)
    output=ROOT/'data/world-reconstruction'/('aspect-retry-'+time.strftime('%Y%m%dT%H%M%SZ',time.gmtime())+'.json')
    with output.open('x') as stream:
        json.dump(plan,stream,indent=2)
        stream.write('\n')
    print(json.dumps(dict(plan=str(output),groups=[dict(profile=g['profile'],sources=len(g['source_ids'])) for g in plan['groups']]),indent=2))


if __name__=='__main__':
    main()

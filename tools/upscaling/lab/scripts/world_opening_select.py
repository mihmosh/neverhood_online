"""Connected, observable views instead of maximally different isolated images."""
import json
from collections import deque
from pathlib import Path

import numpy as np
from PIL import Image

WORLD=Path(__file__).resolve().parents[1]/'data/world-reconstruction'
OVERLAP=WORLD/'game-overlap-20261024T113000Z-a81d4e62'


def connected_choice(items,reference,limit=24,overlap=OVERLAP):
    overlap=Path(overlap)
    # Held clips repeat one photograph; palette changes are not new viewpoints.
    representatives=[];representative_for={};discarded=[]
    ordered=[reference]+[i for i in items if i is not reference]
    for item in ordered:
        sample=item['sample'];key=sample['content_key']
        with Image.open(sample['path']) as image:
            pixels=np.asarray(image.convert('RGB'))
        black_fraction=float(np.mean(pixels.max(-1)<=4))
        feature_path=overlap/'features'/(key+'.npz')
        if feature_path.exists():
            with np.load(feature_path,allow_pickle=False) as features:
                feature_count=len(features['xy'])
        else:feature_count=0
        if item is not reference and (black_fraction>.55 or feature_count<40):
            discarded.append(dict(key=key,reason='void_or_insufficient_texture',black_fraction=black_fraction,features=feature_count))
            continue
        held={a['sourceClipHash'] for a in item['aliases'] if any(r['field']=='fileHash' for r in a['references'])}
        duplicate=None
        for j,other in enumerate(representatives):
            if held & other['held'] and np.mean((item['descriptor']-other['item']['descriptor'])**2)<(2/255)**2:
                duplicate=j;break
        if duplicate is not None:
            representative_for[key]=duplicate
            representatives[duplicate]['groups'].update(item['groups'])
            discarded.append(dict(key=key,reason='near_duplicate_held_photo',representative=representatives[duplicate]['item']['sample']['content_key']))
        else:
            representative_for[key]=len(representatives)
            representatives.append(dict(item=item,held=held,groups=set(item['groups'])))
    graph={i:{} for i in range(len(representatives))}
    with (overlap/'pair-results.jsonl').open() as stream:
        for line in stream:
            row=json.loads(line)
            if row.get('status')!='accepted_geometric_2d':continue
            a,b=representative_for.get(row['a']),representative_for.get(row['b'])
            if a is None or b is None or a==b:continue
            weight=max((m['inliers'] for m in row['models'].values() if m.get('fit_status')=='accepted_2d'),default=0)
            if weight:
                graph[a][b]=max(graph[a].get(b,0),weight);graph[b][a]=max(graph[b].get(a,0),weight)
    seed=representative_for[reference['sample']['content_key']]
    component=set();pending=[seed]
    while pending:
        i=pending.pop()
        if i in component:continue
        component.add(i);pending.extend(graph[i])
    chosen=[seed]
    # Short measured-overlap paths provide bridges between camera positions.
    for scene in range(4):
        if any(any(g[0]==scene for g in representatives[i]['groups']) for i in chosen):continue
        queue=deque(chosen);parent={i:None for i in chosen};target=None
        while queue:
            i=queue.popleft()
            if any(g[0]==scene for g in representatives[i]['groups']):target=i;break
            for j in sorted(graph[i],key=lambda j:-graph[i][j]):
                if j not in parent:parent[j]=i;queue.append(j)
        if target is not None:
            path=[]
            while target not in chosen:path.append(target);target=parent[target]
            if len(chosen)+len(path)<=limit:chosen.extend(reversed(path))
    while len(chosen)<min(limit,len(component)):
        frontier={j for i in chosen for j in graph[i] if j not in chosen}
        if not frontier:break
        covered={g for i in chosen for g in representatives[i]['groups']}
        def score(i):
            linked=sum(min(graph[i].get(j,0),150)/150 for j in chosen)
            novel=min(float(np.mean((representatives[i]['item']['descriptor']-representatives[j]['item']['descriptor'])**2)) for j in chosen)
            group_gain=len(representatives[i]['groups']-covered)
            walk=any(g[1]=='walk' for g in representatives[i]['groups'])
            return linked+min(novel/.01,2)*.3+group_gain*.8+walk*.3
        chosen.append(max(frontier,key=lambda i:(score(i),-i)))
    result=[representatives[i]['item'] for i in chosen]
    report=dict(method='Verified-overlap connected selection, held-photo deduplication, void filtering, walking bridges',
                candidates=len(items),eligible=len(representatives),seed_component=len(component),selected=len(chosen),
                selected_nodes=sorted({g[0] for i in chosen for g in representatives[i]['groups']}),
                selected_edges=sum(j in chosen for i in chosen for j in graph[i])//2,
                rejected=discarded,
                caveat='Edges are cached 2D evidence; near-identical held photographs can share candidate links. Not a camera or 3D correctness proof.')
    return result,report

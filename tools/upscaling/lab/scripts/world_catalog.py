#!/usr/bin/env python3
"""Inventory every available original SMK, including non-exported archive blobs."""
import argparse
from collections import Counter, defaultdict
import hashlib
import json
from pathlib import Path
import re
import struct
import time
import uuid

from world_neighborhood import read_navigation

ROOT=Path(__file__).resolve().parents[1]


def digest(path):
    h=hashlib.sha256()
    with path.open('rb') as stream:
        for block in iter(lambda:stream.read(4*1024*1024),b''):
            h.update(block)
    return h.hexdigest()


def smk_header(path):
    with path.open('rb') as stream:
        raw=stream.read(24)
    if len(raw)!=24 or raw[:4] not in (b'SMK2',b'SMK4'):
        raise ValueError('Not a supported original Smacker stream')
    width,height,frames,rate,flags=struct.unpack('<IIIiI',raw[4:])
    if not width or not height or not frames:
        raise ValueError('Empty Smacker header')
    return dict(codec=raw[:4].decode('ascii'),storedWidth=width,storedHeight=height,
                headerFrames=frames,headerFrameDelay=rate,flags=flags,
                note='Header values; decoder frame counts/ring-frame handling must be checked when sampled')


def policy(references,categories):
    fields={r['field'] for r in references}
    if fields & {'left','right','middle'}:
        return 'navigation_motion','candidate_static_state_unresolved'
    if 'fileHash' in fields:
        return 'navigation_hold','candidate_static_state_unresolved'
    if categories:
        return '+'.join(sorted(categories)),'separate_stateful_review'
    return 'unclassified_archive_video','visual_review_required'


def catalog(source,locations):
    assets=source/'private-assets'
    index=assets/'index.jsonl'
    candidates_path=source/'private-research/inputs/video-candidates.json'
    export_path=locations/'manifest.json'
    table_path=source/'web/public/runtime/neverhood.dat'
    candidates=json.loads(candidates_path.read_text())
    exports=json.loads(export_path.read_text())
    indexed={}
    with index.open() as stream:
        for line in stream:
            row=json.loads(line)
            if row.get('table')=='blobs' and row.get('path','').lower().endswith('.smk'):
                indexed[row['sha256']]=row
    by_sha=defaultdict(list)
    for video in candidates['videos']:
        by_sha[video['sourceSHA256']].append(video)
        indexed.setdefault(video['sourceSHA256'],dict(sha256=video['sourceSHA256'],
                           path=video['relativeAssetPath'],size=video['sourceBytes']))
    export_by_sha=defaultdict(list)
    for video in exports['videos']:
        export_by_sha[video['source']['sha256']].append(video)
    references=defaultdict(list)
    for list_id,rows in read_navigation(table_path).items():
        for row in rows:
            for field in ('fileHash','left','right','middle'):
                if row[field]!='00000000':
                    references[row[field]].append(dict(listId=list_id,index=row['index'],field=field,
                                                       byteOffset=row['byteOffset']))
    list_calls=defaultdict(list)
    module_paths=sorted((source/'scummvm/engines/neverhood/modules').glob('module*.cpp'))
    for path in module_paths:
        for number,line in enumerate(path.read_text().splitlines(),1):
            match=re.search(r'createNavigationScene\(\s*0x([0-9a-fA-F]{8})',line)
            if match:
                list_calls[match.group(1).lower()].append(dict(path=str(path),line=number))
    videos=[]
    for sha,blob in sorted(indexed.items()):
        path=(assets/blob['path']).resolve()
        if not path.is_relative_to(assets.resolve()):
            raise ValueError('Original asset escaped its source root')
        candidate=by_sha.get(sha,[])
        exported=export_by_sha.get(sha,[])
        hashes=set(v['requestedHash'] for v in candidate)
        for record in exported:
            hashes.update(record['source']['resourceHashes'])
        nav=[dict(ref,resourceHash=resource) for resource in sorted(hashes) for ref in references[resource]]
        categories={v['category'] for v in exported}
        role,geometry=policy(nav,categories)
        row=dict(id=sha,resourceHashes=sorted(hashes),sourcePath=str(path),expectedSHA256=sha,
                 indexedBytes=blob['size'],role=role,geometryPolicy=geometry,
                 navigationReferences=nav,engineNavigationCalls={r['listId']:list_calls[r['listId']] for r in nav},
                 activeSourceBinding=bool(candidate),resourceIds=sorted({r for v in candidate for r in v['resourceIds']}),
                 exportedMedia=[dict(directory=str(locations/v['directory']),category=v['category']) for v in exported],
                 reconstructionStatus='not_started',statePolicy='Do not merge state variants merely because they share a navigation module')
        try:
            row['sourceSHA256']=digest(path)
            row['sourceBytes']=path.stat().st_size
            row['sourceVerified']=row['sourceSHA256']==sha and row['sourceBytes']==blob['size']
            row['header']=smk_header(path)
            row['decodeMetadata']=[{k:v[k] for k in ('frameCount','decodedWidth','decodedHeight','durationSeconds','ringFrame')}
                                   for v in candidate]
            row['status']='catalogued' if row['sourceVerified'] else 'source_hash_mismatch'
        except (OSError,ValueError) as error:
            row['status']='unavailable_or_invalid'
            row['error']=str(error)
        videos.append(row)
    inputs=[index,candidates_path,export_path,table_path,*module_paths,Path(__file__)]
    return dict(version=1,private=True,scope='Every indexed original SMK blob plus active candidate originals; derived previews are not new source videos',
                sourceBinding=candidates['sourceBinding'],input_sha256={str(p):digest(p) for p in inputs},
                counts=dict(originalVideos=len(videos),activeCandidates=len(by_sha),indexedSMKs=len(indexed),
                            exportedUniqueSources=len(export_by_sha),notExported=sum(not v['exportedMedia'] for v in videos),
                            roles=dict(Counter(v['role'] for v in videos)),statuses=dict(Counter(v['status'] for v in videos))),
                claim='Cataloguing and source verification only; no 3D reconstruction or calibrated global connectivity implied',videos=videos)


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--source',type=Path,default=ROOT.parents[2])
    parser.add_argument('--locations',type=Path,default=ROOT/'data/locations')
    args=parser.parse_args()
    report=catalog(args.source,args.locations)
    output=ROOT/'data/world-reconstruction'/('allgame-catalog-'+time.strftime('%Y%m%dT%H%M%SZ',time.gmtime())+'-'+uuid.uuid4().hex[:8])
    output.mkdir(mode=0o700)
    (output/'catalog.json').write_text(json.dumps(report,indent=2,allow_nan=False)+'\n')
    with (output/'jobs.jsonl').open('w') as stream:
        for row in report['videos']:
            stream.write(json.dumps(row,allow_nan=False)+'\n')
    print(json.dumps(dict(output=str(output),counts=report['counts']),indent=2))


if __name__=='__main__':
    main()

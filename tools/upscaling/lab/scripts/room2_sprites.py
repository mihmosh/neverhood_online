#!/usr/bin/env python3
"""Scene1002 sprite preparation; frame-wise outputs are provisional test baselines."""
import argparse
import hashlib
import html
import json
from pathlib import Path
import sqlite3

import numpy as np
from PIL import Image

from export_sprite_set import load_blob
from room_pack import raster, save
from room_pack_gpu import initialize, predict, save_png

ROOT = Path(__file__).resolve().parents[1]
SOURCE = ROOT.parents[2] / 'private-assets'
BASE = ROOT / 'data/room2-hd/baselines-v1'
COMMON = ['5420e254','5900c41e','5b20c814','d122c137','543cd054','40a0c034','5120e137','d820a114',
          '5c7080d4','9a7020b8','242c0198','1a249001','5c48c506','f234ee31','f135cc21','8604a152','a246a132','08b28116']
SPECIFIC = ['ac20c012','3a292504','122d1505','d82890ba','900980b2','ba1910b2','4829e0b8','4a293fb0',
            'b869a4b9','584984b4','b93ab151','586984b1','18118554','5c01a870','1cd89029','35aa8059','000bab02']


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def prepare_background(source):
    source = source.resolve()
    if not source.is_relative_to((ROOT / 'data').resolve()):
        raise ValueError('Game-derived background must remain under private data/')
    source_sha = digest(source)
    directory = BASE / 'backgrounds'
    directory.mkdir(exist_ok=True)
    output = directory / 'gemini.png'
    with Image.open(source) as image:
        original_size = list(image.size)
        if abs(image.width / image.height - 4/3) > .001:
            raise ValueError('Background aspect ratio needs an explicit crop/stretch decision')
        prepared = image.convert('RGB').resize((2560,1920), Image.Resampling.LANCZOS)
    save_png(prepared, output)
    record = {'private': True, 'scene': 'Scene1002', 'resource': '12c23307',
              'source': str(source.relative_to(ROOT)), 'sourceSHA256': source_sha,
              'sourceSize': original_size, 'file': str(output.relative_to(BASE)),
              'size': [2560,1920], 'sha256': digest(output),
              'processing': 'Lanczos resize; RGB; near4:3 source mapped to exact4:3 game canvas; no cropping',
              'relativeAspectChange': (2560/1920) / (original_size[0]/original_size[1]) - 1,
              'origin': 'User-provided Gemini image; no image-generation API invoked by this script'}
    save(BASE / 'backgrounds.json', {'gemini': record})
    assert digest(source) == source_sha
    print(json.dumps(record, indent=2))


def fingerprint(image):
    pixels = np.asarray(image.convert('RGBA')).copy()
    pixels[pixels[:, :, 3] == 0, :3] = 0
    return hashlib.sha256(str(image.size).encode() + pixels.tobytes()).hexdigest()


def specification():
    static = [('06149428',[11,152]),('312c8774',[55,190]),('152c1313',[88,211]),('060000a0',[91,13]),
              ('b2a423b0',[13,193]),('316e0772',[148,6]),('316c4bb4',[203,19]),('b3242310',[34,168])]
    groups = [{'resource': resource, 'actor': 'static', 'capacity': size, 'flips': [False], 'replacements': [False]}
              for resource, size in static]
    objects = [
        ('ring',[68,138],[False,True],['a85c4011','80dd4010','b85d2a10','8258a030']),
        ('special-ring',[68,314],[False,True],['a85c4011','87502558','78d0a812','8258a030','861a2020','04103090']),
        ('door',[115,208],[False],['1052370f']), ('door-spy',[136,147],[False],['586c1d48']),
        ('glove',[88,165],[False],['0422255a']), ('button',[40,40],[False],['00412692','140b60be']),
        ('flytrap',[175,195],[False,True],['c4080034','82292851','86a82a11','b5a86034','31303094','c8204250','152920c4','84001117','8c2c80d4']),
        ('outside-door',[186,212],[False],['004a4495']), ('ladder-hands',[40,163],[False,True],['ba280522','1319150c']),
        ('peek-hand',[33,41],[False,True],['9820c913'])]
    for actor, capacity, flips, resources in objects:
        for resource in resources:
            item = {'resource': resource, 'actor': actor, 'capacity': capacity, 'flips': flips, 'replacements': [False]}
            if actor == 'outside-door':
                item['selectedFrames'] = [19]
            groups.append(item)
    groups += [{'resource': resource, 'actor': 'Klaymen', 'capacity': [320,200], 'flips': [False,True],
                'replacements': [False,True]} for resource in SPECIFIC + COMMON]
    return groups


def prepare():
    if (BASE / 'manifest.json').exists():
        raise FileExistsError('Preserve the completed source manifest')
    BASE.mkdir(parents=True, exist_ok=True, mode=0o700)
    for name in ['inputs', 'neural', 'origins']:
        (BASE / name).mkdir(exist_ok=True)
    jobs, cases = {}, []
    with sqlite3.connect(f'file:{SOURCE / "catalog.sqlite"}?mode=ro', uri=True) as db:
        db.row_factory = sqlite3.Row
        palettes = db.execute('SELECT DISTINCT p.blob FROM palettes p JOIN aliases a ON a.resolved_id=p.resource_id WHERE a.requested_hash=?', (0x12c23307,)).fetchall()
        if len(palettes) != 1:
            raise ValueError('Ambiguous second-room palette')
        palette, _ = load_blob(db, SOURCE, palettes[0][0])
        if palettes[0][0] != '84e2cfbf97e3c4c8ce5ad702a8fddf2e4726692df8eb45ce7ec9384a41c93b35':
            raise ValueError('Scene palette differs from audited source')
        colors = np.frombuffer(palette, np.uint8).reshape(256, 4)
        for spec in specification():
            rows = db.execute('SELECT * FROM decodedframes WHERE requested_hash=? ORDER BY frame_index', (int(spec['resource'],16),)).fetchall()
            if not rows or [r['frame_index'] for r in rows] != list(range(len(rows))):
                raise ValueError(f'Incomplete requested animation list: {spec["resource"]}')
            for replace in spec['replacements']:
                case = {**spec, 'remove64': replace, 'frames': []}
                case['id'] = f"{spec['resource']}-{spec['capacity'][0]}x{spec['capacity'][1]}-{'upper' if replace else 'normal'}"
                for row in rows:
                    if 'selectedFrames' in spec and row['frame_index'] not in spec['selectedFrames']:
                        continue
                    indexed, _ = load_blob(db, SOURCE, row['indexed_blob'])
                    indices = np.frombuffer(indexed, np.uint8).copy().reshape(row['height'], row['width'])
                    if replace:
                        indices[indices == 64] = 0
                    rgba = np.empty((*indices.shape, 4), np.uint8)
                    rgba[:, :, :3] = colors[indices, :3]
                    rgba[:, :, 3] = np.where(indices == 0, 0, 255)
                    image = Image.fromarray(rgba)
                    job_id = fingerprint(image)
                    if job_id not in jobs:
                        file = BASE / 'inputs' / (job_id + '.png')
                        image.save(file)
                        jobs[job_id] = {'id': job_id, 'file': str(file.relative_to(BASE)), 'sha256': digest(file),
                                        'size': list(image.size), 'resource': spec['resource'], 'frame': row['frame_index']}
                    frame = {'index': row['frame_index'], 'frameId': row['id'], 'job': job_id,
                             'sourceIndexedSHA256': row['indexed_blob'],
                             'derivedIndexedSHA256': hashlib.sha256(indices.tobytes()).hexdigest(),
                             'metadata': json.loads(row['metadata_json']), 'rasterVariants': []}
                    for flip in spec['flips']:
                        pixels = raster(indices.tobytes(), row['width'], row['height'], spec['capacity'], flip)
                        frame['rasterVariants'].append({'flipX': flip, 'surfaceSize': [pixels.shape[1],pixels.shape[0]],
                                                       'indexedSHA256': hashlib.sha256(pixels.tobytes()).hexdigest()})
                    case['frames'].append(frame)
                cases.append(case)
        background = db.execute('SELECT * FROM decodedframes WHERE requested_hash=?', (0x12c23307,)).fetchone()
        data, _ = load_blob(db, SOURCE, background['indexed_blob'])
        rgb = colors[np.frombuffer(data,np.uint8).reshape(background['height'],background['width']), :3]
        Image.fromarray(rgb).save(BASE / 'original-background.png')
    manifest = {'private': True, 'scene': 'Scene1002', 'paletteResource': '12c23307', 'paletteSHA256': palettes[0][0],
                'sourceTablesSHA256': digest(ROOT / 'data/room2-hd/source-tables.json'),
                'jobs': list(jobs.values()), 'cases': cases, 'scale': 4,
                'qualityStatus': 'Provisional frame-wise RealESRNet baseline; not accepted for final animation quality.',
                'stateVariants': 'Only main Klaymen has64->0 variants. Exporting both states is conservative; not every frame is claimed reachable in both.',
                'scope': 'Prepared test dataset only; not enabled in the live second-room renderer. Cursor belongs to the separate cursor study.',
                'excluded': ['b8699832','f229c003','ca221107','11a8e012','9308c132'],
                'dependencies': [{'main':'3a292504','partial':'ba280522','frames':[0,28]},
                                 {'main':'122d1505','partial':'1319150c','frames':[0,28]},
                                 {'main':'ac20c012','partial':'9820c913','frames':[0,49]}],
                'stateGeometry': {'upperKlaymenClip':[31,0,585,228], 'floorKlaymenAndHandsClip':[22,0,585,460],
                                  'floorTransition':'y>230: clear main64->0 replacement and remove316e0772',
                                  'ringClip':[0,72,640,480], 'ringAnchors':[[258,191],[297,189],[370,201],[334,191],[425,184]],
                                  'doorAndSpyClip':[544,262,585,446], 'doorX':526, 'doorYClosed':239, 'doorYOpen':49,
                                  'peekHandClipMarkers':{'4ab28209':'save clip and use full screen','88001184':'restore saved clip'},
                                  'flytrapAnchor':'(174+32*V_FLYTRAP_POSITION_1,435), or(366,435) flipped when holding ring'},
                'evidence':['module1000.cpp:237-462','module1000_sprites.cpp:247-987,1158-1610',
                            'klaymen.cpp:51-65,1527-1750,2498-2583','data/room2-hd/source-tables.json'],
                'outsideDoor': 'Only original-engine constructor frame19 exported; handlers do not establish reachability of frames0-18.'}
    save(BASE / 'manifest.json', manifest)
    print(json.dumps({'directory': str(BASE), 'resourceContexts': len(cases), 'uniqueRequestedResources': len({c['resource'] for c in cases}),
                      'sourceFramesAcrossContexts': sum(len(c['frames']) for c in cases), 'neuralJobs': len(jobs)}, indent=2))


def reuse_index():
    source = ROOT / 'data/room1-hd/work-v1'
    manifest = json.loads((source / 'manifest.json').read_text())
    origins = json.loads((source / 'gpu-run.json').read_text())
    model_file = ROOT / 'data/room-baselines/models/RealESRNet_x4plus.pth'
    if origins['model']['name'] != 'RealESRNet_x4plus' or origins['model']['sha256'] != digest(model_file):
        raise ValueError('Donor predictions do not match the selected checkpoint')
    lookup = {}
    for job in manifest['jobs']:
        if job['opaque']:
            continue
        file = source / job['file']
        prediction = source / 'cache' / (job['id'] + '.png')
        origin = origins['jobs'].get(job['id'])
        if prediction.exists() and origin and digest(file) == job['sha256']:
            with Image.open(file) as image:
                lookup[fingerprint(image)] = {'file': prediction, 'sha256': origin['outputSHA256']}
    return lookup


def run():
    manifest_file = BASE / 'manifest.json'
    manifest = json.loads(manifest_file.read_text())
    reused = reuse_index()
    model, info = initialize()
    counts = {'gpu': 0, 'reused': 0, 'resumed': 0}
    for index, job in enumerate(manifest['jobs']):
        source = BASE / job['file']
        if digest(source) != job['sha256']:
            raise ValueError('Prepared input changed')
        prediction = BASE / 'neural' / (job['id'] + '.png')
        origin_file = BASE / 'origins' / (job['id'] + '.json')
        if prediction.exists() and origin_file.exists():
            origin = json.loads(origin_file.read_text())
            if digest(prediction) != origin['outputSHA256'] or origin['inputSHA256'] != job['sha256']:
                raise ValueError('Existing prediction changed')
            counts['resumed'] += 1
        else:
            donor = reused.get(job['id'])
            if donor and digest(donor['file']) == donor['sha256']:
                image = Image.open(donor['file']).convert('RGBA')
                origin = {'method': 'identical-input-room1-reuse', 'donor': str(donor['file'].relative_to(ROOT)),
                          'donorSHA256': donor['sha256'], 'note': 'Exact visible RGB, alpha and dimensions; hidden RGB irrelevant after identical edge extension.'}
                counts['reused'] += 1
            else:
                image, metrics = predict(model, Image.open(source).convert('RGBA'))
                origin = {'method': 'cuda-fp32', **metrics}
                counts['gpu'] += 1
            if list(image.size) != [v*4 for v in job['size']]:
                raise ValueError('Neural scale mismatch')
            save_png(image, prediction)
            save(origin_file, {**origin, 'model': info, 'inputSHA256': job['sha256'], 'outputSHA256': digest(prediction)})
        if index % 10 == 0 or index+1 == len(manifest['jobs']):
            save(BASE / 'progress.json', {'completed': index+1, 'total': len(manifest['jobs']), **counts})
            print(f'Room2 {index+1}/{len(manifest["jobs"])} {job["resource"]} frame{job["frame"]} {counts}', flush=True)
    save(BASE / 'run.json', {'status': 'complete', 'model': info, 'sourceManifestSHA256': digest(manifest_file),
                           'totalJobs': len(manifest['jobs']), **counts})
    gallery(manifest)


def gallery(manifest):
    rows = []
    for case in manifest['cases']:
        frames = []
        xs = [f['metadata']['x'] for f in case['frames']]; ys = [f['metadata']['y'] for f in case['frames']]
        x0,y0 = min(xs),min(ys)
        width = max(f['metadata']['x'] + next(j['size'][0] for j in manifest['jobs'] if j['id']==f['job']) for f in case['frames'])-x0
        height = max(f['metadata']['y'] + next(j['size'][1] for j in manifest['jobs'] if j['id']==f['job']) for f in case['frames'])-y0
        for frame in case['frames']:
            ticks = frame['metadata'].get('durationTicks')
            frames.append({'job': frame['job'], 'index': frame['index'], 'x':frame['metadata']['x']-x0,'y':frame['metadata']['y']-y0,
                           'ms':max(1,ticks)*41 if isinstance(ticks,int) else 1000})
        rows.append({'id':case['id'],'resource':case['resource'],'actor':case['actor'],'upper':case['remove64'],
                     'width':width,'height':height,'frames':frames})
    page = '''<!doctype html><html lang="en"><meta charset="utf-8"><meta name="viewport" content="width=device-width"><title>Private Scene1002 sprite baselines</title><style>body{background:#252830;color:#eee;font:16px sans-serif;margin:24px}article{margin:20px 0;padding:16px;background:#343840}canvas{max-width:100%;max-height:440px;object-fit:contain;background:#5a5a62}a{color:#9cf}</style><h1>Second-room sprite animation baselines</h1><p>Original / frame-wise RealESRNet x4. Provisional visual tests, not final animation approval. Exact frame IDs/ticks and palette retained; fixed anchor preview, no gameplay scripts. Upper variants remove index64 only for main Klaymen.</p><a href="manifest.json">Source manifest</a><button id="pause">Pause / play</button>'''
    if (BASE / 'backgrounds.json').exists():
        page += '<p><a href="backgrounds/gemini.png">User-provided Gemini background, 2560x1920</a></p>'
    for row in rows:
        page += f'<article><h2>{html.escape(row["actor"])} {row["resource"]} {"upper" if row["upper"] else "normal"}</h2><p>{len(row["frames"])} frames, intrinsic canvas; capacity/state variants remain in metadata.</p><canvas id="{row["id"]}" width="{row["width"]*8+12}" height="{row["height"]*4}"></canvas></article>'
    page += '<script>const rows='+json.dumps(rows)+''';let paused=false;document.getElementById('pause').onclick=()=>paused=!paused;
const observer=new IntersectionObserver(entries=>entries.forEach(e=>e.target.dispatchEvent(new CustomEvent('visibility',{detail:e.isIntersecting}))));
window.room2Players={};
for(const r of rows){
  const c=document.getElementById(r.id),ctx=c.getContext('2d'),width=r.width*8+12,height=r.height*4;
  c.style.width='100%';c.style.aspectRatio=width+'/'+height;
  const p={visible:false,index:0,cache:new Map()};window.room2Players[r.id]=p;let last=0;
  const imagePair=i=>{if(!p.cache.has(i)){const f=r.frames[i],a=new Image,b=new Image;a.src='inputs/'+f.job+'.png';b.src='neural/'+f.job+'.png';p.cache.set(i,[a,b])}const pair=p.cache.get(i);p.cache.delete(i);p.cache.set(i,pair);while(p.cache.size>4)p.cache.delete(p.cache.keys().next().value);return pair};
  c.addEventListener('visibility',e=>{p.visible=e.detail;last=performance.now();if(p.visible){c.width=width;c.height=height}else{p.cache.clear();c.width=1;c.height=1}});
  function tick(t){if(p.visible){if(!paused&&t-last>=r.frames[p.index].ms){p.index=(p.index+1)%r.frames.length;last=t}const f=r.frames[p.index],[a,b]=imagePair(p.index);imagePair((p.index+1)%r.frames.length);imagePair((p.index+2)%r.frames.length);ctx.clearRect(0,0,c.width,c.height);ctx.imageSmoothingEnabled=false;if(a.complete&&a.naturalWidth)ctx.drawImage(a,f.x*4,f.y*4,a.width*4,a.height*4);if(b.complete&&b.naturalWidth)ctx.drawImage(b,r.width*4+12+f.x*4,f.y*4)}requestAnimationFrame(tick)}
  requestAnimationFrame(tick);observer.observe(c)
}
</script></html>'''
    (BASE / 'index.html').write_text(page)


def verify():
    manifest = json.loads((BASE / 'manifest.json').read_text())
    run = json.loads((BASE / 'run.json').read_text())
    assert run['status'] == 'complete' and run['sourceManifestSHA256'] == digest(BASE / 'manifest.json')
    for job in manifest['jobs']:
        source = BASE / job['file']; file = BASE / 'neural' / (job['id']+'.png')
        origin = json.loads((BASE / 'origins' / (job['id']+'.json')).read_text())
        assert digest(source) == job['sha256'] == origin['inputSHA256']
        with Image.open(source) as image:
            assert fingerprint(image) == job['id']
        assert digest(file) == origin['outputSHA256']
        with Image.open(file) as image:
            assert image.mode=='RGBA' and list(image.size)==[v*4 for v in job['size']]
    assert len({c['resource'] for c in manifest['cases'] if c['actor']=='Klaymen'})==35
    for case in manifest['cases']:
        if case['actor']!='Klaymen': assert not case['remove64']
        if case['actor']=='outside-door': assert [f['index'] for f in case['frames']]==[19]
    result={'scene':'Scene1002','verifiedNeuralJobs':len(manifest['jobs']),
              'verifiedContexts':len(manifest['cases']),'originalFrameMetadataRetained':True,'enabledInGame':False}
    if (BASE / 'backgrounds.json').exists():
        background = json.loads((BASE / 'backgrounds.json').read_text())['gemini']
        assert digest(ROOT / background['source']) == background['sourceSHA256']
        assert digest(BASE / background['file']) == background['sha256']
        with Image.open(BASE / background['file']) as image:
            assert image.size == (2560,1920)
        result['verifiedGeminiBackground'] = True
    save(BASE / 'verification.json',result); print(json.dumps(result,indent=2))


if __name__=='__main__':
    parser=argparse.ArgumentParser(); group=parser.add_mutually_exclusive_group(required=True)
    group.add_argument('--prepare',action='store_true');group.add_argument('--run',action='store_true');group.add_argument('--verify',action='store_true')
    group.add_argument('--background',type=Path)
    group.add_argument('--gallery',action='store_true')
    args=parser.parse_args()
    if args.prepare:prepare()
    elif args.run:run()
    elif args.background:prepare_background(args.background)
    elif args.gallery:gallery(json.loads((BASE / 'manifest.json').read_text()))
    else:verify()

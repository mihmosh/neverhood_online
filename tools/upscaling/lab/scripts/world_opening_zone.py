#!/usr/bin/env python3
"""One bounded Module2300 initial-state outdoor zone, using cached pixels only."""
import os
for key in ('OMP_NUM_THREADS', 'MKL_NUM_THREADS', 'OPENBLAS_NUM_THREADS', 'NUMEXPR_NUM_THREADS'):
    os.environ[key] = '2'
os.environ.update(HF_HUB_OFFLINE='1', HF_HUB_DISABLE_TELEMETRY='1')
import argparse
import hashlib
import html
import json
from pathlib import Path
import shutil
import subprocess
import sys
import time
import uuid

ROOT = Path(__file__).resolve().parents[1]
CACHE = ROOT / 'data/world-reconstruction/game-frames-20261024T101550Z-ce37b38c'
LISTS = ['004b67b8', '004b67e8', '004b6878', '004b68a8']
REFERENCE = '4681889a222e533a7dae88acefae606b670331a878c589fddf56f78643d4809b'


def save(path, obj):
    path.write_text(json.dumps(obj, indent=2, allow_nan=False) + '\n')


def record_visual_assessment(output):
    """Record the observed failure honestly without changing or rerunning geometry."""
    assessment = ('PARTIAL / INCOHERENT: the initial-camera mesh render has substantial holes '
                  'and misaligned or occluding surfaces. This is not a successfully reconstructed '
                  'coherent courtyard map. Raw joint estimates and actual mesh are retained for inspection.')
    page = output/'index.html'
    text = page.read_text()
    text = text.replace('<h2>Initial Reference', '<p style="color:#ffc3a1"><strong>'+assessment+'</strong></p><h2>Initial Reference', 1)
    page.write_text(text)
    report = json.loads((output/'fusion.json').read_text())
    report.update(status='completed_partial_incoherent', visualAssessment=assessment)
    save(output/'fusion.json', report)


def select(output, strategy='connected'):
    import numpy as np
    from PIL import Image
    from world_neighborhood import read_navigation
    tables = read_navigation(ROOT.parents[2] / 'web/public/runtime/neverhood.dat')
    refs = {}
    for scene, lid in enumerate(LISTS):
        for row in tables[lid]:
            for field in ('fileHash', 'left', 'right', 'middle'):
                h = row[field]
                if h != '00000000':
                    refs.setdefault(h, []).append(dict(scene=scene, listId=lid, field=field, orientation=row['index'], middleFlag=row['middleFlag']))
    queue = [json.loads(line) for line in (CACHE / 'ready-queue.jsonl').open()]
    videos = []
    candidates = {}
    for entry in queue:
        hashes = sorted(set(entry['resourceHashes']) & refs.keys())
        if not hashes:
            continue
        videos.append(dict(resourceHashes=hashes, report=entry['report'], references={h: refs[h] for h in hashes}, state='Module2300 initial, wall unbroken', samples=entry['samples']))
        for s in entry['samples']:
            key = (s['rgb_sha256'], tuple(s['native_wh']))
            item = candidates.setdefault(key, dict(sample=s, aliases=[], groups=set()))
            for h in hashes:
                item['aliases'].append(dict(sourceClipHash=h, sourceVideoFrame=s['frame'], source_id=s['source_id'], pts_time=s.get('pts_time'), references=refs[h]))
                for ref in refs[h]:
                    kind = 'held' if ref['field'] == 'fileHash' else 'walk' if ref['field'] == 'middle' else 'turn'
                    # Walk coverage must include an intermediate view, not only clip endpoints.
                    if kind != 'walk' or s not in (entry['samples'][0], entry['samples'][-1]):
                        item['groups'].add((ref['scene'], kind))
    found = {h for v in videos for h in v['resourceHashes']}
    if found != set(refs):
        raise ValueError(f'Missing allowed videos: {sorted(set(refs)-found)}')
    items = list(candidates.values())
    reference = next(i for i in items if i['sample']['content_key'] == REFERENCE)
    for item in items:
        with Image.open(item['sample']['path']) as image:
            item['descriptor'] = np.asarray(image.convert('RGB').resize((32, 24)), dtype=np.float32).ravel()/255
    if strategy=='connected':
        from world_opening_select import connected_choice
        chosen, selection_report=connected_choice(items,reference,24)
        save(output/'selection-report.json',selection_report)
    else:
        chosen = [reference]
    # Six quota slots per node: two held, two walk intermediates, two turns.
    for repeat in range(2 if strategy=='diverse' else 0):
        for kind in ('held', 'walk', 'turn'):
            for scene in range(4):
                pool = [i for i in items if (scene, kind) in i['groups'] and all(i is not c for c in chosen)]
                if not pool or len(chosen) >= 24:
                    continue
                best = max(pool, key=lambda i: min(float(np.mean((i['descriptor']-c['descriptor'])**2)) for c in chosen))
                chosen.append(best)
    while strategy=='diverse' and len(chosen) < min(24, len(items)):
        pool = [i for i in items if all(i is not c for c in chosen)]
        chosen.append(max(pool, key=lambda i: min(float(np.mean((i['descriptor']-c['descriptor'])**2)) for c in chosen)))
    images = output / 'sources'
    images.mkdir()
    samples = []
    for index, item in enumerate(chosen):
        s = item['sample']
        original = Path(s['path'])
        assert hashlib.sha256(original.read_bytes()).hexdigest() == s['png_sha256']
        with Image.open(original) as image:
            pixels = np.asarray(image.convert('RGB'))
        assert list(pixels.shape[1::-1]) == s['native_wh']
        assert hashlib.sha256(pixels.tobytes()).hexdigest() == s['rgb_sha256']
        aliases = item['aliases']
        primary = next((a for a in aliases if a['sourceClipHash'] == '2028a041'), aliases[0]) if index == 0 else aliases[0]
        name = f"{primary['sourceClipHash']}-frame-{primary['sourceVideoFrame']:04d}-{s['content_key'][:10]}.png"
        shutil.copyfile(original, images / name)
        samples.append(dict(sourceFrame=1000+index, sourceClipHash=primary['sourceClipHash'], sourceVideoFrame=primary['sourceVideoFrame'], file='sources/'+name, aliases=aliases, coverageGroups=sorted(item['groups']), cache=s, sha256=s['png_sha256']))
    manifest = dict(scope='ONE ZONE: connected first outdoor courtyard, multiple positions, Module2300 normal initial state', state='wall unbroken; all four initial navigation nodes; static area, no actor scope', allowedListIds=LISTS, nodes=[dict(scene=i, listId=lid, rows=tables[lid]) for i,lid in enumerate(LISTS)], allowedVideoHashes=sorted(refs), excluded=['004b68f0 wall-broken variant', 'scene4 cutscene 20080a0b', 'ALL other modules including Module2600'], videos=videos, samples=samples, referenceFrame=1000, referenceNativeWH=[320,240], selection=strategy, uniqueCandidateViews=len(items))
    save(output/'zone-scope.json', manifest)
    return manifest


def gpu(output,size=336):
    import numpy as np
    import torch
    from PIL import Image
    import world_gpu
    from torch.nn.attention import SDPBackend, sdpa_kernel
    manifest = json.loads((output/'zone-scope.json').read_text())
    model, report = world_gpu.load_gpu_model()
    from mapanything.utils.image import load_images
    paths = [str(output/s['file']) for s in manifest['samples']]
    views = load_images(paths, resize_mode='longest_side', size=size, norm_type='dinov2', patch_size=14)
    h,w = views[0]['img'].shape[-2:]
    assert h*4==w*3 and len(views) <= 24
    torch.cuda.reset_peak_memory_stats()
    started = time.monotonic()
    print('ONE JOINT FORWARD', len(views), h,w, flush=True)
    with torch.inference_mode(), sdpa_kernel(SDPBackend.EFFICIENT_ATTENTION):
        predictions = model.infer(views, memory_efficient_inference=True, minibatch_size=1, use_amp=True, amp_dtype='fp16', apply_mask=False, mask_edges=False, use_multiview_confidence=False)
    torch.cuda.synchronize()
    arrays = {key: np.concatenate([p[key].detach().cpu().numpy() for p in predictions], axis=0) for key,value in predictions[0].items() if torch.is_tensor(value)}
    resolution=world_gpu.baseline.resolution_geometry([320,240],[w,h])
    interpolation=Image.Resampling.BICUBIC if resolution['interpolation']=='BICUBIC' else Image.Resampling.LANCZOS
    arrays['rgb'] = np.stack([np.asarray(Image.open(p).convert('RGB').resize((w,h), interpolation)) for p in paths])
    # Pure-black native voids are masked only for fusion, never in source/model input.
    arrays['fusion_observed_mask'] = np.stack([np.asarray(Image.fromarray((np.asarray(Image.open(p).convert('RGB')).max(-1)>0).astype(np.uint8)*255).resize((w,h), Image.Resampling.NEAREST))>0 for p in paths])
    arrays['source_frames'] = np.array([s['sourceFrame'] for s in manifest['samples']], np.int32)
    arrays['source_clip_hashes'] = np.array([s['sourceClipHash'] for s in manifest['samples']])
    arrays['source_video_frames'] = np.array([s['sourceVideoFrame'] for s in manifest['samples']], np.int32)
    np.savez_compressed(output/'predictions.npz', **arrays)
    report.update(status='completed', mode='train', samples=manifest['samples'], forward_seconds=time.monotonic()-started, resolution=dict(resolution,size=size), raw_shapes={k:list(v.shape) for k,v in arrays.items()}, cuda_peak_allocated_bytes=torch.cuda.max_memory_allocated(), camera_claim='All poses/intrinsics estimated, arbitrary scale, no metric GT', joint_views=len(views))
    save(output/'run.json', report)
    print('RAW_READY', output/'predictions.npz', flush=True)


def fusion(output,support_relative=0.):
    import numpy as np
    import cv2
    import open3d as o3d
    from world_tsdf import fuse, best_view_colors, geometry_stats
    from world_render_check import source_cameras, write_viewer
    from world_neural_surface import rasterize
    cv2.setNumThreads(2)
    manifest = json.loads((output/'zone-scope.json').read_text())
    with np.load(output/'predictions.npz', allow_pickle=False) as archive:
        a = {k:archive[k] for k in archive.files}
    expected=[s['sourceFrame'] for s in manifest['samples']]
    actual=a['source_frames'].tolist()
    if len(actual)!=len(set(actual)) or set(actual)!=set(expected):raise ValueError('Prediction/view identity mismatch')
    order=[actual.index(frame) for frame in expected]
    a={k:v[order] if v.ndim and v.shape[0]==len(actual) else v for k,v in a.items()}
    depths = a['depth_z'][...,0].copy()
    rgb,K,poses = [a[k] for k in ('rgb','intrinsics','camera_poses')]
    height,width=rgb.shape[1:3]
    observed=a.get('fusion_observed_mask',np.any(rgb>0,axis=-1))
    depths[~observed] = 0
    valid = depths[np.isfinite(depths)&(depths>0)]
    voxel = 1.5*float(np.median(valid)/np.median(K[:,[0,1],[0,1]]))
    vertices,colors,faces,report = fuse(depths,rgb,K,poses,voxel,float(valid.max()*1.00001),support_sampling='bilinear-inverse',support_relative=support_relative)
    colors,provenance = best_view_colors(vertices,faces,colors,depths,rgb,K,poses,voxel)
    np.savez_compressed(output/'color-provenance.npz', **provenance)
    np.savez_compressed(output/'mesh.npz', vertices=vertices,colors=colors,faces=faces)
    mesh = o3d.geometry.TriangleMesh(o3d.utility.Vector3dVector(vertices),o3d.utility.Vector3iVector(faces))
    mesh.vertex_colors = o3d.utility.Vector3dVector(colors.astype(float)/255)
    mesh.compute_vertex_normals()
    o3d.io.write_triangle_mesh(str(output/'scene.ply'),mesh,write_ascii=True)
    o3d.io.write_triangle_mesh(str(output/'scene.obj'),mesh,write_vertex_colors=True)
    inverse = np.linalg.inv(poses[0])
    local = vertices@inverse[:3,:3].T+inverse[:3,3]
    cameras = source_cameras(poses,K,manifest['samples'],0,[width,height])
    write_viewer(output,local,colors,faces,title='ONE ZONE / Opening Outdoor Courtyard',note='Four initial Module2300 nodes, multiple source positions. Estimated cameras and arbitrary scale. Unknown holes remain open; no invented backs or black void walls.',intrinsics=K[0],image_wh=[width,height],cameras=cameras)
    viewer = (output/'viewer.html').read_text().replace('Excluded Observations','Initial Reference: Source / Mesh Render').replace('Five excluded frames compared with the rendered partial surface','Initial reference source and mesh render').replace('Original / rendered surface / supported overlay. Black in the middle column means missing geometry, not black scenery.','Training reference, not independent validation. Black in render means unknown geometry.')
    (output/'viewer.html').write_text(viewer)
    render,z,_ = rasterize(vertices,colors,faces,K[0],poses[0],(height,width))
    cv2.imwrite(str(output/'initial-render.png'),cv2.cvtColor(render,cv2.COLOR_RGB2BGR))
    cv2.imwrite(str(output/'comparison.png'),cv2.cvtColor(np.hstack((rgb[0],render)),cv2.COLOR_RGB2BGR))
    world_cameras = [dict(sample=s,cam2world=p.tolist(),intrinsics=k.tolist()) for s,p,k in zip(manifest['samples'],poses,K)]
    save(output/'cameras.json',dict(referenceFrame=1000, convention='cam2world, +Z forward, +X right, +Y down',processed_wh=[width,height],cameras=world_cameras))
    tiles=[]
    for s in manifest['samples']:
        im=cv2.imread(str(output/s['file']))
        tile=cv2.copyMakeBorder(im,0,30,0,0,cv2.BORDER_CONSTANT)
        cv2.putText(tile,f"{s['sourceClipHash']} f{s['sourceVideoFrame']} / {s['sourceFrame']}",(5,260),cv2.FONT_HERSHEY_SIMPLEX,.42,(255,255,255),1)
        tiles.append(tile)
    while len(tiles)%4: tiles.append(np.zeros_like(tiles[0]))
    cv2.imwrite(str(output/'contacts.png'),np.vstack([np.hstack(tiles[i:i+4]) for i in range(0,len(tiles),4)]))
    save(output/'fusion.json',dict(status='completed_partial_unvalidated',method='One observed-Z TSDF, factor1.5, best-view colors, bilinear-inverse support',voxel_length=voxel,fusion=report,geometry=geometry_stats(vertices,colors,faces,voxel),referenceRasterCoverage=float(np.isfinite(z).mean()),estimatedCameraCenters=poses[:,:3,3].tolist(),cameraCenterDiameter=float(np.linalg.norm(poses[:,None,:3,3]-poses[None,:,:3,3],axis=-1).max()),limitations='Neural joint estimates are not ground truth. May contain cross-view inconsistency. No claim of complete or metrically correct zone; inspect actual mesh.'))
    cards=''.join(f'<figure><a href="{html.escape(s["file"])}"><img loading="lazy" src="{html.escape(s["file"])}"></a><figcaption>{s["sourceClipHash"]} / frame {s["sourceVideoFrame"]} / logical {s["sourceFrame"]}<br>{html.escape(str(s["coverageGroups"]))}</figcaption></figure>' for s in manifest['samples'])
    (output/'index.html').write_text(f'''<!doctype html><html lang="en"><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>ONE ZONE: Opening Courtyard</title><style>body{{background:#191c18;color:#eeeadd;font:16px system-ui;margin:24px auto;max-width:1280px;padding:0 16px}}a{{color:#c2dda6}}img{{max-width:100%;height:auto}}.grid{{display:grid;grid-template-columns:repeat(auto-fit,minmax(260px,1fr));gap:16px}}figure{{margin:0}}figcaption{{font-size:12px}}iframe{{width:100%;height:80vh;border:1px solid #68775d}}</style><h1>ONE ZONE: Opening Outdoor Courtyard</h1><p>Module2300 normal initial state. Four connected nodes: exit, yard, scene2, unbroken waterfall. Multiple camera positions, walking and turning coverage. Not all game. No other modules.</p><p>One joint 24-view MapAnything Apache pass at 224x168, one TSDF surface. Estimated arbitrary-scale geometry, not metric ground truth. Partial and unvalidated: unknown holes stay open.</p><p><a href="scene.ply">PLY mesh</a> | <a href="scene.obj">OBJ mesh</a> | <a href="mesh.npz">Mesh arrays</a> | <a href="predictions.npz">Raw depth/cameras/RGB</a> | <a href="zone-scope.json">Exact scope and provenance</a> | <a href="fusion.json">Fusion metrics</a></p><h2>Initial Reference 2028a041 / logical 1000</h2><p>Native source, unchanged 320x240; model/render only 224x168.</p><img src="{manifest['samples'][0]['file']}" width="320" height="240" alt="Native initial reference"><img src="initial-render.png" width="224" height="168" alt="Actual mesh render from initial estimated camera"><h2>Actual 3D Mesh</h2><p><a href="viewer.html" target="_blank">Open interactive surface viewer</a></p><details><summary>Load interactive 3D viewer</summary><iframe loading="lazy" src="viewer.html" title="Opening zone actual 3D mesh"></iframe></details><h2>All Selected Positions ({len(manifest['samples'])})</h2><a href="contacts.png">Full native contact sheet</a><div class="grid">{cards}</div></html>''')
    page=output/'index.html'
    page.write_text(page.read_text().replace('One joint 24-view MapAnything Apache pass at 224x168',f'One joint {len(manifest["samples"])}-view MapAnything Apache pass at {width}x{height}').replace('model/render only 224x168',f'model/render {width}x{height}').replace('width="224" height="168"',f'width="{width}" height="{height}"'))
    from world_flight_viewer import export_viewer,update_index
    export_viewer(output,initial_frame=1000)
    update_index(output)
    print('MAP_READY',output/'index.html',flush=True)


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--stage',choices=['select','gpu','fusion'])
    parser.add_argument('--output',type=Path)
    parser.add_argument('--size',type=int,choices=[224,336],default=336)
    parser.add_argument('--selection',choices=['connected','diverse'],default='connected')
    parser.add_argument('--fusion-from',type=Path,help='New fusion branch reusing an existing local-zone prediction archive')
    parser.add_argument('--geometry-from',type=Path,help='Replace geometry with a calibrated archive for exactly the same selected views')
    parser.add_argument('--support-relative',type=float,default=0.)
    args=parser.parse_args()
    if args.geometry_from and not args.fusion_from:parser.error('--geometry-from requires --fusion-from')
    if args.stage:
        if args.stage=='select':return select(args.output,args.selection)
        return gpu(args.output,args.size) if args.stage=='gpu' else fusion(args.output,args.support_relative)
    output=ROOT/'data/world-reconstruction'/('opening-zone-'+time.strftime('%Y%m%dT%H%M%SZ',time.gmtime())+'-'+uuid.uuid4().hex[:8])
    output.mkdir()
    print('OUTPUT',output,flush=True)
    if args.fusion_from:
        previous=json.loads((args.fusion_from/'zone-scope.json').read_text())
        if set(previous['allowedListIds'])!=set(LISTS):raise ValueError('Only this opening zone can be reused')
        shutil.copytree(args.fusion_from/'sources',output/'sources')
        for filename in ('zone-scope.json','run.json','predictions.npz','selection-report.json'):
            if (args.fusion_from/filename).exists():shutil.copy2(args.fusion_from/filename,output/filename)
        if args.geometry_from:
            for filename in ('predictions.npz','run.json'):
                shutil.copy2(args.geometry_from/filename,output/filename)
            save(output/'camera-optimization.json',dict(source=str(args.geometry_from.resolve()),
                calibrated_predictions_sha256=hashlib.sha256((args.geometry_from/'predictions.npz').read_bytes()).hexdigest(),
                claim='Feature-SfM camera estimates with calibrated neural depth priors; not raw neural poses, scale remains arbitrary'))
        save(output/'fusion-branch.json',dict(source=str(args.fusion_from.resolve()),support_relative=args.support_relative,
            source_predictions_sha256=hashlib.sha256((args.fusion_from/'predictions.npz').read_bytes()).hexdigest(),
            purpose='Removal-only support uncertainty experiment; no new neural predictions or invented geometry'))
        stages=[('fusion','tsdf-py312',180)]
    else:
        select(output,args.selection)
        stages=[('gpu','map-anything-gpu-py312',240),('fusion','tsdf-py312',180)]
    for stage,env,cap in stages:
        subprocess.run([str(ROOT/'data'/env/'bin/python'),str(Path(__file__).resolve()),'--stage',stage,'--output',str(output),'--size',str(args.size),'--support-relative',str(args.support_relative)],check=True,timeout=cap)
    print('INDEX',output/'index.html',flush=True)
    print('URL http://localhost:8766/'+output.name+'/index.html',flush=True)


if __name__=='__main__':
    main()

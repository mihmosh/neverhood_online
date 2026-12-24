#!/usr/bin/env python3
"""Render a partial colored mesh into excluded observations without modifying geometry."""
import argparse
import hashlib
from html import escape
import json
from pathlib import Path
import time
import uuid

import cv2
import numpy as np


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def native_intrinsics(intrinsics, processed_wh, native_wh):
    sx, sy = np.asarray(native_wh, dtype=float) / processed_wh
    return np.array([[sx, 0, (sx-1)/2], [0, sy, (sy-1)/2], [0, 0, 1]]) @ intrinsics


def orbit_camera(camera, pivot_world, degrees):
    angle = np.deg2rad(degrees)
    c, s = np.cos(angle), np.sin(angle)
    rotation = np.array([[c, 0, -s], [0, 1, 0], [s, 0, c]])
    R, t = np.asarray(camera['R']), np.asarray(camera['t'])
    pivot = R @ pivot_world + t
    return dict(R=rotation @ R, t=rotation @ t + pivot-rotation @ pivot, K=camera['K'])


def source_cameras(poses, intrinsics, samples, reference, image_wh):
    cameras=[]
    for i,(pose,K,sample) in enumerate(zip(poses,intrinsics,samples)):
        if i==reference:
            continue
        R=pose[:3,:3].astype(float).T
        clip=sample.get('sourceClipHash','020c1001')
        frame=sample.get('sourceVideoFrame',sample['sourceFrame'])
        cameras.append(dict(label=f'{clip} / frame {frame}',intrinsics=K.tolist(),image_wh=list(image_wh),
                            R=(R@poses[reference,:3,:3]).tolist(),
                            t=(R@(poses[reference,:3,3]-pose[:3,3])).tolist()))
    return cameras


def read_surface(path):
    with path.open() as stream:
        if stream.readline().strip() != 'ply' or stream.readline().strip() != 'format ascii 1.0':
            raise ValueError('Expected ASCII PLY')
        counts = {}
        for line in stream:
            words = line.split()
            if words[:1] == ['element']:
                counts[words[1]] = int(words[2])
            if words == ['end_header']:
                break
        vertices = np.array([[float(v) for v in stream.readline().split()]
                             for _ in range(counts['vertex'])])
        faces = []
        for _ in range(counts.get('face', 0)):
            values = [int(v) for v in stream.readline().split()]
            if len(values) != 4 or values[0] != 3:
                raise ValueError('Expected triangular faces')
            faces.append(values[1:])
    if vertices.ndim != 2 or vertices.shape[1] != 6:
        raise ValueError('Expected XYZ RGB vertices')
    return vertices[:, :3], vertices[:, 3:], np.asarray(faces, dtype=int).reshape(-1, 3)


def render(vertices, colors, faces, camera, size):
    width, height = size
    local = vertices @ np.asarray(camera['R']).T + np.asarray(camera['t'])
    projected = local @ np.asarray(camera['K']).T
    xy = projected[:, :2] / np.where(projected[:, 2:] > 1e-8, projected[:, 2:], 1e-8)
    zbuffer = np.full((height, width), np.inf)
    image = np.zeros((height, width, 3), np.uint8)
    for face in faces:
        if np.any(local[face, 2] <= 1e-8):
            continue
        p = xy[face]
        x0, y0 = np.maximum(np.ceil(p.min(0)-1e-7).astype(int), [0, 0])
        x1, y1 = np.minimum(np.floor(p.max(0)+1e-7).astype(int), [width-1, height-1])
        if x1 < x0 or y1 < y0:
            continue
        a, b, c = p
        determinant = (b[1]-c[1])*(a[0]-c[0]) + (c[0]-b[0])*(a[1]-c[1])
        if abs(determinant) < 1e-9:
            continue
        yy, xx = np.mgrid[y0:y1+1, x0:x1+1]
        w0 = ((b[1]-c[1])*(xx-c[0]) + (c[0]-b[0])*(yy-c[1])) / determinant
        w1 = ((c[1]-a[1])*(xx-c[0]) + (a[0]-c[0])*(yy-c[1])) / determinant
        weights = np.stack((w0, w1, 1-w0-w1), -1)
        inside = np.all(weights >= -1e-7, axis=-1)
        reciprocal = weights / local[face, 2]
        denominator = reciprocal.sum(-1)
        depth = np.divide(1., denominator, out=np.full_like(denominator, np.inf), where=denominator > 0)
        region = zbuffer[y0:y1+1, x0:x1+1]
        visible = inside & (depth < region)
        rgb = np.einsum('...i,ij->...j', reciprocal, colors[face])
        rgb = np.divide(rgb, denominator[..., None], out=np.zeros_like(rgb), where=denominator[..., None] > 0)
        region[visible] = depth[visible]
        image[y0:y1+1, x0:x1+1][visible] = np.clip(np.rint(rgb[visible]), 0, 255).astype(np.uint8)
    return image, np.isfinite(zbuffer)


def write_viewer(output, vertices, colors, faces, title='First Partial Surface',
                 note='Observed surface patches, not a complete world. Unknown calibration; arbitrary scale. Holes are intentionally preserved.',
                 intrinsics=None, image_wh=None, cameras=None):
    payload = json.dumps({'vertices': vertices.ravel().tolist(),
                          'colors': colors.ravel().tolist(), 'faces': faces.ravel().tolist(),
                          'intrinsics': np.asarray(intrinsics).tolist() if intrinsics is not None else None,
                          'image_wh': list(image_wh) if image_wh is not None else None,
                          'cameras': cameras or []}, separators=(',', ':'))
    html = '''<!doctype html><html lang="en"><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Neverhood | VIEW_TITLE</title><style>
*{box-sizing:border-box}body{margin:0;background:#171916;color:#eee9da;font:14px system-ui,sans-serif}header{padding:18px 24px;border-bottom:1px solid #45493d}h1{font-size:22px;margin:0 0 8px}p{margin:6px 0;color:#c3c6b4}button,a,select{color:inherit}button,select{border:1px solid #777e66;background:#30362a;padding:8px 14px;margin:10px 8px 0 0;cursor:pointer;max-width:100%}a{display:inline-block;margin-left:12px}canvas{display:block;width:100%;height:70vh;touch-action:none}section{padding:20px 24px}img{max-width:100%;height:auto}#error{color:#ffbd99}</style>
<header><h1>Neverhood / VIEW_TITLE</h1><p>VIEW_NOTE</p><p id="counts"></p><button id="surface">Surface</button><button id="points">Points</button><button id="reset">Reset View</button><select id="camera" aria-label="Source camera"></select><a href="comparison.png">Frame comparison</a><p>Drag to orbit. Scroll or pinch to zoom.</p><p id="error"></p></header><canvas></canvas>
<section><h2>Excluded Observations</h2><p>Original / rendered surface / supported overlay. Black in the middle column means missing geometry, not black scenery.</p><img src="comparison.png" alt="Five excluded frames compared with the rendered partial surface"></section>
<script>const data=PAYLOAD,c=document.querySelector('canvas'),gl=c.getContext('webgl');
document.querySelector('#counts').textContent=`${data.vertices.length/3} vertices / ${data.faces.length/3} triangles`;
if(!gl){document.querySelector('#error').textContent='WebGL unavailable. The comparison below remains available.'}else{
const ext=gl.getExtension('OES_element_index_uint');
function shader(type,source){const s=gl.createShader(type);gl.shaderSource(s,source);gl.compileShader(s);if(!gl.getShaderParameter(s,gl.COMPILE_STATUS))throw Error(gl.getShaderInfoLog(s));return s}
const program=gl.createProgram();gl.attachShader(program,shader(gl.VERTEX_SHADER,'attribute vec3 position;attribute vec3 color;uniform vec3 center;uniform vec3 factor;uniform mat3 rotation;uniform mat3 viewRotation;uniform vec3 viewTranslation;uniform mat4 projection;uniform bool perspective;varying vec3 rgb;void main(){vec3 p=rotation*(position-center);if(perspective)gl_Position=projection*vec4(viewRotation*(p+center)+viewTranslation,1.0);else gl_Position=vec4(p*factor,1.0);gl_PointSize=2.5;rgb=color/255.0;}'));gl.attachShader(program,shader(gl.FRAGMENT_SHADER,'precision mediump float;varying vec3 rgb;void main(){gl_FragColor=vec4(rgb,1.0);}'));gl.linkProgram(program);if(!gl.getProgramParameter(program,gl.LINK_STATUS))throw Error(gl.getProgramInfoLog(program));gl.useProgram(program);
function attribute(name,values){const b=gl.createBuffer();gl.bindBuffer(gl.ARRAY_BUFFER,b);gl.bufferData(gl.ARRAY_BUFFER,new Float32Array(values),gl.STATIC_DRAW);const at=gl.getAttribLocation(program,name);gl.enableVertexAttribArray(at);gl.vertexAttribPointer(at,3,gl.FLOAT,false,0,0)}attribute('position',data.vertices);attribute('color',data.colors);
const n=data.vertices.length/3;const use32=n>65535;if(use32&&!ext)throw Error('32-bit mesh indices unavailable');const indices=use32?new Uint32Array(data.faces):new Uint16Array(data.faces);const index=gl.createBuffer();gl.bindBuffer(gl.ELEMENT_ARRAY_BUFFER,index);gl.bufferData(gl.ELEMENT_ARRAY_BUFFER,indices,gl.STATIC_DRAW);
const center=[0,1,2].map(k=>{const a=[];for(let i=k;i<data.vertices.length;i+=3)a.push(data.vertices[i]);a.sort((a,b)=>a-b);return a[Math.floor(a.length/2)]||0});const radii=[];for(let i=0;i<n;i++)radii.push(Math.hypot(...center.map((v,k)=>data.vertices[3*i+k]-v)));radii.sort((a,b)=>a-b);const radius=radii[Math.floor(radii.length*.95)]||1,maxRadius=radii[radii.length-1]||1;
gl.uniform3fv(gl.getUniformLocation(program,'center'),center);gl.enable(gl.DEPTH_TEST);gl.clearColor(.09,.10,.085,1);let yaw=0,pitch=0,zoom=1,mode='surface';
const cameras=[{label:'Reference camera',intrinsics:data.intrinsics,image_wh:data.image_wh,R:[[1,0,0],[0,1,0],[0,0,1]],t:[0,0,0]},...data.cameras];let cameraIndex=0;const selector=document.querySelector('#camera');cameras.forEach((v,i)=>selector.add(new Option(v.label,String(i))));selector.disabled=cameras.length===1;selector.onchange=()=>{cameraIndex=Number(selector.value);yaw=pitch=0;zoom=1;draw()};
function draw(){const dpr=Math.min(devicePixelRatio,2);c.width=Math.round(c.clientWidth*dpr);c.height=Math.round(c.clientHeight*dpr);gl.viewport(0,0,c.width,c.height);gl.clear(gl.COLOR_BUFFER_BIT|gl.DEPTH_BUFFER_BIT);const a=Math.cos(yaw),b=Math.sin(yaw),s=Math.sin(pitch),t=Math.cos(pitch);gl.uniformMatrix3fv(gl.getUniformLocation(program,'rotation'),false,new Float32Array([a,-s*b,t*b,0,t,s,-b,-s*a,t*a]));gl.uniform3f(gl.getUniformLocation(program,'factor'),.85*zoom/radius/(c.width/c.height),-.85*zoom/radius,.9/maxRadius);const view=cameras[cameraIndex];gl.uniform1i(gl.getUniformLocation(program,'perspective'),view.intrinsics?1:0);const r=view.R;gl.uniformMatrix3fv(gl.getUniformLocation(program,'viewRotation'),false,new Float32Array([r[0][0],r[1][0],r[2][0],r[0][1],r[1][1],r[2][1],r[0][2],r[1][2],r[2][2]]));gl.uniform3fv(gl.getUniformLocation(program,'viewTranslation'),view.t);if(view.intrinsics){const K=view.intrinsics,[w,h]=view.image_wh,aspect=w/h,vw=Math.min(c.width,c.height*aspect),vh=vw/aspect,near=.001,far=Math.max(100,Math.abs(center[2])+maxRadius*10+Math.hypot(...view.t));gl.viewport((c.width-vw)/2,(c.height-vh)/2,vw,vh);const P=[2*K[0][0]/w*zoom,0,0,0,0,-2*K[1][1]/h*zoom,0,0,2*(K[0][2]+.5)/w-1,1-2*(K[1][2]+.5)/h,(far+near)/(far-near),1,0,0,-2*far*near/(far-near),0];gl.uniformMatrix4fv(gl.getUniformLocation(program,'projection'),false,new Float32Array(P));}if(mode==='surface')gl.drawElements(gl.TRIANGLES,indices.length,use32?gl.UNSIGNED_INT:gl.UNSIGNED_SHORT,0);else gl.drawArrays(gl.POINTS,0,n)}
const touches=new Map();let last,pinch;function spacing(){const p=[...touches.values()];return p.length===2?Math.hypot(p[0][0]-p[1][0],p[0][1]-p[1][1]):null}
c.onpointerdown=e=>{c.setPointerCapture(e.pointerId);touches.set(e.pointerId,[e.clientX,e.clientY]);last=[e.clientX,e.clientY];pinch=spacing()};c.onpointermove=e=>{if(!touches.has(e.pointerId))return;touches.set(e.pointerId,[e.clientX,e.clientY]);const d=spacing();if(d&&pinch)zoom=Math.max(.1,Math.min(20,zoom*d/pinch));else if(touches.size===1){yaw+=(e.clientX-last[0])*.008;pitch+=(e.clientY-last[1])*.008}pinch=d;last=[e.clientX,e.clientY];draw()};function release(e){touches.delete(e.pointerId);pinch=null;last=[...touches.values()][0]||null}c.onpointerup=release;c.onpointercancel=release;c.onwheel=e=>{e.preventDefault();zoom=Math.max(.1,Math.min(20,zoom*Math.exp(-e.deltaY*.001)));draw()};document.querySelector('#surface').onclick=()=>{mode='surface';draw()};document.querySelector('#points').onclick=()=>{mode='points';draw()};document.querySelector('#reset').onclick=()=>{yaw=pitch=0;zoom=1;draw()};onresize=draw;draw();window.meshViewer={vertices:n,triangles:indices.length/3};}
</script></html>'''
    (output/'viewer.html').write_text(html.replace('VIEW_TITLE', escape(title))
                                    .replace('VIEW_NOTE', escape(note)).replace('PAYLOAD', payload))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--surface', required=True, type=Path)
    camera_input = parser.add_mutually_exclusive_group(required=True)
    camera_input.add_argument('--base', type=Path, help='Focal folder with cameras.json')
    camera_input.add_argument('--neural-run', type=Path, help='MapAnything run with heldout-evaluation.json')
    parser.add_argument('--neural-evaluation', type=Path, help='Explicit evaluation JSON inside the neural run')
    parser.add_argument('--pilot', type=Path, default=Path(__file__).resolve().parents[1]/'data/locations/mushroom-approach/020c1001')
    args = parser.parse_args()
    if args.neural_evaluation and not args.neural_run:
        parser.error('--neural-evaluation requires --neural-run')
    cv2.setNumThreads(2)
    manifest_path = args.pilot/'manifest.json'
    manifest = json.loads(manifest_path.read_text())
    samples = {s['file']: s for s in manifest['samples']}
    if args.neural_run:
        camera_path = args.neural_evaluation or args.neural_run/'heldout-evaluation.json'
        if not camera_path.resolve().is_relative_to(args.neural_run.resolve()):
            raise ValueError('Evaluation must belong to the selected neural run')
        run_path = args.neural_run/'run.json'
        run = json.loads(run_path.read_text())
        evaluation = json.loads(camera_path.read_text())
        if evaluation['input_run_sha256'] != digest(run_path):
            raise ValueError('Heldout cameras were evaluated against a different run.json')
        K = native_intrinsics(np.asarray(evaluation['intrinsics']),
                              run['resolution']['processed_wh'], run['resolution']['native_wh'])
        cameras = [dict(image=frame['sample']['file'], role='heldout_localization_only',
                        R=frame['world_to_camera_rotation'], t=frame['world_to_camera_translation'],
                        K=K.tolist()) for frame in evaluation['frames'] if frame['localized']]
    else:
        camera_path = args.base/'cameras.json'
        cameras = json.loads(camera_path.read_text())['cameras']
    heldout = [c for c in cameras if c['role'] == 'heldout_localization_only']
    if {samples[c['image']]['sourceFrame'] for c in heldout} != set(range(11, 16)):
        raise ValueError('Expected all five excluded source frames 11..15')
    vertices, colors, faces = read_surface(args.surface)
    root = Path(__file__).resolve().parents[1]/'data/world-reconstruction'
    output = root/('render-check-'+time.strftime('%Y%m%dT%H%M%SZ', time.gmtime())+'-'+uuid.uuid4().hex[:8])
    output.mkdir(mode=0o700)
    inputs = [args.surface, camera_path, manifest_path, Path(__file__)]
    if args.neural_run:
        inputs.append(run_path)
    report = {'private': True, 'surface': str(args.surface.resolve()),
              'base': str(args.base.resolve()) if args.base else None,
              'neural_run': str(args.neural_run.resolve()) if args.neural_run else None,
              'method': 'Perspective-correct RGB triangle rasterization with z-buffer; no geometry or pose fitting',
              'limitations': 'Partial supported coverage only; color agreement is not depth ground truth. Cameras localized separately from excluded observations; not an independent camera-ground-truth test. Unseen holes stay uncovered; no inpainting.',
              'frames': []}
    tiles = []
    for camera in sorted(heldout, key=lambda c: samples[c['image']]['sourceFrame']):
        sample = samples[camera['image']]
        path = args.pilot/'images'/camera['image']
        if digest(path) != sample['sha256']:
            raise ValueError(f'Input hash mismatch: {path}')
        inputs.append(path)
        target = cv2.cvtColor(cv2.imread(str(path)), cv2.COLOR_BGR2RGB)
        height, width = target.shape[:2]
        image, supported = render(vertices, colors, faces, camera, (width, height))
        error = np.abs(image.astype(float)-target.astype(float)).mean(-1)
        values = error[supported]
        row = {'sourceFrame': sample['sourceFrame'], 'file': sample['file'],
               'supported_pixels': int(supported.sum()), 'coverage': float(supported.mean()),
               'supported_rgb_mae_0_255': float(values.mean()) if len(values) else None,
               'supported_rgb_median_absolute_error': float(np.median(values)) if len(values) else None}
        report['frames'].append(row)
        label = f"frame {sample['sourceFrame']:02d}, coverage {100*supported.mean():.1f}%"
        overlay = target.copy()
        overlay[supported] = image[supported]
        tile = np.hstack((target, image, overlay))
        tile = cv2.copyMakeBorder(tile, 24, 0, 0, 0, cv2.BORDER_CONSTANT)
        cv2.putText(tile, label+' | original / rendered / supported overlay', (5, 17), cv2.FONT_HERSHEY_SIMPLEX, .4, (255,255,255), 1)
        tiles.append(tile)
        cv2.imwrite(str(output/f"frame-{sample['sourceFrame']:03d}-render.png"), cv2.cvtColor(image, cv2.COLOR_RGB2BGR))
        cv2.imwrite(str(output/f"frame-{sample['sourceFrame']:03d}-mask.png"), supported.astype(np.uint8)*255)
    cv2.imwrite(str(output/'comparison.png'), cv2.cvtColor(np.vstack(tiles), cv2.COLOR_RGB2BGR))
    if args.neural_run:
        with np.load(args.neural_run/'predictions.npz', allow_pickle=False) as predictions:
            reference = int(np.flatnonzero(predictions['source_frames'] == 16).item())
            poses = predictions['camera_poses']
            calibrations = predictions['intrinsics']
            pose = poses[reference]
            reference_K = calibrations[reference]
        camera_vertices = (vertices-pose[:3,3]) @ pose[:3,:3]
        R = pose[:3,:3].astype(float).T
        reference_camera = dict(R=R, t=-R@pose[:3,3],
                                K=native_intrinsics(reference_K, run['resolution']['processed_wh'],
                                                    run['resolution']['native_wh']))
        report['novel_views'] = []
        for degrees in (-15, 15):
            camera = orbit_camera(reference_camera, np.median(vertices, axis=0), degrees)
            novel, mask = render(vertices, colors, faces, camera, run['resolution']['native_wh'])
            filename = f'novel-{degrees:+03d}.png'
            cv2.imwrite(str(output/filename), cv2.cvtColor(novel, cv2.COLOR_RGB2BGR))
            report['novel_views'].append(dict(degrees=degrees, coverage=float(mask.mean()), file=filename,
                                              ground_truth_available=False))
        write_viewer(output, camera_vertices, colors, faces, title='Dense Neural Scene',
                     note='Dense reconstructed visible surfaces. Neural geometry is inferred, not measured ground truth. Unseen backsides are not recovered.',
                     intrinsics=reference_K, image_wh=run['resolution']['processed_wh'],
                     cameras=source_cameras(poses,calibrations,run['samples'],reference,run['resolution']['processed_wh']))
    else:
        write_viewer(output, vertices, colors, faces)
    report['inputs_sha256'] = {str(path.resolve()): digest(path) for path in inputs}
    (output/'report.json').write_text(json.dumps(report, indent=2, allow_nan=False)+'\n')
    print(json.dumps({'output': str(output), 'frames': report['frames']}, indent=2))


if __name__ == '__main__':
    main()

#!/usr/bin/env python3
"""Export an offline free-flight viewer from a canonical world-space mesh and cameras."""
import argparse
import base64
from html import escape
import json
from pathlib import Path
import shutil

import numpy as np


def _encoded(array, dtype):
    return base64.b64encode(np.asarray(array, dtype=dtype).tobytes()).decode('ascii')


def overview_camera(vertices, center, initial, intrinsics, wh):
    """Face the cloud's broadest plane and fit its visible extent, without transforming geometry."""
    relative = np.asarray(vertices)-center
    covariance = relative.T@relative/max(len(relative), 1)
    _, axes = np.linalg.eigh(covariance)
    forward = axes[:, 0]
    if forward@initial[:3, 2] < 0:
        forward = -forward
    down = initial[:3, 1]-forward*(forward@initial[:3, 1])
    if np.linalg.norm(down) < .25:
        down = axes[:, 1]
    down /= np.linalg.norm(down)
    right = np.cross(down, forward)
    right /= np.linalg.norm(right)
    down = np.cross(forward, right)
    basis = np.column_stack((right, down, forward))
    bounds = np.quantile(np.abs(relative@basis), .995, axis=0)
    distance = max(bounds[0]*2*intrinsics[0, 0]/wh[0], bounds[1]*2*intrinsics[1, 1]/wh[1])*1.15+bounds[2]
    pose = np.eye(4)
    pose[:3, :3] = basis
    pose[:3, 3] = center-forward*max(float(distance), 1e-6)
    return pose


def export_viewer(output, mesh_path=None, cameras_path=None, initial_frame=1000,
                  preserve_orbit=True, title='Module2300 / First Outdoor Zone',warning=None,
                  point_groups=None,point_inputs=None,video_ids=None,point_arrays=None):
    """Write output/viewer.html. Mesh XYZ and cam2world must share WORLD coordinates.

    Defaults: output/mesh.npz (vertices, colors in 0..255, faces) and cameras.json
    (processed_wh, cameras[{sample, cam2world, intrinsics}]). If cameras.json is
    absent, read camera_poses/intrinsics from predictions.npz and samples/resolution
    from run.json. No fitting, axis conversion, normalization or pose rewriting.
    """
    output = Path(output)
    if point_arrays is not None:
        vertices=np.asarray(point_arrays[0],dtype=np.float64)
        colors=np.asarray(point_arrays[1]);faces=np.empty((0,3),dtype=np.uint32)
    else:
        with np.load(mesh_path or output/'mesh.npz', allow_pickle=False) as mesh:
            vertices = np.asarray(mesh['vertices'], dtype=np.float64)
            colors = np.asarray(mesh['colors'])
            faces = np.asarray(mesh['faces'])
    if (vertices.ndim != 2 or vertices.shape[1] != 3 or not len(vertices)
            or not np.isfinite(vertices).all() or colors.shape != vertices.shape
            or not np.isfinite(colors).all() or colors.min() < 0 or colors.max() > 255
            or faces.ndim != 2 or faces.shape[1] != 3
            or not np.issubdtype(faces.dtype, np.integer)
            or (faces.size and (faces.min() < 0 or faces.max() >= len(vertices)))):
        raise ValueError('Expected finite nonempty XYZ, 0..255 RGB, and valid triangle indices')
    camera_path = Path(cameras_path) if cameras_path else output/'cameras.json'
    if camera_path.exists():
        camera_data = json.loads(camera_path.read_text())
    else:
        if cameras_path:
            raise FileNotFoundError(camera_path)
        run = json.loads((output/'run.json').read_text())
        with np.load(output/'predictions.npz', allow_pickle=False) as raw:
            camera_data = dict(processed_wh=run['resolution']['processed_wh'], cameras=[
                dict(sample=s, cam2world=p.tolist(), intrinsics=k.tolist())
                for s, p, k in zip(run['samples'], raw['camera_poses'], raw['intrinsics'])])
    cameras = []
    for camera in camera_data['cameras']:
        pose, K = np.asarray(camera['cam2world']), np.asarray(camera['intrinsics'])
        wh = camera.get('image_wh', camera_data.get('processed_wh'))
        if (pose.shape != (4, 4) or K.shape != (3, 3) or not np.isfinite(pose).all()
                or not np.isfinite(K).all() or K[0, 0] <= 0 or K[1, 1] <= 0
                or not np.allclose(pose[3], [0, 0, 0, 1])
                or not np.allclose(pose[:3, :3].T @ pose[:3, :3], np.eye(3), atol=1e-4)
                or np.linalg.det(pose[:3, :3]) < 0 or not wh or len(wh) != 2 or min(wh) <= 0):
            raise ValueError('Expected calibrated +Z-forward cam2world poses and image_wh')
        sample = camera['sample']
        cameras.append(dict(label=f"{sample['sourceClipHash']} / {sample['sourceVideoFrame']} / logical {sample['sourceFrame']}",
                            frame=sample['sourceFrame'], cam2world=pose.tolist(),
                            intrinsics=K.tolist(), image_wh=wh))
        if camera.get('pinholeFit') is not None:
            cameras[-1]['pinholeFit'] = camera['pinholeFit']
    if not cameras:
        raise ValueError('At least one source camera is required')
    initial = next((i for i, c in enumerate(cameras) if c['frame'] == initial_frame), None)
    if initial is None:
        raise ValueError(f'Initial source frame {initial_frame} is absent')
    # Rebase only GPU storage, not the model or camera poses, to retain float precision.
    center = np.median(vertices, axis=0)
    distances = np.linalg.norm(vertices-center, axis=1)
    radius = max(float(np.quantile(distances, .95)), 1e-6)
    payload = dict(vertices=_encoded(vertices-center, '<f4'), colors=_encoded(colors, 'u1'),
                   faces=_encoded(faces, '<u4'), center=center.tolist(), radius=radius,
                   maxRadius=max(float(distances.max()), radius), initial=initial, cameras=cameras)
    payload['overviewPose'] = overview_camera(vertices, center, np.asarray(cameras[initial]['cam2world']),
        np.asarray(cameras[initial]['intrinsics']), cameras[initial]['image_wh']).tolist()
    if point_groups is not None:
        groups=np.asarray(point_groups)
        if (groups.shape!=(len(vertices),) or not np.issubdtype(groups.dtype,np.integer)
                or groups.min()<0 or groups.max()>=len(point_inputs or []) or not video_ids
                or any(not item.get('videoIds') or not set(item['videoIds']).issubset(video_ids) for item in point_inputs)):
            raise ValueError('Every cloud point must reference a valid input image')
        payload['cloud']=dict(groups=_encoded(groups,'<u4'),inputs=point_inputs,videos=video_ids)
    warning=warning or 'Только первая внешняя зона Module2300, четыре узла. Геометрия неполная и несогласованная; полёт не исправляет дыр и ошибок реконструкции. Масштаб условный.'
    page = TEMPLATE.replace('__TITLE__', escape(title)).replace('__WARNING__',escape(warning)).replace(
        '__DATA__', json.dumps(payload, separators=(',', ':'), allow_nan=False).replace('<', '\\u003c'))
    destination = output/'viewer.html'
    if preserve_orbit and destination.exists() and not (output/'viewer-orbit.html').exists():
        shutil.copy2(destination, output/'viewer-orbit.html')
    if not (output/'viewer-orbit.html').exists():
        page = page.replace('<a href="viewer-orbit.html">Старый orbit viewer</a>', '')
    destination.write_text(page)
    return destination


def update_index(output):
    """Refresh generated verification-page wording without changing geometry claims."""
    path = Path(output)/'index.html'
    text = path.read_text()
    text = text.replace('Open interactive surface viewer', 'Open free-flight viewer / свободный полёт')
    text = text.replace('Load interactive 3D viewer', 'Load free-flight 3D viewer')
    marker = '<h2>Actual 3D Mesh</h2>'
    controls = '<p data-flight-controls>Свободный полёт: клик по сцене, WASD, Q/E или Space/Ctrl вверх/вниз, мышь для обзора, Shift ускоряет, колесо меняет скорость. Esc освобождает мышь; Tab выводит фокус. Сброс и список камер возвращают точную исходную позу. Управление не исправляет ошибки геометрии.</p>'
    if 'data-flight-controls' not in text:
        text = text.replace(marker, marker+controls)
    path.write_text(text)


TEMPLATE = r'''<!doctype html>
<html lang="ru"><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<link rel="icon" href="data:,">
<title>Neverhood | __TITLE__</title>
<style>
[hidden]{display:none!important}
*{box-sizing:border-box}body{margin:0;background:#171916;color:#eee9da;font:14px/1.5 system-ui,sans-serif}header,section{padding:18px clamp(14px,3vw,32px)}header{border-bottom:1px solid #505642}h1{font:26px/1.2 Georgia,serif;margin:0 0 10px}p{margin:6px 0;color:#c3c6b4}.eyebrow{letter-spacing:.16em;text-transform:uppercase;font-size:11px;color:#afb991}.toolbar{display:flex;gap:10px;align-items:end;flex-wrap:wrap;margin:14px 0}label{display:grid;gap:3px;min-width:0}button,select{font:inherit;color:inherit;border:1px solid #777e66;background:#30362a;padding:8px 12px;max-width:100%;border-radius:2px}button{cursor:pointer}select{width:min(100%,370px)}a{color:#c2dda6;margin-right:16px}:focus-visible{outline:3px solid #dce5b6;outline-offset:3px}.stage{position:relative}canvas{display:block;width:100%;height:65vh;height:65svh;min-height:280px;touch-action:none;background:#171916}canvas:focus-visible{outline-offset:-4px}.status{position:absolute;top:12px;left:14px;right:14px;pointer-events:none;font:12px/1.5 ui-monospace,monospace;color:#e5e8cf;text-shadow:0 1px 3px #000;overflow-wrap:anywhere}.cross{position:absolute;top:50%;left:50%;width:12px;height:12px;border:1px solid #c9d4a880;border-radius:50%;pointer-events:none}.warning,#error{color:#efc3a4}img{max-width:100%;height:auto}.touch{display:none;position:absolute;bottom:12px;left:12px;right:12px;gap:8px;justify-content:space-between;pointer-events:none}.pad{display:grid;grid-template-columns:repeat(3,44px);gap:4px;pointer-events:auto}.pad button{padding:8px 0;touch-action:none;user-select:none}.pad button:first-child{grid-column:2}.pad button:nth-child(2){grid-column:1}.vertical{display:flex;align-items:end;gap:6px;pointer-events:auto}.vertical button{touch-action:none;min-width:44px}@media(pointer:coarse){.touch{display:flex}canvas{height:58svh}}@media(max-width:500px){h1{font-size:22px}.toolbar{gap:8px}.toolbar label{width:100%}select{width:100%}}
</style>
<header><p class="eyebrow">Neverhood / наблюдаемая поверхность</p><h1>__TITLE__</h1>
<p class="warning">__WARNING__</p>
<div class="toolbar"><button id="reset">Сброс к начальной камере</button><label>Исходная камера<select id="camera"></select></label><label>Отображение<select id="display"><option value="surface">Поверхность</option><option value="points">Точки</option></select></label></div>
<p id="camera-model" class="warning"></p>
<div class="toolbar" id="cloud-controls" hidden><label>Видео<select id="video-filter" aria-label="Фильтр облака по видео"><option value="">Все выбранные</option></select></label><label>Цвет<select id="point-color"><option value="rgb">Исходные цвета</option><option value="video">Разные цвета роликов</option></select></label><label>Размер точки<input id="point-size" type="range" min="1" max="5" step="0.5" value="2.5"></label><span id="point-count"></span></div>
<p id="help">Клик по сцене: захват мыши. WASD: полёт и шаг вбок; Q / Space: вверх, E / Ctrl: вниз. Мышь: обзор; Shift: ×5; колесо: скорость. Esc: отпустить мышь; Tab: выйти из сцены. Без захвата: тяните мышью. На телефоне: тяните сцену для обзора, кнопки для полёта.</p>
<p id="counts"></p><p id="error" role="alert"></p>
</header>
<div class="stage"><canvas tabindex="0" aria-label="Свободный полёт по 3D-сцене" aria-describedby="help"></canvas><div class="status" id="status" role="status" aria-live="off"></div><span class="cross" aria-hidden="true"></span>
<div class="touch" aria-label="Сенсорное управление"><div class="pad"><button data-move="KeyW" aria-label="Вперёд">W</button><button data-move="KeyA" aria-label="Влево">A</button><button data-move="KeyS" aria-label="Назад">S</button><button data-move="KeyD" aria-label="Вправо">D</button></div><div class="vertical"><button data-move="KeyQ" aria-label="Вверх">↑</button><button data-move="KeyE" aria-label="Вниз">↓</button></div></div></div>
<section><a href="index.html">Проверка и исходные кадры</a><a href="viewer-orbit.html">Старый orbit viewer</a><a href="scene.ply">PLY</a><h2>Исходный кадр / рендер</h2><p>Обучающий ракурс, не независимая проверка. Чёрное в рендере означает неизвестную геометрию.</p><img src="comparison.png" alt="Исходный кадр и рендер неполной сетки"></section>
<script>
'use strict';
const data=__DATA__;
const canvas=document.querySelector('canvas'),status=document.querySelector('#status'),error=document.querySelector('#error');
try {
const gl=canvas.getContext('webgl',{alpha:false,antialias:true});
if(!gl)throw Error('WebGL недоступен; исходные изображения доступны ниже.');
function decode(text,Type){const raw=atob(text),bytes=new Uint8Array(raw.length);for(let i=0;i<raw.length;i++)bytes[i]=raw.charCodeAt(i);return new Type(bytes.buffer)}
const vertices=decode(data.vertices,Float32Array),colors=decode(data.colors,Uint8Array),indices=decode(data.faces,Uint32Array);
if(!gl.getExtension('OES_element_index_uint'))throw Error('WebGL: нужны 32-битные индексы сетки.');
function shader(type,source){const s=gl.createShader(type);gl.shaderSource(s,source);gl.compileShader(s);if(!gl.getShaderParameter(s,gl.COMPILE_STATUS))throw Error(gl.getShaderInfoLog(s));return s}
const program=gl.createProgram();
gl.attachShader(program,shader(gl.VERTEX_SHADER,'attribute vec3 position;attribute vec3 color;uniform mat3 rotation;uniform vec3 camera;uniform mat4 projection;uniform float pointSize;varying vec3 rgb;void main(){gl_Position=projection*vec4(rotation*(position-camera),1.0);gl_PointSize=pointSize;rgb=color;}'));
gl.attachShader(program,shader(gl.FRAGMENT_SHADER,'precision mediump float;varying vec3 rgb;void main(){gl_FragColor=vec4(rgb,1.0);}'));
gl.linkProgram(program);if(!gl.getProgramParameter(program,gl.LINK_STATUS))throw Error(gl.getProgramInfoLog(program));gl.useProgram(program);
function attribute(name,array){const buffer=gl.createBuffer();gl.bindBuffer(gl.ARRAY_BUFFER,buffer);gl.bufferData(gl.ARRAY_BUFFER,array,gl.STATIC_DRAW);const at=gl.getAttribLocation(program,name);gl.enableVertexAttribArray(at);gl.vertexAttribPointer(at,3,gl.FLOAT,false,0,0);return buffer}
attribute('position',vertices);const colorBuffer=attribute('color',Float32Array.from(colors,v=>v/255));
const indexBuffer=gl.createBuffer();gl.bindBuffer(gl.ELEMENT_ARRAY_BUFFER,indexBuffer);gl.bufferData(gl.ELEMENT_ARRAY_BUFFER,indices,gl.STATIC_DRAW);
const uniforms=Object.fromEntries(['rotation','camera','projection'].map(k=>[k,gl.getUniformLocation(program,k)]));
gl.enable(gl.DEPTH_TEST);gl.clearColor(.09,.10,.085,1);
const selector=document.querySelector('#camera'),display=document.querySelector('#display');
if(!indices.length){display.value='points';display.querySelector('[value="surface"]').disabled=true;document.title+=' / Облако точек'}
const pointIndexBuffer=gl.createBuffer();let pointIndices=null,pointSize=2.5;
const cloudGroups=data.cloud?decode(data.cloud.groups,Uint32Array):null;
function cloudColors(){if(!data.cloud)return;const mode=document.querySelector('#point-color').value,selected=document.querySelector('#video-filter').value;const palette=(id)=>{const i=Math.max(0,data.cloud.videos.indexOf(id)),h=i*.61803398875%1;return [0,2/3,1/3].map(k=>.18+.82*Math.max(0,Math.min(1,Math.abs(((h+k)%1)*6-3)-1)))};const rgb=mode==='rgb'?Float32Array.from(colors,v=>v/255):new Float32Array(vertices.length);if(mode!=='rgb'){const perInput=data.cloud.inputs.map(item=>palette(selected||item.videoIds[0]));for(let i=0;i<cloudGroups.length;i++)rgb.set(perInput[cloudGroups[i]],i*3)}gl.bindBuffer(gl.ARRAY_BUFFER,colorBuffer);gl.bufferData(gl.ARRAY_BUFFER,rgb,gl.STATIC_DRAW);requestDraw()}
if(data.cloud){document.querySelector('#cloud-controls').hidden=false;const filter=document.querySelector('#video-filter');data.cloud.videos.forEach(id=>filter.add(new Option(id,id)));filter.onchange=()=>{if(filter.value){const allowed=new Set(data.cloud.inputs.map((g,i)=>g.videoIds.includes(filter.value)?i:-1));const list=[];for(let i=0;i<cloudGroups.length;i++)if(allowed.has(cloudGroups[i]))list.push(i);pointIndices=new Uint32Array(list);gl.bindBuffer(gl.ELEMENT_ARRAY_BUFFER,pointIndexBuffer);gl.bufferData(gl.ELEMENT_ARRAY_BUFFER,pointIndices,gl.STATIC_DRAW)}else pointIndices=null;cloudColors();requestDraw()};document.querySelector('#point-color').onchange=cloudColors;document.querySelector('#point-size').oninput=e=>{pointSize=Number(e.target.value);requestDraw()}}
data.cameras.forEach((v,i)=>selector.add(new Option(v.label,String(i))));
const keys=new Set(),touchKeys=new Map(),movement=new Set(['KeyW','KeyA','KeyS','KeyD','KeyQ','KeyE','Space','ControlLeft','ControlRight','ShiftLeft','ShiftRight']);
let cameraIndex=data.initial,position=[],base=[],yaw=0,pitch=0,speed=data.radius*.2,raf=0,lastTime=0,drag=null,pointerMessage='',drawCount=0;
let viewMatrix=[],projection=[],near=0,far=0,dirty=true,movementSeconds=0;
function multiply(a,b){return a.map((row,i)=>row.map((_,j)=>a[i].reduce((s,v,k)=>s+v*b[k][j],0)))}
function orientation(){const c=Math.cos(yaw),s=Math.sin(yaw),p=Math.sin(pitch),q=Math.cos(pitch);return multiply(base,[[c,s*p,s*q],[0,q,-p],[-s,c*p,c*q]])}
const initialPose=data.cameras[data.initial].cam2world;
const up=initialPose.slice(0,3).map(row=>-row[1]);
function clearInput(){keys.clear();touchKeys.clear();drag=null;lastTime=0;requestDraw()}
 function jump(index){clearInput();cameraIndex=index;selector.value=String(index);const camera=data.cameras[index],pose=camera.cam2world,fit=camera.pinholeFit;document.querySelector('#camera-model').textContent=fit&&Number.isFinite(fit.median_px)?`Проекция камеры приближённая: собственные лучи облака расходятся с pinhole-моделью, медиана ${fit.median_px.toFixed(2)} пикс., p90 ${Number(fit.p90_px).toFixed(2)} пикс. обработанного кадра.`:'';position=pose.slice(0,3).map(r=>r[3]);base=pose.slice(0,3).map(r=>r.slice(0,3));yaw=pitch=0;movementSeconds=0;requestDraw()}
function overview(){
 clearInput();position=data.overviewPose.slice(0,3).map(row=>row[3]);base=data.overviewPose.slice(0,3).map(row=>row.slice(0,3));
 yaw=pitch=0;movementSeconds=0;requestDraw();
}
function active(){return document.activeElement===canvas||document.pointerLockElement===canvas}
function requestDraw(){dirty=true;if(!document.hidden&&!raf)raf=requestAnimationFrame(frame)}
function updateStatus(){const locked=document.pointerLockElement===canvas;status.textContent=`ПОЛЁТ · ${speed.toPrecision(3)} ед/с${[...keys].some(k=>k.startsWith('Shift'))?' ×5':''} · ${locked?'мышь захвачена · Esc для выхода':pointerMessage||'клик: захват / тянуть: обзор'} · ${position.map(v=>v.toFixed(3)).join(', ')}`}
function draw(){
 const dpr=Math.min(window.devicePixelRatio||1,2),width=Math.max(1,Math.round(canvas.clientWidth*dpr)),height=Math.max(1,Math.round(canvas.clientHeight*dpr));
 if(canvas.width!==width||canvas.height!==height){canvas.width=width;canvas.height=height}
 gl.viewport(0,0,width,height);gl.clear(gl.COLOR_BUFFER_BIT|gl.DEPTH_BUFFER_BIT);
 const camera=data.cameras[cameraIndex],K=camera.intrinsics,[w,h]=camera.image_wh,aspect=w/h;
 const vw=Math.max(1,Math.round(Math.min(width,height*aspect))),vh=Math.max(1,Math.round(vw/aspect));
 gl.viewport(Math.floor((width-vw)/2),Math.floor((height-vh)/2),vw,vh);
 const relative=position.map((v,i)=>v-data.center[i]),distance=Math.hypot(...relative);
 near=Math.max(data.radius*1e-5,1e-8);far=Math.max(near*1000,(distance+data.maxRadius)*1.5);
 projection=[2*K[0][0]/w,-2*K[1][0]/h,0,0,2*K[0][1]/w,-2*K[1][1]/h,0,0,2*(K[0][2]+.5)/w-1,1-2*(K[1][2]+.5)/h,(far+near)/(far-near),1,0,0,-2*far*near/(far-near),0];
 const basis=orientation();
 // cam2world columns are right/down/forward. Transpose gives world-to-camera.
 gl.uniformMatrix3fv(uniforms.rotation,false,new Float32Array(basis.flat()));
 gl.uniform3fv(uniforms.camera,new Float32Array(relative));gl.uniformMatrix4fv(uniforms.projection,false,new Float32Array(projection));
 const translation=[0,1,2].map(k=>-basis.reduce((s,row,i)=>s+row[k]*position[i],0));
 viewMatrix=[basis[0][0],basis[0][1],basis[0][2],0,basis[1][0],basis[1][1],basis[1][2],0,basis[2][0],basis[2][1],basis[2][2],0,...translation,1];
  gl.uniform1f(gl.getUniformLocation(program,'pointSize'),pointSize);
  if(display.value==='surface'){gl.bindBuffer(gl.ELEMENT_ARRAY_BUFFER,indexBuffer);gl.drawElements(gl.TRIANGLES,indices.length,gl.UNSIGNED_INT,0)}else if(pointIndices){gl.bindBuffer(gl.ELEMENT_ARRAY_BUFFER,pointIndexBuffer);gl.drawElements(gl.POINTS,pointIndices.length,gl.UNSIGNED_INT,0)}else gl.drawArrays(gl.POINTS,0,vertices.length/3);
  if(data.cloud)document.querySelector('#point-count').textContent=(pointIndices?pointIndices.length:vertices.length/3).toLocaleString()+' точек';
 drawCount++;updateStatus();
}
function frame(time){
 raf=0;if(document.hidden){lastTime=0;return}
 const dt=lastTime?Math.min(.05,Math.max(0,(time-lastTime)/1000)):0;lastTime=time;
 const pressed=k=>keys.has(k)||[...touchKeys.values()].includes(k);
 const x=Number(pressed('KeyD'))-Number(pressed('KeyA')),z=Number(pressed('KeyW'))-Number(pressed('KeyS'));
 const y=Number(pressed('KeyQ')||pressed('Space'))-Number(pressed('KeyE')||pressed('ControlLeft')||pressed('ControlRight'));
 const moving=Boolean(x||y||z),boost=pressed('ShiftLeft')||pressed('ShiftRight');
 if(moving){const basis=orientation(),v=position.map((_,i)=>basis[i][0]*x+basis[i][2]*z+up[i]*y),norm=Math.hypot(...v)||1;position=position.map((p,i)=>p+v[i]/norm*speed*(boost?5:1)*dt);movementSeconds+=dt;dirty=true}
 if(dirty){draw();dirty=false}
 if(moving)raf=requestAnimationFrame(frame);else lastTime=0;
}
function look(dx,dy){yaw=(yaw+dx*.0025)%(Math.PI*2);pitch=Math.max(-Math.PI/2+.01,Math.min(Math.PI/2-.01,pitch-dy*.0025));requestDraw()}
canvas.addEventListener('keydown',e=>{
 if(e.code==='Escape'){if(document.pointerLockElement===canvas)document.exitPointerLock();clearInput();return}
 if(e.code==='Tab'){if(document.pointerLockElement===canvas)document.exitPointerLock();clearInput();return}
 if(!active()||!movement.has(e.code))return;e.preventDefault();keys.add(e.code);requestDraw();
});
window.addEventListener('keyup',e=>{if(keys.delete(e.code))requestDraw()});
canvas.addEventListener('blur',clearInput);window.addEventListener('blur',clearInput);
document.addEventListener('visibilitychange',()=>{clearInput();if(document.hidden&&raf){cancelAnimationFrame(raf);raf=0}else requestDraw()});
document.addEventListener('pointerlockchange',()=>{clearInput();pointerMessage='';requestDraw()});
document.addEventListener('pointerlockerror',()=>{pointerMessage='захват недоступен · тяните мышью';requestDraw()});
canvas.addEventListener('pointerdown',e=>{if(e.button!==0)return;canvas.focus({preventScroll:true});drag={id:e.pointerId,x:e.clientX,y:e.clientY};canvas.setPointerCapture(e.pointerId)});
canvas.addEventListener('pointermove',e=>{if(document.pointerLockElement===canvas)return;if(!drag||drag.id!==e.pointerId)return;look(e.clientX-drag.x,e.clientY-drag.y);drag.x=e.clientX;drag.y=e.clientY});
function release(e){if(drag&&drag.id===e.pointerId)drag=null}
canvas.addEventListener('pointerup',release);canvas.addEventListener('pointercancel',release);canvas.addEventListener('lostpointercapture',release);
canvas.addEventListener('click',e=>{if(e.pointerType==='touch'||!canvas.requestPointerLock)return;try{const result=canvas.requestPointerLock();if(result&&result.catch)result.catch(()=>{pointerMessage='захват недоступен · тяните мышью';requestDraw()})}catch(_){pointerMessage='захват недоступен · тяните мышью';requestDraw()}});
document.addEventListener('mousemove',e=>{if(document.pointerLockElement===canvas)look(e.movementX,e.movementY)});
canvas.addEventListener('wheel',e=>{e.preventDefault();speed=Math.max(data.radius*.0001,Math.min(data.radius*100,speed*Math.exp(-Math.max(-500,Math.min(500,e.deltaY))*.002)));requestDraw()},{passive:false});
for(const button of document.querySelectorAll('[data-move]')){
 button.addEventListener('pointerdown',e=>{e.preventDefault();button.setPointerCapture(e.pointerId);touchKeys.set(e.pointerId,button.dataset.move);requestDraw()});
 for(const event of ['pointerup','pointercancel','lostpointercapture'])button.addEventListener(event,e=>{touchKeys.delete(e.pointerId);requestDraw()});
 // Native button keyboard semantics: a short step, without page-wide key handlers.
 button.addEventListener('click',e=>{if(e.detail!==0)return;const basis=orientation(),k=button.dataset.move;const direction=k==='KeyQ'?up:k==='KeyE'?up.map(v=>-v):basis.map(row=>row[k==='KeyA'||k==='KeyD'?0:2]*(k==='KeyS'||k==='KeyA'?-1:1));position=position.map((p,i)=>p+direction[i]*speed*.15);requestDraw()});
}
selector.addEventListener('change',()=>jump(Number(selector.value)));display.addEventListener('change',requestDraw);
document.querySelector('#reset').addEventListener('click',()=>{speed=data.radius*.2;jump(data.initial)});
window.addEventListener('resize',requestDraw);new ResizeObserver(requestDraw).observe(canvas);
canvas.addEventListener('webglcontextlost',e=>{e.preventDefault();clearInput();if(raf)cancelAnimationFrame(raf);raf=0;error.textContent='WebGL-контекст потерян. Перезагрузите страницу.'});
document.querySelector('#counts').textContent=`${(vertices.length/3).toLocaleString('ru')} вершин · ${(indices.length/3).toLocaleString('ru')} треугольников · ${data.cameras.length} исходных камер · модель неподвижна`;
window.flightViewer={get state(){return {mode:'fly',position:position.slice(),orientation:orientation(),viewMatrix:viewMatrix.slice(),projection:projection.slice(),yaw,pitch,speed,movementSeconds,cameraIndex,sourceFrame:data.cameras[cameraIndex].frame,intrinsics:data.cameras[cameraIndex].intrinsics.map(r=>r.slice()),sourcePose:data.cameras[cameraIndex].cam2world.map(r=>r.slice()),pressed:[...keys],touchPressed:[...touchKeys.values()],pointerLocked:document.pointerLockElement===canvas,near,far,drawCount,rafPending:Boolean(raf),hidden:document.hidden,center:data.center.slice(),vertices:vertices.length/3,triangles:indices.length/3}},reset:()=>jump(data.initial),jumpToSource:index=>{if(!Number.isInteger(index)||index<0||index>=data.cameras.length)throw Error('Invalid source camera');jump(index)}};
window.flightViewer.overview=overview;
jump(data.initial);
}catch(e){error.textContent=e.message;console.error(e)}
</script></html>'''


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('output', type=Path)
    parser.add_argument('--mesh', type=Path)
    parser.add_argument('--cameras', type=Path)
    parser.add_argument('--initial-frame', type=int, default=1000)
    parser.add_argument('--update-index', action='store_true')
    parser.add_argument('--title',default='Module2300 / First Outdoor Zone')
    parser.add_argument('--warning')
    args = parser.parse_args()
    path = export_viewer(args.output, args.mesh, args.cameras, args.initial_frame,title=args.title,warning=args.warning)
    if args.update_index:
        update_index(args.output)
    print(path)


if __name__ == '__main__':
    main()

#!/usr/bin/env python3
"""Publish native overlap evidence and real sparse SfM at one stable local URL."""
import argparse
from collections import defaultdict
import hashlib
import json
from pathlib import Path
import time

import numpy as np

ROOT = Path(__file__).resolve().parents[1]
WORLD = ROOT/'data/world-reconstruction'
PROJECT = WORLD/'zone-map/project.json'
CACHE = WORLD/'selected-stitch-20261025T082225Z'
LIVE = WORLD/'selected-zone-live'
FINGERPRINT = 'abba9614448d8854c1cc423a8818b43b93eca1a60fc2f75df08bf7a2a70f31e5'


def url(path):
    return '/'+Path(path).resolve().relative_to(WORLD).as_posix()


def aliases(camera):
    provenance = camera.get('provenance', {})
    return camera.get('aliases', camera.get('sourcealiases', provenance.get('aliases', [])))


def native_state():
    project = json.loads(PROJECT.read_text())
    videos = project['selectedVideos']
    if project['revision'] != 1 or project['scopeFingerprint'] != FINGERPRINT or len(set(videos)) != 34:
        raise ValueError('Expected unchanged selected34 first-outdoor project')
    inputs = json.loads((CACHE/'automatic-inputs.json').read_text())
    sources = {v: [] for v in videos}
    for item in inputs:
        if item['videoId'] in sources:
            sources[item['videoId']].append(dict(frame=item['sourceVideoFrame'], image=url(item['absoluteFile'])))
    if any(len(rows) != 8 for rows in sources.values()):
        raise ValueError('Every selected video must retain its eight native source frames')
    pairs = json.loads((CACHE/'automatic-pairs.json').read_text())
    edges = defaultdict(int)
    for pair in pairs:
        if pair.get('spatiallySupported') and all(v in sources for v in pair['videos']):
            edges[tuple(sorted(pair['videos']))] += 1
    return dict(version=time.time_ns(), selectedVideos=videos, sources=sources,
                scopeFingerprint=FINGERPRINT, projectSHA256=hashlib.sha256(PROJECT.read_bytes()).hexdigest(),
                overlaps=[dict(videos=list(k), imagePairs=v) for k, v in sorted(edges.items())],
                components=[], stage='native-overlap', observations=sum(map(len, sources.values())),
                note='Связи основаны на совпадениях исходных изображений. Это не 3D-карта и не положение объектов в мире.')


def load_component(directory, allowed):
    points = json.loads((directory/'points.json').read_text())
    camera_doc = json.loads((directory/'cameras.json').read_text())
    cameras = camera_doc['cameras'] if isinstance(camera_doc, dict) else camera_doc
    normalized = []
    byname = {}
    for camera in cameras:
        if camera.get('role', 'train') != 'train':
            continue
        refs = aliases(camera)
        refs = [dict(a, videoId=a.get('videoId', a.get('clip', a.get('sourceClipHash'))),
                     frame=a.get('frame', a.get('sourceVideoFrame'))) for a in refs]
        if not refs or any(a['videoId'] not in allowed for a in refs):
            raise ValueError('Sparse cameras must have in-scope source aliases')
        R, t, K = [np.asarray(camera[k], float) for k in ('R', 't', 'K')]
        if (R.shape != (3, 3) or t.shape != (3,) or K.shape != (3, 3)
                or not all(np.isfinite(v).all() for v in (R, t, K))
                or not np.allclose(R.T@R, np.eye(3), atol=1e-5)
                or not np.isclose(np.linalg.det(R), 1., atol=1e-5)
                or min(K[0, 0], K[1, 1]) <= 0 or not np.allclose(K[2], [0, 0, 1])):
            raise ValueError('Invalid sparse camera geometry')
        name = camera.get('image', camera.get('name'))
        byname[name] = len(normalized)
        normalized.append(dict(name=name, R=R.tolist(), t=t.tolist(), K=K.tolist(),
                               center=(-R.T@t).tolist(), aliases=refs))
    vertices, colors, observations = [], [], [[] for _ in normalized]
    for point in points:
        xyz = np.asarray(point['xyz'], float)
        if xyz.shape != (3,) or not np.isfinite(xyz).all():
            raise ValueError('Nonfinite sparse point')
        index = len(vertices)
        vertices.append(xyz.tolist())
        colors.append(point['rgb'])
        seen = set()
        for observation in point['observations']:
            name = observation.get('image')
            if name not in byname:
                continue
            ci = byname[name]
            if ci in seen:
                raise ValueError('A 3D feature track must have only one observation per image')
            seen.add(ci)
            camera = normalized[ci]
            q = np.asarray(camera['K']) @ (np.asarray(camera['R'])@xyz+camera['t'])
            xy = np.asarray(observation['xy'])
            error = float(np.linalg.norm(q[:2]/q[2]-xy))
            if q[2] <= 0 or error > 3.001:
                raise ValueError('Published sparse point violates native image reprojection/cheirality gate')
            observations[ci].append(dict(point=index, xy=xy.tolist(), projected=(q[:2]/q[2]).tolist(), error=error))
        if len(seen) < 2:
            raise ValueError('A sparse point requires at least two registered observations')
        rays = np.array([xyz-normalized[i]['center'] for i in seen])
        rays /= np.linalg.norm(rays, axis=1)[:, None]
        angle = float(np.degrees(np.arccos(np.clip((rays@rays.T).min(), -1, 1))))
        if angle < 1.-1e-6:
            raise ValueError('Sparse point lacks the declared one-degree triangulation parallax')
    for camera, rows in zip(normalized, observations):
        camera['observations'] = rows
    if normalized and any(not np.allclose(c['K'], normalized[0]['K'], atol=1e-6) for c in normalized):
        raise ValueError('All frames in a component must use the shared physical camera calibration')
    return dict(id=directory.name, vertices=vertices, colors=colors, cameras=normalized,
                videos=sorted({a['videoId'] for c in normalized for a in c['aliases']}),
                pointsURL=url(directory/'points.ply'))


def publish(output=None, live=LIVE, preferred=None):
    state = native_state()
    live = Path(live)
    live.mkdir(exist_ok=True)
    if output:
        output = Path(output).resolve()
        report = json.loads((output/'report.json').read_text())
        for row in report.get('components', []):
            directory = output/row['path']
            if (directory/'cameras.json').exists():
                component = load_component(directory, set(state['selectedVideos']))
                for camera in component['cameras']:
                    for alias in camera['aliases']:
                        if alias['frame'] not in {f['frame'] for f in state['sources'][alias['videoId']]}:
                            raise ValueError('A registered camera must reference a selected native source frame')
                if component['vertices']:
                    dtype = [('x', '<f4'), ('y', '<f4'), ('z', '<f4'),
                             ('red', 'u1'), ('green', 'u1'), ('blue', 'u1')]
                    packed = np.empty(len(component['vertices']), dtype=dtype)
                    for axis, values in zip(('x', 'y', 'z'), np.asarray(component['vertices']).T):
                        packed[axis] = values
                    for channel, values in zip(('red', 'green', 'blue'), np.asarray(component['colors']).T):
                        packed[channel] = values
                    ply = live/(component['id']+'.ply')
                    header = (f'ply\nformat binary_little_endian 1.0\ncomment Sparse source-feature geometry; arbitrary component gauge\n'
                              f'element vertex {len(packed)}\nproperty float x\nproperty float y\nproperty float z\n'
                              'property uchar red\nproperty uchar green\nproperty uchar blue\nend_header\n')
                    with ply.open('wb') as stream:
                        stream.write(header.encode('ascii'))
                        stream.write(packed.tobytes())
                    component['pointsURL'] = url(ply)
                    state['components'].append(component)
        state['components'].sort(key=lambda c: (c['id'] != preferred, -len(c['cameras']), -len(c['vertices'])))
        state.update(stage='sparse', reconstruction=url(output/'report.json'),
                     note='Триангулированные точки и совместно уточнённые камеры. Независимые компоненты не наложены друг на друга. Ошибка репроекции измерена на использованных наблюдениях; это не независимая оценка формы.',
                     reconstructionSummary=report.get('summary', {}))
        if report.get('settings', {}).get('common_focal_px') is not None:
            state['note'] += ' Фокус фиксирован по опорному фрагменту; точное поле зрения не доказано.'
    temp = live/'state.json.tmp'
    temp.write_text(json.dumps(state, ensure_ascii=False, allow_nan=False))
    temp.replace(live/'state.json')
    (live/'index.html').write_text(PAGE)
    return live/'index.html'


PAGE = r'''<!doctype html><html lang="ru"><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><link rel="icon" href="data:,"><title>Первая наружная / Каркас</title>
<style>
:root{color-scheme:dark;--bg:#171916;--panel:#20251e;--rule:#46513c;--ink:#eee9da;--muted:#b8bba9;--accent:#d1df94;--warm:#dea66c}*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--ink);font:16px/1.5 Georgia,serif}button,select{font:12px monospace;color:var(--ink);border:1px solid var(--rule);background:var(--panel);padding:9px 12px;border-radius:0;cursor:pointer}button:disabled{opacity:.4;cursor:default}button.active{color:var(--bg);background:var(--accent)}a{color:var(--accent)}header{padding:20px 28px;border-bottom:1px solid var(--rule);display:flex;align-items:end;justify-content:space-between;gap:20px}.eyebrow,.label,.number,.mono{font:11px/1.5 monospace;letter-spacing:.08em}.eyebrow{color:var(--warm)}h1{font-weight:400;font-size:clamp(26px,3vw,42px);line-height:1.1;margin:8px 0}header p{margin:0;color:var(--muted);max-width:550px;font-size:14px}.workspace{display:grid;grid-template-columns:238px minmax(0,1fr);min-height:calc(100vh - 135px)}aside{padding:16px;border-right:1px solid var(--rule);max-height:calc(100vh - 135px);overflow:auto}.video{width:100%;display:flex;align-items:center;justify-content:space-between;margin:4px 0;padding:8px 10px;text-align:left}.video small{color:var(--muted);font-size:10px}.video.active small{color:#38452c}main{min-width:0;padding:18px 24px}.toolbar{display:flex;flex-wrap:wrap;gap:8px;align-items:center}#component{max-width:100%}.stats{display:flex;flex-wrap:wrap;gap:24px;margin:18px 0}.stat strong{font-size:29px;font-weight:400;display:block;line-height:1.1}.stat span{font:10px monospace;letter-spacing:.07em;color:var(--muted)}.stage{position:relative;background:#11150f;border:1px solid var(--rule);height:clamp(350px,56vh,740px);overflow:hidden}.stage>canvas{width:100%;height:100%;display:block;touch-action:none;outline:none;cursor:grab}.stage>canvas:active{cursor:grabbing}.legend{position:absolute;left:16px;bottom:12px;font:11px monospace;color:var(--muted);pointer-events:none}.notice{color:var(--muted);font-size:13px;max-width:1000px;margin:12px 0}.controls{display:flex;gap:14px;align-items:center;flex-wrap:wrap;font:11px monospace;margin:10px 0}input{accent-color:var(--accent)}.detail{display:grid;grid-template-columns:minmax(240px,380px) minmax(0,1fr);gap:20px;border-top:1px solid var(--rule);padding-top:16px;margin-top:18px}.detail h2{font-size:21px;font-weight:400;margin:0 0 10px}.source{position:relative;background:#080a07;aspect-ratio:4/3;max-width:380px}.source canvas{display:block;width:100%;height:100%}.strip{display:flex;gap:8px;overflow-x:auto;padding:4px 0 10px;max-width:100%}.frame{padding:0;flex:0 0 116px;text-align:left;background:none}.frame img{display:block;width:114px;height:86px;object-fit:contain;background:#080a07}.frame span{display:block;padding:4px 6px;font:10px monospace}.frame.registered{border-color:var(--accent)}#source-text{font:11px/1.6 monospace;color:var(--muted);overflow-wrap:anywhere}.error{color:#ffb899;white-space:pre-wrap}.sr-only{position:absolute;width:1px;height:1px;clip-path:inset(100%)}@media(max-width:760px){header{padding:16px;display:block}header p{margin-top:12px}.workspace{grid-template-columns:1fr}aside{max-height:160px;border-right:0;border-bottom:1px solid var(--rule);padding:10px 16px}#videos{display:flex;flex-wrap:wrap;gap:5px}.video{width:auto;margin:0;gap:10px}main{padding:16px}.stats{gap:18px}.stat strong{font-size:25px}.stage{height:430px}.detail{grid-template-columns:1fr}.source{width:100%}}
.detail>div{min-width:0}.source{max-width:100%}
</style><header><div><div class="eyebrow">NEVERHOOD / MODULE 2300 / ВЫБРАННЫЕ ИСХОДНИКИ</div><h1>Первая наружная. Каркас.</h1></div><p id="stage-note">Загрузка проверенных исходников…</p></header>
<div class="workspace"><aside><div class="label">ВИДЕО / КАМЕР В КОМПОНЕНТЕ</div><div id="videos"></div></aside><main><div class="toolbar"><button id="sparse" disabled>Каркас 3D</button><button id="overlap" class="active">Связи изображений</button><select id="component" aria-label="Независимая компонента" hidden></select><button id="fit">Вместить</button><button id="refresh">Обновить</button></div>
<div class="stats"><div class="stat"><strong id="n-videos">34</strong><span id="video-label">ВЫБРАННЫХ ВИДЕО</span></div><div class="stat"><strong id="n-cameras">—</strong><span>КАМЕР В КОМПОНЕНТЕ</span></div><div class="stat"><strong id="n-points">—</strong><span>ОБЩИХ 3D-ТОЧЕК</span></div><div class="stat"><strong id="n-error">—</strong><span>МЕДИАНА ОШИБКИ, PX</span></div></div>
<div class="stage"><canvas id="scene" tabindex="0" aria-label="Каркас и камеры локации"></canvas><div class="legend" id="legend"></div></div><div class="controls"><label><input id="cameras" type="checkbox" checked> Камеры</label><label><input id="paths" type="checkbox" checked> Траектории роликов</label><label><input id="video-colors" type="checkbox"> Цвета роликов</label><button id="source-view" disabled>Вид выбранной камеры</button><a id="download" hidden download>Точки этой компоненты / PLY</a></div><p class="notice" id="notice"></p><div class="error" id="error" role="alert"></div>
<section class="detail"><div><h2 id="selected-title">Исходный кадр</h2><div class="source"><canvas id="source" width="320" height="240"></canvas></div><p id="source-text"></p></div><div><div class="label">ИСХОДНЫЕ КАДРЫ / ОБВЕДЕНЫ ЗАРЕГИСТРИРОВАННЫЕ</div><div class="strip" id="frames"></div><p class="notice">На исходнике зелёным показаны проекции 3D-точек, оранжевым их расхождение с измеренными координатами. Глубина нейросети здесь не используется.</p></div></section></main></div>
<script>
const $=s=>document.querySelector(s),canvas=$('#scene'),ctx=canvas.getContext('2d'),source=$('#source'),sg=source.getContext('2d');
let data=null,mode='overlap',ci=0,selected=null,selectedFrame=0,sourceCamera=null,yaw=.45,pitch=-.35,zoom=1,drag=null,sourceMode=false,draws=0,sourceImage=null,sourceToken=0;
const images=new Map(),palette=i=>`hsl(${Math.round(i*137.508)%360} 58% 65%)`;
function image(url){if(!images.has(url)){const im=new Image();im.onload=draw;im.src=url;images.set(url,im)}return images.get(url)}
function comp(){return data?.components[ci]}
function cameraFor(video,frame){return comp()?.cameras.find(c=>c.aliases.some(a=>a.videoId===video&&a.frame===frame))}
function project(p){const c=comp();if(sourceMode&&sourceCamera){const a=sourceCamera,R=a.R,t=a.t,K=a.K;const v=R.map((r,i)=>r.reduce((s,x,j)=>s+x*p[j],t[i]));if(v[2]<=c.radius*1e-5)return null;const u=K.map(r=>r.reduce((s,x,j)=>s+x*v[j],0));const scale=Math.min(canvas.clientWidth/320,canvas.clientHeight/240);return [canvas.clientWidth/2+(u[0]/u[2]-160)*scale,canvas.clientHeight/2+(u[1]/u[2]-120)*scale,v[2]]}
 const v=p.map((x,i)=>(x-c.center[i])/c.radius),x=v[0]*Math.cos(yaw)+v[2]*Math.sin(yaw),z=-v[0]*Math.sin(yaw)+v[2]*Math.cos(yaw),y=v[1]*Math.cos(pitch)-z*Math.sin(pitch),depth=v[1]*Math.sin(pitch)+z*Math.cos(pitch);const scale=Math.min(canvas.clientWidth,canvas.clientHeight)*.36*zoom;return [canvas.clientWidth/2+x*scale,canvas.clientHeight/2+y*scale,depth]}
function line(a,b,color,width=1){if(!a||!b)return;ctx.strokeStyle=color;ctx.lineWidth=width;ctx.beginPath();ctx.moveTo(a[0],a[1]);ctx.lineTo(b[0],b[1]);ctx.stroke()}
function draw(){if(!data)return;const dpr=Math.min(devicePixelRatio,2),w=canvas.clientWidth,h=canvas.clientHeight;canvas.width=Math.round(w*dpr);canvas.height=Math.round(h*dpr);ctx.setTransform(dpr,0,0,dpr,0,0);ctx.clearRect(0,0,w,h);draws++;
 if(mode==='overlap'){const n=data.selectedVideos.length,r=Math.min(w*.29,h*.38);const nodes=new Map(data.selectedVideos.map((v,i)=>[v,[w/2+Math.cos(i/n*Math.PI*2-Math.PI/2)*r,h/2+Math.sin(i/n*Math.PI*2-Math.PI/2)*r]]));for(const edge of data.overlaps){const active=edge.videos.includes(selected);line(nodes.get(edge.videos[0]),nodes.get(edge.videos[1]),active?'#cbdc91':'#39432f',active?1.7:.6)}for(const [v,p]of nodes){ctx.beginPath();ctx.arc(p[0],p[1],v===selected?9:5,0,Math.PI*2);ctx.fillStyle=v===selected?'#dea66c':'#9aaa76';ctx.fill();const dx=p[0]>w/2?10:-10;ctx.fillStyle=v===selected?'#eee9da':'#aab39a';ctx.font='10px monospace';ctx.textAlign=dx>0?'left':'right';ctx.fillText(v,p[0]+dx,p[1]+3)}$('#legend').textContent=`${data.overlaps.length} связей по исходным кадрам · расположение узлов условное, не карта`;return}
 const c=comp();if(!c)return;const colors=$('#video-colors').checked;const pts=c.vertices.map((p,i)=>({q:project(p),i})).filter(p=>p.q).sort((a,b)=>b.q[2]-a.q[2]);for(const {q,i}of pts){ctx.fillStyle=colors?palette(c.pointVideos[i]):`rgb(${c.colors[i].join(',')})`;ctx.fillRect(q[0]-1,q[1]-1,2.2,2.2)}
 if($('#paths').checked)for(const v of data.selectedVideos){const rows=c.cameras.flatMap(a=>a.aliases.filter(b=>b.videoId===v).map(b=>({a,frame:b.frame}))).sort((a,b)=>a.frame-b.frame);for(let i=1;i<rows.length;i++)line(project(rows[i-1].a.center),project(rows[i].a.center),v===selected?'#dea66c':'#586b43',v===selected?2:1)}
 if($('#cameras').checked)for(const a of c.cameras){
  const p=project(a.center);if(!p)continue;const active=a.aliases.some(b=>b.videoId===selected),scale=c.radius*.035,color=active?'#dea66c':'#a8d4cd';ctx.fillStyle=color;ctx.fillRect(p[0]-2.5,p[1]-2.5,5,5);
  const corners=[[0,0],[320,0],[320,240],[0,240]].map(([u,v])=>{const ray=[(u-a.K[0][2])/a.K[0][0],(v-a.K[1][2])/a.K[1][1],1];return project(a.center.map((value,i)=>value+scale*a.R.reduce((sum,row,j)=>sum+row[i]*ray[j],0)))});
  for(let j=0;j<4;j++){line(p,corners[j],color,active?1.5:.7);line(corners[j],corners[(j+1)%4],color,active?1.5:.7)}
 }
 $('#legend').textContent=sourceMode?'Вид из выбранной камеры · совпадения проверяются на исходнике ниже':'Тянуть: вращение · колесо: масштаб · цветные линии: последовательность кадров одного ролика';}
function selectVideo(v,frame){selected=v;selectedFrame=frame??data.sources[v][0].frame;for(const b of $('#videos').children)b.classList.toggle('active',b.dataset.video===v);$('#selected-title').textContent=`${v} / ${selectedFrame}`;$('#frames').replaceChildren();for(const f of data.sources[v]){const b=document.createElement('button');b.className='frame'+(cameraFor(v,f.frame)?' registered':'');b.setAttribute('aria-label',`${v}, кадр ${f.frame}`);const im=document.createElement('img');im.src=f.image;im.alt=`Кадр ${f.frame}`;im.loading='lazy';const label=document.createElement('span');label.textContent=`КАДР ${f.frame}`;b.append(im,label);b.onclick=()=>selectVideo(v,f.frame);$('#frames').append(b)}sourceCamera=cameraFor(v,selectedFrame);$('#source-view').disabled=!sourceCamera;const f=data.sources[v].find(f=>f.frame===selectedFrame),token=++sourceToken;sourceImage=new Image();sourceImage.onload=()=>{if(token!==sourceToken)return;sg.clearRect(0,0,320,240);sg.drawImage(sourceImage,0,0,320,240);for(const o of sourceCamera?.observations||[]){sg.strokeStyle='#ed9d47';sg.beginPath();sg.moveTo(...o.xy);sg.lineTo(...o.projected);sg.stroke();sg.fillStyle='#c9ed8d';sg.fillRect(o.projected[0]-1,o.projected[1]-1,2,2)}};sourceImage.src=f.image;const rows=sourceCamera?.observations||[];$('#source-text').textContent=sourceCamera?`${rows.length} наблюдаемых общих точек · f=${sourceCamera.K[0][0].toFixed(2)} px · исходник 320×240`:'Исходник сохранён. Камера этого кадра пока не зарегистрирована в выбранной компоненте.';draw()}
function setComponent(){
 ci=Number($('#component').value)||0;const c=comp();sourceMode=false;zoom=1;if(!c)return;
 const coords=[0,1,2].map(k=>c.vertices.map(p=>p[k]).sort((a,b)=>a-b));c.center=coords.map(a=>a[Math.floor(a.length/2)]);
 const distances=c.vertices.map(p=>Math.hypot(...p.map((v,i)=>v-c.center[i]))).sort((a,b)=>a-b);c.radius=distances[Math.floor(distances.length*.95)]||1;
 c.pointVideos=Array(c.vertices.length).fill(0);for(const camera of c.cameras){const vi=data.selectedVideos.indexOf(camera.aliases[0].videoId);for(const o of camera.observations)c.pointVideos[o.point]=vi}
 const errors=c.cameras.flatMap(a=>a.observations.map(o=>o.error)).sort((a,b)=>a-b);$('#n-cameras').textContent=c.cameras.length;$('#n-points').textContent=c.vertices.length.toLocaleString('ru');$('#n-error').textContent=errors.length?errors[Math.floor(errors.length/2)].toFixed(2):'—';
 $('#n-videos').textContent=`${c.videos.length}/${data.selectedVideos.length}`;$('#video-label').textContent='ВИДЕО В КОМПОНЕНТЕ';
 $('#download').hidden=false;$('#download').href=c.pointsURL;
 $('#videos').replaceChildren();for(const v of data.selectedVideos){const count=c.cameras.filter(a=>a.aliases.some(b=>b.videoId===v)).length;const b=document.createElement('button');b.className='video';b.dataset.video=v;const name=document.createElement('span'),n=document.createElement('small');name.textContent=v;n.textContent=count;b.append(name,n);b.onclick=()=>selectVideo(v);$('#videos').append(b)}
 const refs=c.cameras.flatMap(a=>a.aliases),chosen=refs.find(a=>a.videoId===selected)||refs[0];selectVideo(chosen.videoId,chosen.frame);
}
function setMode(next){mode=next;sourceMode=false;$('#sparse').classList.toggle('active',mode==='sparse');$('#overlap').classList.toggle('active',mode==='overlap');$('#component').hidden=mode!=='sparse';draw()}
async function refresh(){try{const response=await fetch('state.json?'+Date.now(),{cache:'no-store'});if(!response.ok)throw Error(`HTTP ${response.status}`);const next=await response.json();if(data?.version===next.version)return;const first=!data;data=next;$('#stage-note').textContent=data.components.length?'Каркас вычислен по исходным изображениям. Выберите компоненту и проверьте камеры на кадрах.':'Исходные кадры и измеренные связи уже доступны. Вычисляется общий 3D-каркас.';$('#notice').textContent=data.note;$('#component').replaceChildren();data.components.forEach((c,i)=>{const o=new Option(`${c.id} · ${c.cameras.length} камер · ${c.videos.length}/34 видео · f=${c.cameras[0].K[0][0].toFixed(1)} px`,i);$('#component').add(o)});$('#sparse').disabled=!data.components.length;if(data.components.length){setComponent();if(first||mode==='overlap')setMode('sparse')}else{$('#videos').replaceChildren();for(const v of data.selectedVideos){const b=document.createElement('button');b.className='video';b.dataset.video=v;b.textContent=v;b.onclick=()=>selectVideo(v);$('#videos').append(b)}selectVideo(selected||data.selectedVideos[0]);draw()}$('#error').textContent=''}catch(e){$('#error').textContent=e.message}}
$('#sparse').onclick=()=>setMode('sparse');$('#overlap').onclick=()=>setMode('overlap');$('#component').onchange=setComponent;$('#refresh').onclick=refresh;$('#fit').onclick=()=>{sourceMode=false;zoom=1;yaw=.45;pitch=-.35;draw()};$('#source-view').onclick=()=>{mode='sparse';sourceMode=true;draw()};for(const id of ['#cameras','#paths','#video-colors'])$(id).onchange=draw;
canvas.onpointerdown=e=>{drag={x:e.clientX,y:e.clientY};canvas.setPointerCapture(e.pointerId)};canvas.onpointerup=canvas.onpointercancel=()=>drag=null;canvas.onpointermove=e=>{if(!drag||mode!=='sparse')return;sourceMode=false;yaw+=(e.clientX-drag.x)*.007;pitch=Math.max(-1.5,Math.min(1.5,pitch+(e.clientY-drag.y)*.007));drag={x:e.clientX,y:e.clientY};draw()};canvas.onwheel=e=>{if(mode!=='sparse')return;e.preventDefault();sourceMode=false;zoom=Math.max(.05,Math.min(30,zoom*Math.exp(-e.deltaY*.001)));draw()};canvas.onclick=e=>{if(mode!=='overlap')return;const rect=canvas.getBoundingClientRect(),w=rect.width,h=rect.height,r=Math.min(w*.29,h*.38);const v=data.selectedVideos.map((v,i)=>({v,d:Math.hypot(e.clientX-rect.left-w/2-Math.cos(i/34*Math.PI*2-Math.PI/2)*r,e.clientY-rect.top-h/2-Math.sin(i/34*Math.PI*2-Math.PI/2)*r)})).sort((a,b)=>a.d-b.d)[0];if(v.d<24)selectVideo(v.v)};new ResizeObserver(draw).observe(canvas);window.addEventListener('resize',draw);window.selectedSfm={get state(){return {mode,draws,videos:data?.selectedVideos.length,components:data?.components.length,cameras:comp()?.cameras.length,points:comp()?.vertices.length,selected,selectedFrame,sourceMode}}};refresh();setInterval(()=>{if(!document.hidden)refresh()},10000);
</script></html>'''


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output', type=Path)
    parser.add_argument('--live', type=Path, default=LIVE)
    parser.add_argument('--preferred', help='Initially show this computed component, without hiding others')
    args = parser.parse_args()
    print(publish(args.output, args.live, args.preferred))

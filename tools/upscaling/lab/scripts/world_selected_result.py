#!/usr/bin/env python3
"""Publish one understandable source/3D comparison for the selected outdoor zone."""
import argparse
import hashlib
import json
from pathlib import Path
import re

import numpy as np

from world_flight_viewer import export_viewer

WORLD = Path(__file__).resolve().parents[1]/'data/world-reconstruction'
LIVE = WORLD/'selected-zone-result'


def local_url(path):
    return '/'+Path(path).resolve().relative_to(WORLD).as_posix()


def acceptance(dense, check, selected, review=None):
    reasons = []
    tested = {r['videoId'] for r in check['rows']}
    if tested != set(selected):
        reasons.append('Независимая проверка не охватывает все выбранные ролики.')
    if not check['rows'] or not all(r['accepted'] for r in check['rows']):
        reasons.append('Не все зарезервированные кадры прошли геометрическую проверку.')
    if review is None:
        reasons.append('Нет положительной визуальной приёмки свободных ракурсов.')
    else:
        with (Path(dense)/'cloud.npz').open('rb') as stream:
            digest = hashlib.file_digest(stream, 'sha256').hexdigest()
        if review['denseSHA256'] != digest:
            raise ValueError('Visual acceptance belongs to different geometry')
        if review['verdict'] != 'passed' or len(review.get('views', [])) < 5:
            reasons.append('Визуальная проверка формы объектов не пройдена.')
    return dict(passed=not reasons, reasons=reasons,
                policy='Computation completed is not scene acceptance. Independent frames and a geometry-bound free-view review must both pass.')


def reference_views(source, component):
    source = Path(source)
    snapshot = json.loads((source/'source-snapshot.json').read_text())
    rows = {r['file']: r for r in snapshot['uniqueImages']}
    cameras, inputs = [], []
    for i, camera in enumerate(json.loads((source/component/'cameras.json').read_text())['cameras']):
        aliases = rows[camera['image']]['aliases']
        pose = np.eye(4)
        pose[:3, :3] = np.asarray(camera['R']).T
        pose[:3, 3] = camera['center']
        cameras.append(dict(camera, cam2world=pose.tolist(), intrinsics=camera['K'], image_wh=[320, 240],
            sample=dict(sourceFrame=1000+i, sourceClipHash=aliases[0]['videoId'], sourceVideoFrame=aliases[0]['frame'])))
        inputs.append(dict(image=camera['image'], path=str(source/'images'/camera['image']), sourcealiases=aliases))
    return cameras, inputs


def publish(dense, validation, output=LIVE, reference_camera=None, visual_review=None):
    dense, output = Path(dense).resolve(), Path(output)
    manifest = json.loads((dense/'manifest.json').read_text())
    report = json.loads((dense/'report.json').read_text())
    check = json.loads(Path(validation).read_text())
    review = json.loads(Path(visual_review).read_text()) if visual_review else None
    with np.load(dense/'cloud.npz', allow_pickle=False) as archive:
        vertices, colors = [archive[k] for k in ('vertices', 'colors')]
        groups = archive['point_inputs'] if 'point_inputs' in archive.files else archive['input_indices']
        contributors = np.unique(archive['support_image_indices']) if 'support_image_indices' in archive.files else np.unique(groups)
    cameras = json.loads((dense/'cameras.json').read_text())['cameras']
    inputs = manifest['inputs']
    if len(cameras) != len(inputs) or len(set(manifest['selectedVideos'])) != 34:
        raise ValueError('Final viewer requires all34 selected videos and exact source camera mapping')
    represented = {v for i in contributors for v in inputs[i]['videoIds']}
    if represented != set(manifest['selectedVideos']):
        raise ValueError('Dense cloud must include actual contributions from every selected video')
    if Path(check['model']).resolve() != Path(manifest['source']).resolve():
        raise ValueError('Validation and dense geometry must refer to the same frozen source model')
    inferred = manifest.get('producer') == 'mapanything-camera-conditioned'
    if inferred or 'denseSHA256' in check:
        with (dense/'cloud.npz').open('rb') as stream:
            cloud_digest = hashlib.file_digest(stream, 'sha256').hexdigest()
        if check.get('denseSHA256') != cloud_digest:
            raise ValueError('Validation belongs to different dense geometry')
    reference_inputs = inputs
    camera_file = dense/'cameras.json'
    support = {row['index']: row.get('supported_pixels', 0) for row in report.get('views', [])}
    if inferred:
        if manifest.get('geometry_world_frame') != 'source_camera_world':
            raise ValueError('Learned point cloud is not bound to the declared reference camera world')
        cameras, reference_inputs = reference_views(manifest['source'], manifest.get('source_component', 'component-000'))
        counts = np.bincount(groups.astype(int), minlength=len(inputs))
        input_counts = {item['image']: int(counts[i]) for i, item in enumerate(inputs)}
        support = {i: input_counts.get(item['image'], 0) for i, item in enumerate(reference_inputs)}
    initial = max(range(len(cameras)), key=lambda i: support.get(i, 0))
    if reference_camera is not None:
        matches = [i for i, camera in enumerate(cameras) if camera.get('image') == reference_camera]
        if len(matches) != 1:
            raise ValueError('Fixed visual comparison camera is not present exactly once')
        initial = matches[0]
    output.mkdir(exist_ok=True)
    if inferred:
        camera_file = output/'reference-cameras.json'
        camera_file.write_text(json.dumps(dict(cameras=cameras), ensure_ascii=False))
    viewer = export_viewer(output, cameras_path=camera_file, point_arrays=(vertices, colors),
        initial_frame=cameras[initial]['sample']['sourceFrame'], preserve_orbit=False,
        title='Первая наружная локация / единое цветное облако',
        warning=('Нейросетевая глубина, привязанная к оценённым камерам. Не измеренная поверхность и не принятая карта.' if inferred else
                 'Одна общая система координат. Только наблюдённая и согласованная несколькими камерами геометрия. Это не замкнутый меш.'),
        point_groups=groups, point_inputs=[dict(videoIds=item['videoIds']) for item in inputs],
        video_ids=manifest['selectedVideos'])
    html = re.sub(r'<section>.*?</section>', '', viewer.read_text(), flags=re.S)
    compact = ('<style>header,body>section,.status,.cross{display:none!important}'
               'html,body{margin:0;overflow:hidden}.stage,canvas{height:100vh!important;min-height:0!important}</style>')
    viewer.write_text(html.replace('</style>', '</style>'+compact, 1))
    source_cameras = []
    for i, (camera, item) in enumerate(zip(cameras, reference_inputs)):
        refs = item['sourcealiases']
        source_cameras.append(dict(index=i, image=local_url(item['path']),
            aliases=[dict(videoId=a['videoId'], frame=a['frame']) for a in refs],
            supportedPixels=support.get(i, 0)))
    usable = sum(row['status'] == 'localized' for row in check['rows'])
    accepted = sum(row['accepted'] for row in check['rows'])
    validation = Path(validation)
    held_manifest = validation.parents[2]/'manifest.json' if validation.parent.parent.name == 'evaluation-runs' else None
    native_tests = {}
    if held_manifest is not None and held_manifest.is_file():
        native_tests = {(s['videoId'], s['frame']): s['imageUrl']
                        for s in json.loads(held_manifest.read_text())['observations']}
    tested_frames = []
    for row in check['rows']:
        overlay = validation.parent/'overlays'/row.get('file', '')
        tested_frames.append(dict(videoId=row['videoId'], frame=row['frame'], accepted=row['accepted'], status=row['status'],
            median=row.get('testNativePx', {}).get('median'), p90=row.get('testNativePx', {}).get('p90'),
            image=local_url(overlay) if overlay.is_file() else native_tests.get((row['videoId'], row['frame']))))
    data = dict(videos=manifest['selectedVideos'], cameras=source_cameras, initial=initial,
                points=len(vertices), registeredCameras=len(cameras), sourceModel=manifest['source'],
                inferredGeometry=inferred, modelInputImages=len(inputs),
                ply=local_url(dense/'scene.ply'), denseReport=local_url(dense/'report.json'),
                tests=local_url(validation), tested=len(check['rows']), passed=accepted,
                failed=usable-accepted, unscorable=len(check['rows'])-usable,
                frames=tested_frames)
    data['acceptance'] = acceptance(dense, check, data['videos'], review)
    (output/'result.json').write_text(json.dumps(data, ensure_ascii=False, allow_nan=False))
    (output/'index.html').write_text(PAGE.replace('__DATA__', json.dumps(data, ensure_ascii=False, allow_nan=False).replace('<', '\\u003c')))
    previous = WORLD/'selected-zone-live/index.html'
    if output.resolve() == LIVE.resolve() and previous.exists():
        previous.write_text('<!doctype html><html lang="ru"><meta charset="utf-8">'
                            '<meta http-equiv="refresh" content="0;url=/selected-zone-result/index.html">'
                            '<title>Результат реконструкции</title><a href="/selected-zone-result/index.html">'
                            'Открыть исходники и восстановленную 3D-локацию</a></html>')
    return output/'index.html'


PAGE = r'''<!doctype html><html lang="ru"><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><link rel="icon" href="data:,"><title>Neverhood / восстановленная локация</title>
<style>:root{color-scheme:dark;--bg:#171916;--ink:#eee9da;--muted:#b8bca9;--rule:#4b573e;--accent:#d6e69e}*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--ink);font:16px/1.5 Georgia,serif}main{max-width:1660px;margin:auto;padding:24px 28px}header{display:flex;justify-content:space-between;align-items:end;gap:24px;border-bottom:1px solid var(--rule);padding-bottom:18px}.label{font:11px/1.5 monospace;letter-spacing:.1em;color:#d3b483}h1{font-size:clamp(28px,3vw,44px);font-weight:400;line-height:1.1;margin:8px 0 0}.summary{font:12px/1.8 monospace;color:var(--muted);text-align:right;white-space:nowrap}.tools{display:flex;align-items:center;gap:10px;flex-wrap:wrap;margin:18px 0}select,button,a.button{background:#2b3224;color:var(--ink);font:13px monospace;border:1px solid #778667;padding:10px 13px;border-radius:0;max-width:100%;cursor:pointer;text-decoration:none}button.active{background:var(--accent);color:var(--bg)}button:disabled{opacity:.4}.tools label{font:12px monospace;color:var(--muted);display:flex;gap:8px;align-items:center}.comparison{display:grid;grid-template-columns:1fr 1fr;gap:18px}.panel{min-width:0}.panel h2{font:12px monospace;letter-spacing:.08em;font-weight:400;margin:0 0 9px;color:var(--muted)}.viewport{height:clamp(300px,52vw,600px);background:#11150f;border:1px solid var(--rule);position:relative;overflow:hidden}.viewport img{width:100%;height:100%;object-fit:contain;display:block}iframe{border:0;width:100%;height:100%;display:block}.badge{position:absolute;left:10px;bottom:10px;pointer-events:none;font:11px monospace;background:#171916db;padding:6px 8px;color:#c9d5b4}.help{font-size:13px;color:var(--muted);margin:12px 0;max-width:1000px}.frames{display:flex;overflow:auto;gap:8px;margin:16px 0;padding-bottom:8px;max-width:100%}.frame{padding:0;flex:0 0 128px;background:none;text-align:left}.frame img{width:126px;height:94px;object-fit:contain;display:block;background:#0d100b}.frame span{padding:5px 7px;display:block;font:10px monospace}.frame.active{border:2px solid var(--accent)}.quality{margin-top:24px;padding:18px 0;border-top:1px solid var(--rule)}.quality p{margin:8px 0;color:var(--muted);font-size:14px}.quality strong{font-weight:400;color:#e4c39b}.quality summary{cursor:pointer;font-size:16px}a{color:var(--accent)}table{width:100%;border-collapse:collapse;font:12px/1.6 monospace;margin:16px 0}td,th{text-align:left;padding:7px 12px;border-bottom:1px solid #39432f}.pass{color:#c8de9a}.fail{color:#efb693}.none{color:#a7ad9d}.error{color:#efb693;white-space:pre-wrap}.table-scroll{overflow:auto}:focus-visible{outline:3px solid var(--accent);outline-offset:3px}@media(max-width:760px){main{padding:16px}header{display:block}.summary{text-align:left;margin-top:14px;white-space:normal}.comparison{grid-template-columns:1fr}.viewport{height:clamp(240px,72vw,440px)}.tools label{flex-wrap:wrap}.tools select{width:100%}.tools .video-label{width:100%}}</style>
<main><header><div><div class="label">NEVERHOOD / ПЕРВАЯ НАРУЖНАЯ ЗОНА</div><h1>Исходник и восстановленная локация</h1></div><div class="summary" id="summary"></div></header>
<p id="acceptance" style="padding:10px 14px;border:1px solid #875a48;color:#efb693" role="status"></p>
<div class="tools"><label class="video-label">Ролик <select id="video" aria-label="Выбранный ролик"></select></label><button id="source-view" class="active">Как в исходнике</button><button id="overview">Показать всю локацию</button><label>Размер точек <input id="size" type="range" min="1" max="5" step=".5" value="3.5"></label><a class="button" id="download">Скачать 3D / PLY</a></div>
<div class="comparison"><section class="panel"><h2>1 / НАСТОЯЩИЙ КАДР ИЗ ИГРЫ</h2><div class="viewport"><img id="native" alt="Исходный кадр выбранного ролика"><div class="badge" id="native-label"></div></div></section><section class="panel"><h2>2 / ТЕ ЖЕ ОБЪЕКТЫ В ОБЩЕЙ 3D-СИСТЕМЕ</h2><div class="viewport"><iframe id="scene" src="viewer.html" title="Единая восстановленная 3D-локация" allow="fullscreen"></iframe><div class="badge" id="view-label">Вид исходной камеры</div></div></section></div>
<p class="help">Слева исходное изображение, справа цветное облако в той же камере. Тёмные участки справа означают отсутствие точек в этом ракурсе. «Показать всю локацию» отдаляет камеру, не меняя модель. В 3D можно тянуть мышью для обзора, кликнуть и летать WASD; Esc освобождает мышь.</p>
<p id="inference-note" class="help" hidden>Глубина спрогнозирована исходной нейросетью с общими камерами. Цвета взяты из игровых кадров. Это не трёхкамерно измеренная глубина; точное совпадение исходного ракурса само по себе не проверяет пространственную форму.</p>
<div class="frames" id="frames" aria-label="Кадры выбранного ролика"></div><div id="error" class="error" role="alert"></div>
<section class="quality"><div id="quality-summary"></div><p>Это наблюдённая часть локации в виде цветных точек, не замкнутый меш. Скрытые стороны, толщина стен и точное поле зрения не восстановлены как известные величины.</p><details><summary>Результаты проверки на новых кадрах</summary><p>Эти кадры не использовались при построении. Геометрия и калибровка заморожены; поза проверочного кадра подбиралась только по одной группе признаков, ошибка измерялась на другой. Непройденные и непроверяемые случаи не скрыты.</p><div class="table-scroll"><table><thead><tr><th>Ролик / кадр</th><th>Результат</th><th>Медиана / p90, px</th></tr></thead><tbody id="tests"></tbody></table></div><a id="test-data">Численные результаты проверки</a></details></section></main>
<script>
const data=__DATA__, $=s=>document.querySelector(s), iframe=$('#scene');let active=data.initial,ready=false;
$('#inference-note').hidden=!data.inferredGeometry;
$('#acceptance').textContent=data.acceptance?.passed?'Приёмка наблюдённой геометрии пройдена.':'ПРИЁМКА НЕ ПРОЙДЕНА. '+(data.acceptance?.reasons||['Эту реконструкцию нельзя считать готовой картой.']).join(' ');
function api(){return iframe.contentWindow.flightViewer}
function size(){const control=iframe.contentDocument.querySelector('#point-size');control.value=$('#size').value;control.dispatchEvent(new iframe.contentWindow.Event('input',{bubbles:true}))}
function selectCamera(index){active=index;const c=data.cameras[index],v=$('#video').value,alias=c.aliases.find(a=>a.videoId===v)||c.aliases[0];$('#native').src=c.image;$('#native-label').textContent=`Ролик ${String(data.videos.indexOf(alias.videoId)+1).padStart(2,'0')} / кадр ${alias.frame}`;$('#view-label').textContent=data.inferredGeometry?'Нейросетевая геометрия / оценённая камера':c.supportedPixels?'Вид исходной камеры':'В этой камере плотная геометрия подтверждена частично';$('#source-view').classList.add('active');$('#overview').classList.remove('active');for(const b of $('#frames').children)b.classList.toggle('active',Number(b.dataset.index)===index);if(ready)api().jumpToSource(index)}
function selectVideo(v,preferred=null){$('#video').value=v;$('#frames').replaceChildren();const list=data.cameras.filter(c=>c.aliases.some(a=>a.videoId===v)).sort((a,b)=>a.aliases.find(r=>r.videoId===v).frame-b.aliases.find(r=>r.videoId===v).frame);for(const c of list){const alias=c.aliases.find(a=>a.videoId===v),b=document.createElement('button');b.className='frame';b.dataset.index=c.index;const im=document.createElement('img');im.src=c.image;im.alt=`Кадр ${alias.frame}`;im.loading='lazy';const text=document.createElement('span');text.textContent=`КАДР ${alias.frame}`;b.append(im,text);b.onclick=()=>selectCamera(c.index);$('#frames').append(b)}const best=list.find(c=>c.index===preferred)||list.reduce((a,b)=>a.supportedPixels>=b.supportedPixels?a:b);selectCamera(best.index)}
data.videos.forEach((v,i)=>$('#video').add(new Option(`${String(i+1).padStart(2,'0')} / ${v}`,v)));$('#video').onchange=e=>selectVideo(e.target.value);$('#download').href=data.ply;$('#download').download='neverhood-first-outdoor.ply';$('#summary').textContent=`${data.videos.length}/34 ролика в одной системе · ${data.registeredCameras} камер · ${data.points.toLocaleString('ru')} цветных точек`;
$('#source-view').onclick=()=>selectCamera(active);$('#overview').onclick=()=>{if(!ready)return;api().overview();$('#view-label').textContent='Общий вид той же модели';$('#overview').classList.add('active');$('#source-view').classList.remove('active')};$('#size').oninput=()=>{if(ready)size()};
iframe.onload=()=>{if(!api()){const message=iframe.contentDocument.querySelector('#error')?.textContent;$('#error').textContent=message||'Не удалось загрузить 3D. Исходные кадры и PLY доступны.';return}ready=true;size();selectCamera(active)};
$('#quality-summary').innerHTML=`<strong>Проверка новых кадров: ${data.passed} прошли, ${data.failed} не прошли, ${data.unscorable} недостаточно данных.</strong>`;
$('#test-data').href=data.tests;for(const row of data.frames){const tr=document.createElement('tr'),name=document.createElement('td'),status=document.createElement('td'),errors=document.createElement('td'),label=`${String(data.videos.indexOf(row.videoId)+1).padStart(2,'0')} / ${row.frame}`;if(row.image){const a=document.createElement('a');a.href=row.image;a.target='_blank';a.rel='noopener';a.textContent=label+' / открыть кадр';name.append(a)}else name.textContent=label;status.className=row.accepted?'pass':row.status==='localized'?'fail':'none';status.textContent=row.accepted?'Пройдено':row.status==='localized'?'Не пройдено':'Недостаточно соответствий';errors.textContent=row.median==null?'нет':`${row.median.toFixed(2)} / ${row.p90.toFixed(2)}`;tr.append(name,status,errors);$('#tests').append(tr)}
selectVideo(data.cameras[data.initial].aliases[0].videoId,data.initial);window.selectedResult={get state(){return {ready,active,videos:data.videos.length,points:data.points,overview:$('#overview').classList.contains('active'),geometry:ready?api().state:null}}};
</script></html>'''


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--dense', type=Path, required=True)
    parser.add_argument('--validation', type=Path, required=True)
    parser.add_argument('--output', type=Path, default=LIVE)
    parser.add_argument('--reference-camera', help='Use an identical native image for before/after visual comparison')
    parser.add_argument('--visual-review', type=Path, help='Free-view acceptance bound to the exact dense cloud SHA256')
    args = parser.parse_args()
    print(publish(args.dense, args.validation, args.output, args.reference_camera, args.visual_review))

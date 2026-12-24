#!/usr/bin/env python3
"""Show raw joint point maps with source filters, without creating surfaces."""
import argparse
from html import escape
import json
from pathlib import Path

import numpy as np

from world_flight_viewer import export_viewer

WORLD=Path(__file__).resolve().parents[1]/'data/world-reconstruction'


def display_indices(groups,maximum):
    groups=np.asarray(groups)
    if len(groups)<=maximum:return np.arange(len(groups))
    unique=np.unique(groups)
    if maximum<len(unique):raise ValueError('Point budget must represent every source image')
    quota=max(1,maximum//len(unique));chosen=[]
    for group in unique:
        indices=np.flatnonzero(groups==group)
        chosen.append(indices[np.linspace(0,len(indices)-1,min(quota,len(indices)),dtype=int)])
    return np.sort(np.concatenate(chosen))


def export_cloud(output,maximum=2500000,geometry_note=None):
    output=Path(output).resolve()
    manifest=json.loads((output/'manifest.json').read_text())
    selected=manifest['selectedVideos'];inputs=manifest['inputs']
    groups=[dict(videoIds=sorted({a['videoId'] for a in image['aliases']})) for image in inputs]
    represented={v for group in groups for v in group['videoIds']}
    if set(selected)!=represented:raise ValueError('Viewer cannot silently omit selected videos')
    with np.load(output/'cloud.npz',allow_pickle=False) as archive:
        vertices,colors,source=[archive[k] for k in ('vertices','colors','input_indices')]
    if not np.isfinite(vertices).all():raise ValueError('Point positions must be finite')
    raw_points=len(vertices)
    keep=display_indices(source,maximum)
    vertices,colors,source=vertices[keep],colors[keep],source[keep]
    cameras=json.loads((output/'cameras.json').read_text())
    initial=cameras['cameras'][0]['sample']['sourceFrame']
    kind='stitched' if (output/'transforms.json').exists() else 'local' if len(selected)==1 else 'joint'
    heading={'joint':'Все выбранные видео.<br>Одно совместное облако.',
              'stitched':'Автоматически сшитая компонента.', 'local':'Отдельное облако одного ролика.'}[kind]
    if geometry_note:
        heading='Облако после согласования камер.'
    construction=geometry_note or 'Это сырые предсказанные 3D-точки, не меш и не принятая модель мира.'
    ply_name='pointcloud.ply' if (output/'pointcloud.ply').exists() else 'cloud.ply'
    viewer=export_viewer(output,point_arrays=(vertices,colors),initial_frame=initial,
        preserve_orbit=False,title=f'Облако точек / видео: {len(selected)}',
        warning=construction+' Поверхности и толщина стен не подтверждены. Масштаб оценочный. Фильтр позволяет проверить вклад каждого ролика; цвета роликов обозначают первичный источник совпадающих кадров.',
        point_groups=source,point_inputs=groups,video_ids=selected)
    html=viewer.read_text()
    start=html.index('<section><a href="index.html">')
    end=html.index('</section>',start)+len('</section>')
    html=html[:start]+f'<section><a href="index.html">Исходники и результат</a><a href="{ply_name}">Скачать облако PLY</a><a href="predictions.npz">Численные предсказания</a></section>'+html[end:]
    viewer.write_text(html)
    (output/'viewer-summary.json').write_text(json.dumps(dict(raw_points=raw_points,display_points=len(vertices),
        sampling='Uniform within every input image; visualization only. Original cloud and PLY unchanged.',
        selected_videos=len(selected)),indent=2)+'\n')
    observations=sum(len(image['aliases']) for image in inputs)
    def image_url(item):
        path=Path(item['file'])
        return '/'+path.resolve().relative_to(WORLD).as_posix() if path.is_absolute() else path.as_posix()
    rows=[]
    for video in selected:
        references=[(i,image,alias) for i,image in enumerate(inputs) for alias in image['aliases'] if alias['videoId']==video]
        thumbs=''.join(f'<figure><img loading="lazy" src="{escape(image_url(image))}" alt="{video} кадр {alias["frame"]}"><figcaption>Кадр {alias["frame"]} · общий вход {i}</figcaption></figure>' for i,image,alias in references)
        rows.append(f'<section class="source"><h2>{video}</h2><div class="frames">{thumbs}</div></section>')
    page=f'''<!doctype html><html lang="ru"><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><link rel="icon" href="data:,"><title>Совместное облако выбранных видео</title><style>
*{{box-sizing:border-box}}body{{background:#171916;color:#eee9da;margin:0;font:16px/1.5 Georgia,serif}}main{{max-width:1300px;margin:auto;padding:30px 20px}}h1{{font-size:clamp(30px,5vw,52px);font-weight:400}}a{{color:#d3dca3}}.action{{display:inline-block;border:1px solid #8b9870;padding:14px 22px;background:#30362a;margin:12px 12px 12px 0}}.notice{{padding:16px;border-left:3px solid #dab365;background:#23271e}}.source{{border-top:1px solid #48523d;margin-top:22px;padding-top:12px}}h2,figcaption,.meta{{font:13px monospace}}.frames{{display:flex;gap:12px;flex-wrap:wrap}}figure{{margin:0;flex:0 1 320px}}img{{width:100%;height:auto}}figcaption{{padding:5px 0;color:#b6bda7}}iframe{{width:100%;height:75vh;border:1px solid #667050}}</style><main>
<p class="meta">ПЕРВАЯ НАРУЖНАЯ ЗОНА / АВТОМАТИЧЕСКИЙ ЭКСПЕРИМЕНТ</p><h1>{heading}</h1>
<p class="notice">Вход: {len(selected)} ролика, {observations} исходных наблюдений, {len(inputs)} уникальных изображений. Повторяющиеся изображения сохраняют привязку ко всем роликам. {escape(construction)} В браузере показано {len(vertices):,} из {raw_points:,} точек; исходный NPZ и PLY не сокращены.</p>
<a class="action" href="viewer.html" target="_blank" rel="noopener">Открыть облако и свободный полёт</a><a href="{ply_name}">PLY</a> · <a href="manifest.json">Состав входа</a> · <a href="run.json">Прогон</a>
<p>В просмотре можно оставить один ролик, включить цвета источников и менять размер точек. WASD: полёт, мышь: обзор, Q/Space: вверх, E: вниз, Shift: ускорение, колесо: скорость.</p>
<details><summary>Загрузить просмотр здесь</summary><iframe title="Совместное облако точек"></iframe></details>
<h2>Все исходные наблюдения по роликам</h2>{''.join(rows)}</main><script>const d=document.querySelector('details'),f=d.querySelector('iframe');d.ontoggle=()=>{{if(d.open)f.src='viewer.html';else f.removeAttribute('src')}};</script></html>'''
    (output/'index.html').write_text(page)
    return viewer


def export_stitched(output,joint):
    output,joint=Path(output).resolve(),Path(joint).resolve()
    summary=json.loads((output/'summary.json').read_text())
    components=[];covered=set()
    for directory in sorted((output/'components').glob('component-*')):
        manifest=json.loads((directory/'manifest.json').read_text())
        ids=set(manifest['selectedVideos'])
        if covered & ids:raise ValueError('A video appears in more than one disconnected component')
        covered.update(ids);export_cloud(directory)
        view=json.loads((directory/'viewer-summary.json').read_text())
        components.append(dict(id=directory.name,videos=manifest['selectedVideos'],**view))
    expected=json.loads((output/'manifest.json').read_text())['selectedVideos']
    if covered!=set(expected):raise ValueError('Fallback components must account for every selected movie')
    clips=[]
    for video in expected:
        directory=output/'clips'/video
        export_cloud(directory)
        clips.append(f'<li><a href="clips/{video}/index.html">{video}: отдельное облако</a></li>')
    components.sort(key=lambda c:-len(c['videos']))
    cards=''.join(f'<section><h2>{c["id"]}: видео {len(c["videos"])}</h2><p>{" · ".join(c["videos"])}</p><p>{c["raw_points"]:,} точек, в просмотре {c["display_points"]:,}.</p><a href="components/{c["id"]}/viewer.html">Открыть облако</a> · <a href="components/{c["id"]}/index.html">Источники и файлы</a></section>' for c in components)
    page=f'''<!doctype html><html lang="ru"><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><link rel="icon" href="data:,"><title>Два автоматических способа: результат</title><style>body{{margin:0;background:#171916;color:#eee9da;font:17px/1.6 Georgia,serif}}main{{max-width:1200px;margin:auto;padding:30px 20px}}h1{{font-size:clamp(30px,5vw,54px);font-weight:400}}h2{{font-weight:400}}a{{color:#d3dca3}}section{{border-top:1px solid #58644b;padding:18px 0}}p{{overflow-wrap:anywhere}}.warning{{border-left:3px solid #d5a16a;padding:16px;background:#28291f}}li{{padding:5px}}.meta{{font:13px monospace}}</style><main>
<h1>34 видео.<br>Два автоматических способа.</h1>
<p class="warning"><strong>Одна общая карта не получена.</strong> Первый совместный прогон несогласован. Независимые облака автоматически сошлись только частично. Здесь {summary['components']} независимых систем координат; их нельзя произвольно наложить и объявить единой сценой.</p>
<section><h2>1. Все видео вместе</h2><p>34 ролика, 102 кадра, один вызов модели. 1,94 млн точек. Проверка совпадений: медиана 5,41%, p90 22,72% глубины, что превышает заданные допуски. Эти оценки не являются известной точностью относительно реального мира.</p><a href="/{joint.relative_to(WORLD).as_posix()}/viewer.html">Открыть совместное облако</a> · <a href="/{joint.relative_to(WORLD).as_posix()}/index.html">Исходники и полный результат</a></section>
<section><h2>2. Отдельные облака и автоматическая сшивка</h2><p>{summary['successfulVideos']} / {summary['selectedVideos']} роликов обработаны отдельно, {summary['observations']} кадров. Всего {summary['rawColoredPoints']:,} цветных точек.</p><p>Получено {summary['anchors']} автоматических общих XYZ-треков; в трёх и более видео видны {summary['threePlusVideoTracks']}. Независимых замкнутых треугольников одного признака: {summary['closedThreeVideoFeatureCycles']}. Автоматические совпадения не считаются безусловно истинной физической идентичностью.</p><p>Размеры сшитых компонент: {', '.join(map(str,summary['componentSizes']))}. Качество принятого поднабора связей нельзя переносить на отвергнутые или несвязанные ролики.</p></section>
<h2>Компоненты, без выдуманного взаимного расположения</h2>{cards}
<details><summary>Все 34 отдельных облака</summary><ul>{''.join(clips)}</ul></details>
<section><a href="summary.json">Численные итоги</a> · <a href="automatic-edges.json">Принятые и отклонённые связи</a> · <a href="automatic-inputs.json">Происхождение автоматических якорей</a></section>
<p class="meta">Только выбранная наружная зона. Меши и объёмные стены не создавались. Исходный пользовательский проект не менялся.</p></main></html>'''
    (output/'index.html').write_text(page)
    (output/'viewer-index.json').write_text(json.dumps(dict(components=components,coveredVideos=sorted(covered),
        joint=str(joint),claim='Disconnected components, not one aligned world'),indent=2)+'\n')
    return output/'index.html'


if __name__=='__main__':
    parser=argparse.ArgumentParser(description=__doc__);parser.add_argument('output',type=Path)
    parser.add_argument('--stitched',action='store_true')
    parser.add_argument('--joint',type=Path,default=WORLD/'selected-auto-20261025T080749Z')
    args=parser.parse_args();print(export_stitched(args.output,args.joint) if args.stitched else export_cloud(args.output))

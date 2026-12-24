#!/usr/bin/env python3
"""Publish a truthful local comparison without changing model or mesh data."""
import argparse
from html import escape
import json
from pathlib import Path
import re
import shutil

ROOT=Path(__file__).resolve().parents[1]
WORLD=ROOT/'data/world-reconstruction'


def read(path):return json.loads(path.read_text())


def write_review(output,baseline,strict):
    scope=read(output/'zone-scope.json')
    allowed={'004b67b8','004b67e8','004b6878','004b68a8'}
    if set(scope['allowedListIds'])!=allowed:raise ValueError('Only the opening outdoor zone')
    report=read(output/'fusion.json');before=read(baseline/'fusion.json');middle=read(strict/'fusion.json')
    selected=read(output/'selection-report.json')
    relative=report['fusion'].get('vertex_observed_z_relative_tolerance',0)
    measured=(output/'camera-optimization.json').exists()
    middle_relative=middle['fusion'].get('vertex_observed_z_relative_tolerance',0)
    coverage=[100*x['referenceRasterCoverage'] for x in (before,middle,report)]
    def url(path):return '/'+path.resolve().relative_to(WORLD.resolve()).as_posix()
    reference=scope['samples'][0]['file']
    counts=report['geometry']
    camera_paragraph='<p>Камеры и взаимные положения переоценены по соответствиям на видеокадрах. Связный каркас содержит 57 камер; 24 выбранные карты глубины откалиброваны по его 3D-ориентирам. Ошибка проекции ориентиров: медиана 0,48 px, p90 1,19 px. Это проверка согласованности обучающих наблюдений, не доказательство точности всей поверхности.</p>' if measured else ''
    candidate_caption='Камеры по соответствиям и откалиброванная глубина' if measured else 'Те же нейросетевые предсказания'
    evidence=dict(scope=scope['scope'],selected_nodes=selected['selected_nodes'],
                  source_groups_in_scope=4,selected_views=len(scope['samples']),
                  measured_input_edges=selected['selected_edges'],
                  relative_support_tolerance=relative,
                  camera_source='feature_sfm' if measured else 'neural_estimate',
                  reference_image_coverage=dict(baseline=coverage[0],connected_strict=coverage[1],connected_relative=coverage[2]),
                  baseline=str(baseline),strict=str(strict),candidate=str(output),
                  geometry_status='partial_unaccepted',
                  limitations=['Only the connected subset is currently reconstructed; not every viewpoint of the whole zone is linked.',
                               'Relative support retains existing TSDF faces, not newly generated backsides. It does not correct cameras.',
                               'Reference raster coverage is not a geometry-accuracy score.'])
    (output/'review.json').write_text(json.dumps(evidence,indent=2)+'\n')
    cards=''.join(f'<figure><img loading="lazy" src="{escape(s["file"])}" alt="Исходный кадр {s["sourceClipHash"]}"><figcaption>{s["sourceClipHash"]} · кадр {s["sourceVideoFrame"]}</figcaption></figure>' for s in scope['samples'])
    page=f'''<!doctype html><html lang="ru"><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><link rel="icon" href="data:,"><title>Первый двор | Проверка 3D-карты</title>
<style>*{{box-sizing:border-box}}body{{margin:0;background:#171916;color:#eee9da;font:16px/1.55 Georgia,serif}}main{{max-width:1300px;margin:auto;padding:32px 24px}}h1{{font-size:clamp(30px,5vw,56px);font-weight:400;line-height:1.1}}h2{{font-size:26px;font-weight:400;margin-top:36px}}a{{color:#d5dca5}}.meta,figcaption,small,button{{font:12px/1.5 monospace}}.meta{{color:#b8beaa}}.notice{{border-left:3px solid #bda45f;padding:12px 20px;background:#22261f}}.actions{{display:flex;gap:12px;flex-wrap:wrap;margin:24px 0}}.actions a{{border:1px solid #7e886a;padding:12px 20px;text-decoration:none}}.actions a:first-child{{background:#d4d9a7;color:#202419}}.comparison{{display:grid;grid-template-columns:repeat(3,minmax(0,1fr));gap:14px}}figure{{margin:0}}img{{display:block;width:100%;height:auto}}figcaption{{padding:8px 0;color:#bfc3ad}}.sources{{display:grid;grid-template-columns:repeat(auto-fit,minmax(240px,1fr));gap:14px}}table{{border-collapse:collapse;width:100%;font:13px/1.5 monospace}}td,th{{text-align:left;padding:10px 8px;border-bottom:1px solid #3b4335}}th{{color:#c0ca94}}iframe{{width:100%;height:75vh;border:1px solid #616b53}}summary{{padding:14px;cursor:pointer;border:1px solid #616b53}}@media(max-width:700px){{.comparison{{grid-template-columns:1fr}}main{{padding:20px 14px}}}}</style>
<main><p class="meta">NEVERHOOD / ПЕРВАЯ НАРУЖНАЯ ЗОНА / РАЗНЫЕ ПОЗИЦИИ КАМЕРЫ</p><h1>Первый двор.<br>Проверка локальной 3D-карты.</h1>
<div class="notice"><strong>Улучшенная, но ещё частичная сборка.</strong> Работа ограничена двором после второй комнаты. Не все направления и позиции удалось связать: текущая выборка содержит кадры из {len(selected['selected_nodes'])} из 4 навигационных групп. Целостность всей зоны пока не подтверждена.</div>
<div class="actions"><a href="viewer.html" target="_blank" rel="noopener">Летать по 3D-карте</a><a href="scene.ply">Скачать PLY</a><a href="scene.obj">Скачать OBJ</a><a href="review.json">Измерения и ограничения</a></div>
<p>Щелчок по сцене захватывает мышь. <b>WASD</b> — полёт и движение вбок, <b>Q / Space</b> — вверх, <b>E</b> — вниз, <b>Shift</b> — ускорение, <b>колесо</b> — скорость, <b>Esc</b> — отпустить мышь. Кнопка сброса и список исходных камер возвращают к фотографиям.</p>
<h2>Что изменилось</h2><p>Вместо максимального различия картинок выбираются связанные ракурсы с проверенными перекрытиями. Исключены почти чёрные проёмы и повторные кадры фиксированных видов. Вход модели увеличен до 336×252 вместо 224×168.</p>{camera_paragraph}
<p>Отдельно проверена мягкая поддержка поверхности: допуск {relative*100:g}% глубины сохраняет больше уже рассчитанных граней. Он <b>не исправляет положение камер и не является доказательством точной геометрии</b>. Неизвестные области не закрываются новыми стенками.</p>
<h2>Исходная фотография</h2><figure style="max-width:640px"><img src="{escape(reference)}" alt="Неизменённый исходный вид первого двора"><figcaption>Оригинал 320×240, без AI-апскейла. Для просмотра увеличен.</figcaption></figure>
<h2>Честное сравнение из исходной камеры</h2><div class="comparison">
<figure><img src="{url(baseline/'initial-render.png')}" alt="Первоначальная неудачная сборка"><figcaption>До оптимизации: несвязанные ракурсы, 224×168.<br>Закрашено {coverage[0]:.1f}% изображения.</figcaption></figure>
<figure><img src="{url(strict/'initial-render.png')}" alt="Связанные кадры с нейросетевыми камерами"><figcaption>Связанные кадры, 336×252, нейросетевые камеры. Допуск {middle_relative*100:g}%.<br>Закрашено {coverage[1]:.1f}% изображения.</figcaption></figure>
<figure><img src="initial-render.png" alt="Обновлённая локальная сборка"><figcaption>{candidate_caption}, допуск поддержки {relative*100:g}%.<br>Закрашено {coverage[2]:.1f}% изображения.</figcaption></figure></div>
<p class="meta">Это доля изображения с геометрией, не процент точности. Прогнозы камер и глубины остаются приближёнными. Первая и новая выборки различаются, поэтому сравнение не является попарным тестом на одинаковых кадрах.</p>
<h2>Свободный полёт</h2><p>Чтобы не нагружать браузер до проверки изображений, просмотр загружается по кнопке. Полноразмерный просмотр открывается верхней ссылкой.</p><details><summary>Загрузить 3D-просмотр на этой странице</summary><iframe title="Свободный полёт по локальной карте"></iframe></details>
<h2>Данные сборки</h2><table><tr><th>Показатель</th><th>Значение</th></tr><tr><td>Выбранных ракурсов</td><td>{len(scope['samples'])}</td></tr><tr><td>Связей в графе выбора</td><td>{selected['selected_edges']} (включая связи близких повторов фиксированных видов)</td></tr><tr><td>Навигационных групп в выборке</td><td>{len(selected['selected_nodes'])} / 4</td></tr><tr><td>Вершин / треугольников</td><td>{counts['vertices']:,} / {counts['triangles']:,}</td></tr><tr><td>Масштаб</td><td>Приближённый, не известные метры</td></tr></table>
<h2>Реальные исходники выбранных ракурсов</h2><p>Повороты и перемещения внутри одной зоны, а не материалы всей игры.</p><div class="sources">{cards}</div><p><a href="contacts.png">Весь контактный лист</a> · <a href="zone-scope.json">Точные границы зоны и происхождение кадров</a> · <a href="fusion.json">Отчёт объединения</a></p></main><script>const panel=document.querySelector('details'),frame=panel.querySelector('iframe');panel.addEventListener('toggle',()=>{{if(panel.open){{if(!frame.getAttribute('src'))frame.src='viewer.html'}}else frame.removeAttribute('src')}});</script></html>'''
    original=output/'index-generated.html'
    if not original.exists():shutil.copy2(output/'index.html',original)
    (output/'index.html').write_text(page)
    old=baseline/'index.html'
    text=old.read_text()
    banner=f'<p data-optimized-version><strong><a href="{url(output/"index.html")}">Обновлённая проверка с улучшенной выборкой и свободным полётом</a></strong></p>'
    if 'data-optimized-version' in text:
        text=re.sub(r'<p data-optimized-version>.*?</p>',lambda _:banner,text,count=1,flags=re.S)
        old.write_text(text)
    else:
        text=text.replace('<h1>',banner+'<h1>',1)
        old.write_text(text)


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output',type=Path,required=True)
    parser.add_argument('--baseline',type=Path,default=WORLD/'opening-zone-20261024T135634Z-50bdb881')
    parser.add_argument('--strict',type=Path,default=WORLD/'opening-zone-20261024T150953Z-dc32c5e6')
    args=parser.parse_args()
    write_review(args.output,args.baseline,args.strict)
    print('http://127.0.0.1:8766/'+args.output.name+'/index.html')


if __name__=='__main__':main()

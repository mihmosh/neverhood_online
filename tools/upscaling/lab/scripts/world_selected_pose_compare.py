#!/usr/bin/env python3
"""Export equal-point-count before/after views of the proven pose failures."""
import argparse
from html import escape
import json
from pathlib import Path

import numpy as np

from world_cloud_viewer import export_cloud
from world_selected_auto import export, save


def build(correction):
    correction = Path(correction).resolve()
    report = json.loads((correction/'report.json').read_text())
    source = Path(report['source'])
    manifest = json.loads((source/'manifest.json').read_text())
    poses = json.loads((correction/'poses.json').read_text())
    with np.load(source/'predictions.npz', allow_pickle=False) as archive:
        original = {k: archive[k] for k in ('pts3d_cam', 'rgb', 'intrinsics', 'depth_z')}
    destination = correction/'pair-comparisons'
    destination.mkdir(exist_ok=False)
    cards = []
    for example in report['examples']:
        members = example['inputs']
        pair = destination/('pair-'+'-'.join(f'{i:03d}' for i in members))
        pair.mkdir()
        counts = []
        for phase in ('before', 'after'):
            output = pair/phase
            output.mkdir()
            subset = dict(manifest)
            subset['inputs'] = [dict(manifest['inputs'][i], originalInputIndex=i,
                                     file=str(source/manifest['inputs'][i]['file'])) for i in members]
            videos = {a['videoId'] for s in subset['inputs'] for a in s['aliases']}
            subset['selectedVideos'] = [v for v in manifest['selectedVideos'] if v in videos]
            subset['observations'] = [dict(o, inputIndex=members.index(o['inputIndex']))
                                      for o in manifest['observations'] if o['inputIndex'] in members]
            subset['geometryConstruction'] = f'Causal pose diagnostic ({phase}): identical local points, RGB and depths; no filtering or fusion.'
            subset['cameraSemantics'] = 'Original camera poses' if phase == 'before' else 'Corrected rigid camera poses'
            data = {k: value[members].copy() for k, value in original.items()}
            data['camera_poses'] = np.asarray(poses[phase])[members]
            data['pts3d'] = np.stack([local @ pose[:3, :3].T+pose[:3, 3]
                                     for local, pose in zip(data['pts3d_cam'], data['camera_poses'])]).astype(np.float32)
            np.testing.assert_array_equal(data['pts3d_cam'], original['pts3d_cam'][members])
            np.savez_compressed(output/'predictions.npz', **data)
            save(output/'manifest.json', subset)
            summary = export(output, data, subset)
            counts.append(summary['points'])
            save(output/'run.json', dict(status='diagnostic', phase=phase, source=str(source),
                                        correction=str(correction), originalInputs=members, cloud=summary))
            note = ('До исправления: исходные камеры. ' if phase == 'before' else 'После исправления: согласованные камеры. ')
            export_cloud(output, geometry_note=note+'В обеих версиях одинаковые локальные точки, глубина и RGB; ничего не удалено и не слито.')
        if counts[0] != counts[1]:
            raise ValueError('Before/after comparison must retain identical point counts')
        before = example['before']['median']*100
        after = example['after']['median']*100
        names = ' / '.join(manifest['inputs'][i]['sourceClipHash'] for i in members)
        cards.append(f'<section><h2>{escape(names)}</h2><p>Одинаковых исходных точек: {counts[0]:,}. '
                     f'Расхождение на совпадающих пикселях: {before:.2f}% → {after:.2f}% глубины.</p>'
                     f'<a href="{pair.name}/before/viewer.html">До исправления</a> · '
                     f'<a href="{pair.name}/after/viewer.html">После исправления</a></section>')
    components = []
    covered = []
    for component in report['components']:
        path = correction/Path(component['path']).name
        if not (path/'run.json').exists():
            path.mkdir(exist_ok=True)
            save(path/'run.json', dict(status='pose_corrected_component', source=str(source),
                                      correctionReport='../report.json', originalInputs=component['originalInputs'],
                                      acceptedAsCompleteWorld=False))
        export_cloud(path, geometry_note='Согласованы только жёсткие позы камер. Исходные локальные точки, лучи, глубина и RGB сохранены. Компоненты не объединены произвольно.')
        covered.extend(component['originalInputs'])
        components.append(f'<li><a href="{path.name}/viewer.html">{path.name}: {component["views"]} кадров, {component["points"]:,} точек</a></li>')
    if sorted(covered) != list(range(len(manifest['inputs']))):
        raise ValueError('Corrected components must retain every original input exactly once')
    page = ('<!doctype html><html lang="ru"><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">'
            '<link rel="icon" href="data:,"><title>Причина двоения: проверка поз камер</title>'
            '<style>body{max-width:1100px;margin:36px auto;padding:0 20px;background:#171916;color:#eee9da;font:18px/1.6 Georgia,serif}'
            'a{color:#d3dca3}section{border-top:1px solid #58644b;padding:16px 0}h1{font-weight:400}p,li{overflow-wrap:anywhere}</style>'
            '<h1>Двоение из-за несовместимых камер</h1><p>Сравнение одного и того же набора точек до и после исправления поз. '
            'Локальная форма облака, глубина и цвета не изменены. Это проверка причины дефекта, не заявление о готовой карте.</p>'
            + ''.join(card.replace('href="pair-', 'href="pair-comparisons/pair-') for card in cards)
            + f'<h2>Все исходные данные сохранены</h2><p>{len(manifest["selectedVideos"])} видео, {len(covered)} кадров. '
              'Оставшиеся ошибки формы не скрыты: независимые компоненты показаны отдельно.</p><ul>'
            + ''.join(components) + '</ul></html>')
    (correction/'index.html').write_text(page)
    return correction/'index.html'


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('correction', type=Path)
    print(build(parser.parse_args().correction))

#!/usr/bin/env python3
"""Read-only live quality dashboard; never loads a model or changes batch files."""
import argparse
from collections import defaultdict
from datetime import datetime, timezone
import hashlib
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import shutil
import statistics
import threading
import time
from urllib.parse import quote, urlsplit

ROOT=Path(__file__).resolve().parents[1]
WORLD=ROOT/'data/world-reconstruction'
CACHE=WORLD/'game-frames-20261024T101550Z-ce37b38c'
BATCH=WORLD/'allgame-gpu-full-20261024'


def read_json(path,default=None):
    try:
        return json.loads(path.read_text())
    except (OSError,ValueError):
        return default


def read_rows(path):
    try:
        return [json.loads(line) for line in path.read_text().splitlines() if line.strip()]
    except (OSError,ValueError):
        return []


class QualityState:
    def __init__(self,world=WORLD,batch=BATCH,cache=CACHE):
        self.world,self.batch,self.cache=map(Path,(world,batch,cache))
        self.jobs=read_rows(self.cache/'ready-queue.jsonl')
        plan=read_json(self.batch/'plan.json',{})
        planned={job['source_id']:job for job in plan.get('jobs',[])}
        self.wanted={job['source_id']:{s['content_key'] for s in planned.get(job['source_id'],job)['samples']}
                     for job in self.jobs}
        self.inputs=read_json(self.cache/'status.json',{})
        self.cached_images=len(read_rows(self.cache/'image-cache.jsonl'))
        self.records={}
        self.lock=threading.Lock()
        self.last=0
        self.cached=None
        self.cases=self.build_cases()

    def url(self,path):
        try:
            relative=Path(path).resolve().relative_to(self.world.resolve())
            return '/'+quote(relative.as_posix(),safe='/')
        except ValueError:
            return None

    def build_cases(self):
        definitions=[
            ('baseline','Один ролик: исходная плотная поверхность','neural-surface-20261024T085839Z-8750f0b3',
             'baseline','Базовый вариант до исправления границ. Не итоговая сцена.',
             ['Вытянутые треугольники на границах глубины.','Невидимые области не восстановлены.']),
            ('boundary','Очистка границ и сшивка трёх роликов','neural-surface-20261024T093039Z-508d0ee0',
             'partial','Длинные перемычки отсечены. Между областями разных ракурсов остаются стыки.',
             ['Не является бесшовной или замкнутой моделью.','Проверять геометрию при вращении, а не только исходный кадр.']),
            ('joint53','17 роликов: общий геометрический каркас','tsdf-20261024T102401Z-46c49f3d/candidate-1-voxel-0.092770',
             'needs_work','53 камеры согласованы по признакам, но поверхность при боковом взгляде неоднозначна.',
             ['Шляпка выглядит раздвоенной или разорванной при смене ракурса.','Почти полное покрытие кадра не доказывает правильную форму.','Фокус 200 px был предположением, не известной калибровкой.']),
            ('field53','Локальная коррекция глубины: 17 роликов','tsdf-20261024T113030Z-ab6e7a72/candidate-1-voxel-0.052897',
             'needs_work','Ошибка глубины уменьшилась, но связность поверхности шляпки пока не подтверждена.',
             ['В боковых видах остаются разделённые красные поверхности и слои.','Причина исследуется: калибровка, согласованность глубины и наблюдаемая форма.','Это экспериментальный кандидат, а не принятый игровой мир.']),
            ('grazing','Поддержка наклонных поверхностей','tsdf-20261024T120059Z-672331cb/candidate-1-voxel-0.052897',
             'needs_work','Исправлена ошибка интерполяции для наклонных плоскостей. Разделённые поверхности не устранены.',
             ['Билинейная обратная глубина не решает всю неоднозначность объекта.','Неизвестные области не закрывались заглушками.'])]
        cases=[]
        for ident,title,relative,status,assessment,issues in definitions:
            directory=self.world/relative
            report=read_json(directory/'report.json',{})
            if not report or not (directory/'viewer.html').exists():
                continue
            geometry=report.get('geometry',{})
            coverage=report.get('reference',{}).get('raster_coverage')
            if coverage is None:
                coverage=report.get('boundary_filter',{}).get('filtered_reference_raster_coverage')
            if coverage is None:
                coverage=report.get('reference_raster_coverage')
            metadata={}
            input_run=Path(report.get('input_run',str(self.world/'missing')))
            if input_run.resolve().is_relative_to(self.world.resolve()):
                metadata=read_json(input_run/'run.json',{})
            samples=metadata.get('samples',[])
            orbit=self.world/'quality/media'/f'{ident}-side.png'
            if not orbit.exists():
                orbit=directory/'virtual-orbit.png'
            cases.append(dict(id=ident,title=title,status=status,assessment=assessment,issues=issues,
                clips=len({s.get('sourceClipHash','020c1001') for s in samples}) or None,views=len(samples) or None,
                vertices=report.get('vertices',geometry.get('vertices')),
                triangles=report.get('triangles',geometry.get('triangles',geometry.get('faces'))),
                coverage_percent=float(coverage)*100 if coverage is not None else None,
                source_url='/quality/media/source-016.png',
                render_url=self.url(directory/'frame-016-render.png') if (directory/'frame-016-render.png').exists() else None,
                orbit_url=self.url(orbit) if orbit.exists() else None,viewer_url=self.url(directory/'viewer.html'),
                report_url=self.url(directory/'report.json'),metrics=[
                    dict(label='Ошибка глубины по отложенным ориентирам',value='медиана 1,21%; p90 13,69%'),
                    dict(label='Статус геометрии',value='не принята')
                ] if ident in ('field53','grazing') else []))
        return cases

    def snapshot(self,force=False):
        with self.lock:
            if not force and self.cached is not None and time.monotonic()-self.last<8:
                return self.cached
            core=read_json(self.batch/'status.json',{})
            coverage=defaultdict(set)
            failure_counts=defaultdict(int)
            groups={}
            timings=[]
            for path in (self.batch/'windows').glob('*.json'):
                try:
                    stamp=path.stat().st_mtime_ns
                except OSError:
                    continue
                previous=self.records.get(path)
                if previous is None or previous[0]!=stamp:
                    previous=(stamp,read_json(path,{}))
                    self.records[path]=previous
                row=previous[1]
                if row.get('signature')!=core.get('input_signature'):
                    continue
                window=row.get('window',{})
                if row.get('status')=='completed':
                    keys={s['content_key'] for s in window.get('samples',[])}
                    for source in window.get('clip_ids',[]):
                        coverage[source].update(keys & self.wanted.get(source,set()))
                    if row.get('elapsed_seconds',0)>.5:
                        timings.append((row.get('started',0),row['elapsed_seconds']))
                if row.get('status')=='failed':
                    message=row.get('error','Неизвестная ошибка')
                    kind='aspect' if 'aspect' in message.lower() else 'inference'
                    group=groups.setdefault(kind,dict(kind=kind,message=message,windows=0,sources=set()))
                    group['windows']+=1
                    group['sources'].update(window.get('clip_ids',[]))
                    for source in window.get('clip_ids',[]):
                        failure_counts[source]+=1
            videos=[]
            for job in self.jobs:
                source=job['source_id']
                wanted=len(self.wanted[source])
                done=len(coverage[source])
                failed=failure_counts[source]
                status='completed' if wanted and done==wanted else 'partial' if done else 'failed' if failed else 'pending'
                videos.append(dict(id=source,hashes=job['resourceHashes'],role=job['role'],status=status,
                    selected=wanted,processed=done,failed_windows=failed,
                    thumbnail_url=self.url(job['samples'][0]['path']) if job['samples'] else None,
                    state_note='Навигация: геометрия ещё не принята' if job['role'] in ('navigation_motion','navigation_hold')
                               else 'Отдельно от статической геометрии мира'))
            completed=sum(v['status']=='completed' for v in videos)
            success=core.get('completed_windows',0)
            failed=core.get('failed_windows',0)
            planned=core.get('planned_windows',0)
            recent=[duration for _,duration in sorted(timings)[-30:]]
            eta=max(0,planned-success-failed)*statistics.median(recent) if len(recent)>=3 else None
            try:
                age=max(0,time.time()-(self.batch/'status.json').stat().st_mtime)
            except OSError:
                age=None
            errors=[]
            for group in groups.values():
                errors.append(dict(kind=group['kind'],message=group['message'],windows=group['windows'],videos=len(group['sources']),
                    action='Подготовлен отдельный профиль 392×210 для 15 роликов 448×240. Запуск после основной очереди.'
                    if group['kind']=='aspect' else 'Требует разбора и отдельного повторного запуска.'))
            result=dict(updated_at=datetime.now(timezone.utc).isoformat(),
                progress=dict(status=core.get('status','unknown'),running=core.get('status')=='running',
                    completed_windows=success,failed_windows=failed,planned_windows=planned,
                    completed_videos=completed,total_videos=len(videos),incomplete_videos=len(videos)-completed,
                    progress_percent=100*success/planned if planned else 0,eta_seconds=eta,status_age_seconds=age,
                    source_hashes_unchanged=core.get('source_hashes_unchanged'),
                    coverage_scope='selected unique images in the frozen GPU plan, not all original frames or accepted geometry'),
                source=dict(videos=len(videos),decoded_frames=self.inputs.get('actual_decoded_frames'),
                    selected_frames=sum(len(j['samples']) for j in self.jobs),unique_images=self.cached_images,
                    initial_hashes_verified=self.inputs.get('source_hashes_unchanged')),
                gpu=dict(name='NVIDIA GTX 1650 · 4 ГБ',speedup=33.733/14.682,cpu_seconds=33.733,gpu_seconds=14.682,
                         depth_p95_relative_percent=.0561,peak_vram_mib=659),
                storage=dict(free_gib=shutil.disk_usage(self.world).free/1024**3),
                verdict=dict(status='needs_work',title='Общая 3D-сцена пока не принята',
                    message='Вычисления выполняются, но в расширенных сборках остаются разделённые поверхности шляпки и разрывы. Покрытие кадра и число треугольников не являются оценкой правильности формы.'),
                errors=errors,cases=self.cases,videos=videos,
                links=dict(status_url=self.url(self.batch/'status.json'),plan_url=self.url(self.batch/'plan.json')))
            self.cached,self.last=result,time.monotonic()
            return result


def prepare_assets(world):
    from PIL import Image
    quality=world/'quality'
    media=quality/'media'
    media.mkdir(parents=True,exist_ok=True)
    source=ROOT/'scripts/world_quality.html'
    if not source.exists():
        raise FileNotFoundError('Dashboard frontend is not ready: '+str(source))
    shutil.copy2(source,quality/'index.html')
    pilot=ROOT/'data/locations/mushroom-approach/020c1001'
    manifest=read_json(pilot/'manifest.json',{})
    sample=next(s for s in manifest['samples'] if s['sourceFrame']==16)
    reference=pilot/'images'/sample['file']
    if hashlib.sha256(reference.read_bytes()).hexdigest()!=sample['sha256']:
        raise ValueError('Reference image hash mismatch')
    shutil.copy2(reference,media/'source-016.png')
    initial=QualityState(world=world)
    for case in initial.cases:
        report_path=world/case['report_url'].lstrip('/')
        report=read_json(report_path,{})
        angles=report.get('synthetic_orbit',[])
        positions=[i for i,a in enumerate(angles) if a.get('yaw_degrees')==35]
        montage=report_path.parent/'virtual-orbit.png'
        if positions and montage.exists():
            with Image.open(montage) as image:
                width=image.width//len(angles)
                i=positions[0]
                image.crop((i*width,0,(i+1)*width,image.height)).save(media/f"{case['id']}-side.png")
    return quality


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--port',type=int,default=8767)
    parser.add_argument('--check',action='store_true',help='Print a read-only compact status check without starting a server')
    args=parser.parse_args()
    if args.check:
        data=QualityState().snapshot(force=True)
        print(json.dumps({key:data[key] for key in ('progress','source','errors','verdict')},ensure_ascii=False,indent=2))
        return
    prepare_assets(WORLD)
    state=QualityState()
    class Handler(SimpleHTTPRequestHandler):
        def __init__(self,*args,**kwargs):
            super().__init__(*args,directory=str(WORLD),**kwargs)

        def do_GET(self):
            if urlsplit(self.path).path=='/api/quality':
                try:
                    body=json.dumps(state.snapshot(),ensure_ascii=False,allow_nan=False).encode()
                    self.send_response(200)
                    self.send_header('Content-Type','application/json; charset=utf-8')
                    self.send_header('Cache-Control','no-store')
                    self.send_header('Content-Length',str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                except (OSError,ValueError,KeyError) as error:
                    self.send_error(503,str(error))
            else:
                super().do_GET()

        def log_message(self,*args):
            pass
    server=ThreadingHTTPServer(('127.0.0.1',args.port),Handler)
    print(f'Quality control: http://127.0.0.1:{args.port}/quality/',flush=True)
    server.serve_forever()


if __name__=='__main__':
    main()

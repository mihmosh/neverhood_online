#!/usr/bin/env python3
"""Local route/anchor editor. No reconstruction, inference, or arbitrary execution."""
import argparse
from collections import defaultdict
from datetime import datetime,timezone
from fractions import Fraction
import hashlib
from http.server import SimpleHTTPRequestHandler,ThreadingHTTPServer
import json
import math
import mimetypes
from pathlib import Path
import re
import threading
from urllib.parse import parse_qs,unquote,urlsplit

ROOT=Path(__file__).resolve().parents[1]
WORLD=ROOT/'data/world-reconstruction'
DEFAULT_GRAPH=WORLD/'opening-routes-20261025T011637Z-42d2ec0f/graph.json'
LISTS={'004b67b8','004b67e8','004b6878','004b68a8'}


class Problem(ValueError):
    def __init__(self,message,status=400):
        super().__init__(message);self.status=status


def digest(path):
    value=hashlib.sha256()
    with Path(path).open('rb') as stream:
        for block in iter(lambda:stream.read(4*1024*1024),b''):value.update(block)
    return value.hexdigest()


def write_json(path,data):
    temporary=path.with_suffix(path.suffix+'.tmp')
    temporary.write_text(json.dumps(data,ensure_ascii=False,indent=2,allow_nan=False)+'\n')
    temporary.replace(path)

def publish_ui(output):
    output=Path(output).resolve()
    if not output.is_relative_to(WORLD.resolve()):raise Problem('Страница вне каталога результатов')
    output.mkdir(parents=True,exist_ok=True)
    temporary=output/'index.html.tmp'
    temporary.write_bytes((ROOT/'scripts/world_zone_map.html').read_bytes())
    temporary.replace(output/'index.html')


def utc():return datetime.now(timezone.utc).isoformat()


def range_bounds(header,size):
    if not header:return 0,max(0,size-1),False
    match=re.fullmatch(r'bytes=(\d*)-(\d*)',header.strip())
    if not match or not size:raise Problem('Неподдерживаемый диапазон',416)
    first,last=match.groups()
    if not first:
        if not last or int(last)<=0:raise Problem('Неверный диапазон',416)
        start,end=max(0,size-int(last)),size-1
    else:
        start=int(first);end=min(size-1,int(last)) if last else size-1
    if start>=size or end<start:raise Problem('Диапазон вне файла',416)
    return start,end,True


def analysis():
    return dict(summary='Причина провала: объединялись приближённые поверхности отдельных кадров, а не восстанавливались одни и те же непрозрачные объекты с общими 3D-ограничениями.',
        findings=[
            dict(title='Список видео не равен обработанным наблюдениям',
                 evidence='В зоне 47 ресурсов. Нейросети передавались 24 изображения; в связанной выборке они имеют 14 основных ID роликов. Повтор одного кадра в другом ролике не заменяет обработку его ракурсов.',
                 impact='Часть направлений и четвёртая навигационная группа не вошли в общую систему координат.'),
            dict(title='Глубина корректировалась независимо по каждому кадру',
                 evidence='После SfM для каждого изображения отдельно подбирался масштаб либо преобразование обратной глубины. Равенство всех плотных 3D-наблюдений одной детали не обеспечивалось.',
                 impact='Одна стена могла попасть в разные мировые глубины и сохраниться несколькими слоями.'),
            dict(title='Совпадение рисунка не доказывает идентичность детали',
                 evidence='Повторяющиеся узоры пластилина могли давать неоднозначные соответствия. Обучающая ошибка SfM 0,48 px не является независимой проверкой правильности объекта или замыкания маршрута.',
                 impact='Нужны подтверждённые физические точки, проверка циклов, параллакса и отложенных ракурсов. Не все совпадения доказанно неверны.'),
            dict(title='TSDF не задавал одну глухую стену',
                 evidence='Фильтр сохранял вершину, если её поддерживал хотя бы один вид. Объектного ID стены, единой непрозрачной поверхности и ограничения толщины не было.',
                 impact='Разные слои поддерживались разными кадрами. Усиление плотности сетки не устраняло дубли и тонкие оболочки.'),
            dict(title='Больше закрашенных пикселей не означает лучшую геометрию',
                 evidence='Покрытие 77,84% → 91,92% выросло главным образом после смягчения фильтра поддержки. Итоговая сетка содержит 5095 раздельных компонентов, не 5095 объектов.',
                 impact='Нельзя принимать результат по красивому исходному ракурсу; нужны проверка формы, перекрытий и отсутствие копий одних деталей.')],
        nextPrinciples=[
            'Один ID физической точки, одна общая 3D-переменная и все её 2D-наблюдения во всех выбранных видео.',
            'Все выбранные видео входят в один совместный геометрический прогон и одну систему координат. Независимые масштабы роликов запрещены.',
            'Камеры, калибровка и якоря оптимизируются совместно. Указанные здесь соответствия ещё не являются проверенными 3D-точками.',
            'Одна стена или мост моделируется одним согласованным непрозрачным объектом. Неизвестная толщина помечается предположением, а не измерением.',
            'Тени, блики и перемещающийся силуэт не используются как неподвижные физические якоря.',
            'Новая реконструкция не запускается этой страницей. Экспорт только подготавливает общий набор с обязательными якорными кадрами.'])


class Workspace:
    def __init__(self,graph_path,world=WORLD,output=None):
        self.world=Path(world).resolve();self.graph_path=Path(graph_path).resolve()
        self.output=Path(output or self.world/'zone-map').resolve()
        if not self.output.is_relative_to(self.world):raise Problem('Рабочая область вне каталога результатов')
        self.output.mkdir(parents=True,exist_ok=True)
        self.graph=json.loads(self.graph_path.read_text())
        if set(self.graph['scope']['listIds'])!=LISTS:raise Problem('Разрешена только первая наружная зона')
        self.graph['scopeLabel']='первый наружный двор после второй комнаты, Module2300, исходное состояние стены'
        self.videos={v['id']:v for v in self.graph['videos']}
        for key,video in self.videos.items():
            if not re.fullmatch(r'[0-9a-f]{8}',key):raise Problem('Неверный ID видео')
            video['fpsRational']=video['fps'];video['fps']=float(Fraction(str(video['fps'])))
            for frame in video['frames']:frame['imageUrl']=frame['pngUrl']
        for node in self.graph['nodes']:
            if not node.get('boundary'):node['label']=f"Вид {node['scene']} / {node['index']}"
        nodes={node['id']:node for node in self.graph['nodes']}
        labels=dict(left='Налево',right='Направо',walk='Перемещение',instant='Выход без ролика')
        for edge in self.graph['edges']:
            edge['sourceLabel']=edge.get('label')
            edge['label']=('Условный возврат после внешнего маршрута' if nodes[edge['from']].get('boundary') else 'Граница зоны') if edge['kind']=='boundary' else labels.get(edge['kind'],edge.get('label','Переход'))
        media_path=self.output/'media-index.json'
        if not media_path.exists():media_path=self.world/'zone-map/media-index.json'
        media=json.loads(media_path.read_text()).get('videos',{}) if media_path.exists() else {}
        # Order follows actual game transitions, never arbitrary resource hashes.
        route=[];pending=[self.graph['initialNode']];visited=set()
        while pending:
            node_id=pending.pop(0)
            if node_id in visited:continue
            visited.add(node_id)
            held=nodes[node_id].get('heldVideoId')
            if held in self.videos and held not in route:route.append(held)
            outgoing=sorted((e for e in self.graph['edges'] if e['from']==node_id),key=lambda e:({'walk':0,'left':1,'right':2}.get(e['kind'],3),e['id']))
            for edge in outgoing:
                if edge.get('videoId') in self.videos and edge['videoId'] not in route:route.append(edge['videoId'])
                if not nodes[edge['to']].get('boundary'):pending.append(edge['to'])
        route.extend(v for v in self.videos if v not in route)
        for order,video_id in enumerate(route):
            video=self.videos[video_id]
            edges=[e for e in self.graph['edges'] if e.get('videoId')==video_id]
            held=[n for n in self.graph['nodes'] if n.get('heldVideoId')==video_id]
            video['kind']='motion' if video.get('mediaUrl') else 'still'
            sources=[]
            webm=media.get(video_id)
            if webm and webm.get('status')=='ready' and webm.get('nativeSourceSHA256')==video['sourceSHA256'] and isinstance(webm.get('url'),str) and self.local_url(webm['url']).is_file():sources.append(dict(url=webm['url'],type='video/webm'))
            if video.get('mediaUrl') and self.local_url(video['mediaUrl']).is_file():sources.append(dict(url=video['mediaUrl'],type='video/mp4'))
            video['mediaSources']=sources;video['playable']=bool(sources);video['routeOrder']=order
            video['fromNodeIds']=list(dict.fromkeys(e['from'] for e in edges)) or [n['id'] for n in held]
            video['toNodeIds']=list(dict.fromkeys(e['to'] for e in edges)) or [n['id'] for n in held]
            video['startViews']=[dict(id=n,label=nodes[n]['label'],thumbnailUrl=nodes[n].get('thumbnailUrl')) for n in video['fromNodeIds']]
            video['endViews']=[dict(id=n,label=nodes[n]['label'],thumbnailUrl=nodes[n].get('thumbnailUrl')) for n in video['toNodeIds']]
            video['label']=('Статичный вид' if video['kind']=='still' else edges[0]['label'])+' · '+video_id
            video['startFrame']=video['frames'][0]
            video['endFrame']=video['frames'][-1]
            video['middleFrame']=min(video['frames'],key=lambda f:abs(f['frame']-(video['frameCount']-1)/2))
        self.graph['coordinateContract']['anchorPixels']='Zero-based native pixel centres; x right, y down. PNG/RGB/source hashes required.'
        self.scope_fingerprint=hashlib.sha256(json.dumps(dict(scope=self.graph['scope'],videos={k:v['sourceSHA256'] for k,v in self.videos.items()}),sort_keys=True).encode()).hexdigest()
        self.project_path=self.output/'project.json'
        self.project_lock=threading.RLock();self.frame_lock=threading.RLock();self.candidate_lock=threading.Lock()
        self.frame_cache={};self.candidate_cache=None
        self.project=json.loads(self.project_path.read_text()) if self.project_path.exists() else dict(
            schemaVersion=1,revision=0,scopeFingerprint=self.scope_fingerprint,selectedVideos=[],anchors=[],notes='')
        if self.project.get('scopeFingerprint')!=self.scope_fingerprint:raise Problem('Состав исходников изменился; прежний проект сохранён, автоматическое переназначение якорей запрещено',409)

    def url(self,path):return '/'+Path(path).resolve().relative_to(self.world).as_posix()

    def local_url(self,url):
        parsed=urlsplit(url)
        if parsed.scheme or parsed.netloc or not parsed.path.startswith('/'):raise Problem('Только локальные исходники')
        result=(self.world/unquote(parsed.path).lstrip('/')).resolve()
        if not result.is_relative_to(self.world):raise Problem('Путь вне каталога результатов')
        return result

    def get_project(self):
        with self.project_lock:return json.loads(json.dumps(self.project))

    def video(self,video_id):
        if not isinstance(video_id,str):raise Problem('Неверный ID видео')
        if video_id not in self.videos:raise Problem('Видео не относится к выбранной зоне')
        return self.videos[video_id]

    def verify_source(self,video):
        source=Path(video['sourcePath']).resolve()
        roots=(ROOT.parents[2] / 'private-assets',ROOT/'data/locations',self.world)
        if source.suffix.lower()!='.smk' or not any(source.is_relative_to(r.resolve()) for r in roots):raise Problem('Недопустимый путь исходного видео')
        if digest(source)!=video['sourceSHA256']:raise Problem('Исходное видео изменено',409)
        return source

    def frame(self,video_id,frame):
        import cv2
        import numpy as np
        video=self.video(video_id)
        if type(frame) is not int or not 0<=frame<video['frameCount']:raise Problem('Номер кадра вне диапазона')
        with self.frame_lock:
            expected=next((f for f in video['fullFrameIndex'] if f['frame']==frame),None)
            if expected is None:raise Problem('Нет проверенной записи исходного кадра')
            packaged=next((f for f in video['frames'] if f['frame']==frame),None)
            cached=packaged or self.frame_cache.get((video_id,frame))
            folder=self.output/'native-frames'
            path=self.local_url(cached.get('imageUrl',cached.get('pngUrl'))) if cached else folder/f"{video['sourceSHA256']}-{frame:05d}.png"
            sidecar=path.with_suffix('.json')
            if cached is None and path.exists() and sidecar.exists():cached=json.loads(sidecar.read_text())
            if cached:
                if digest(path)!=cached['pngSHA256']:raise Problem('PNG кадра изменён. Якорь не сохранён.',409)
                bgr=cv2.imread(str(path),cv2.IMREAD_COLOR)
            else:
                source=self.verify_source(video)
                cap=cv2.VideoCapture(str(source));bgr=None
                try:
                    for _ in range(frame+1):
                        ok,bgr=cap.read()
                        if not ok:raise Problem('Не удалось декодировать точный кадр',503)
                finally:cap.release()
                if digest(source)!=video['sourceSHA256']:raise Problem('Исходник изменился при декодировании',409)
            if bgr is None:raise Problem('PNG недоступен',503)
            rgb=np.ascontiguousarray(bgr[...,::-1]);height,width=rgb.shape[:2]
            rgb_sha=hashlib.sha256(rgb.tobytes()).hexdigest()
            if (width,height)!=(video['nativeWidth'],video['nativeHeight']) or rgb_sha!=expected['rgbSHA256']:
                raise Problem('Декодированные пиксели не совпадают с проверенным оригиналом',409)
            if cached is None:
                folder.mkdir(exist_ok=True)
                ok,encoded=cv2.imencode('.png',bgr,[cv2.IMWRITE_PNG_COMPRESSION,3])
                if not ok:raise Problem('Не удалось сохранить native PNG',503)
                temporary=path.with_suffix('.png.tmp');temporary.write_bytes(encoded.tobytes());temporary.replace(path)
            result=dict(videoId=video_id,frame=frame,width=width,height=height,imageUrl=self.url(path),
                        pngSHA256=digest(path),rgbSHA256=rgb_sha,sourceSHA256=video['sourceSHA256'],
                        sourceClipTime=expected['sourceClipTime'])
            self.frame_cache[(video_id,frame)]=result
            if packaged is None:write_json(sidecar,result)
            return dict(result)

    def normalize(self,body):
        if not isinstance(body,dict) or type(body.get('revision')) is not int:raise Problem('Нужна ревизия проекта')
        selected=body.get('selectedVideos',[])
        if not isinstance(selected,list) or len(selected)>len(self.videos) or any(not isinstance(v,str) for v in selected):raise Problem('Неверная выборка видео')
        selected=list(dict.fromkeys(selected))
        for video in selected:self.video(video)
        anchors=body.get('anchors',[])
        if not isinstance(anchors,list) or len(anchors)>500:raise Problem('Слишком много якорей')
        cleaned=[];identities=set();total=0
        for anchor in anchors:
            if not isinstance(anchor,dict):raise Problem('Неверный якорь')
            ident=anchor.get('id');label=anchor.get('label')
            if not isinstance(ident,str) or not re.fullmatch(r'[A-Za-z0-9_-]{1,80}',ident) or ident in identities:raise Problem('ID якоря должен быть уникальным')
            if not isinstance(label,str) or not 1<=len(label.strip())<=200:raise Problem('Нужно название физической точки')
            identities.add(ident);observations=[];seen=set()
            raw=anchor.get('observations',[])
            if not isinstance(raw,list) or not 1<=len(raw)<=128:raise Problem('Неверный список наблюдений')
            for observation in raw:
                if not isinstance(observation,dict):raise Problem('Неверное наблюдение')
                video_id=observation.get('videoId');frame=observation.get('frame')
                self.video(video_id)
                if type(frame) is not int:raise Problem('Нужен целый номер кадра')
                if (video_id,frame) in seen:raise Problem('Один якорь нельзя дважды указать в одном кадре')
                exact=self.frame(video_id,frame)
                for key in ('width','height','pngSHA256','rgbSHA256'):
                    if observation.get(key)!=exact[key]:raise Problem('Размеры или хеши кадра якоря изменились',409)
                x,y=observation.get('x'),observation.get('y')
                if any(type(v) not in (int,float) or not math.isfinite(v) for v in (x,y)):raise Problem('Координаты должны быть конечными числами')
                if not 0<=x<=exact['width']-1 or not 0<=y<=exact['height']-1:raise Problem('Якорь вне исходного изображения')
                seen.add((video_id,frame));total+=1
                observations.append(dict(exact,x=x,y=y))
            if total>5000:raise Problem('Слишком много наблюдений')
            confirmed=anchor.get('confirmed') is True
            if confirmed and len(seen)<2:raise Problem('Подтверждённому якорю нужны два разных наблюдения')
            cleaned.append(dict(id=ident,label=label.strip(),confirmed=confirmed,geometryStatus='pending',observations=observations))
        notes=body.get('notes','')
        if not isinstance(notes,str) or len(notes)>10000:raise Problem('Слишком длинное примечание')
        return dict(schemaVersion=1,revision=body['revision'],scopeFingerprint=self.scope_fingerprint,
                    selectedVideos=selected,anchors=cleaned,notes=notes)

    def save_project(self,body):
        cleaned=self.normalize(body)
        with self.project_lock:
            if cleaned['revision']!=self.project['revision']:raise Problem('Конфликт ревизий; другая вкладка уже сохранила проект',409)
            history=self.output/'history';history.mkdir(exist_ok=True)
            previous=history/f"project-{self.project['revision']:05d}.json"
            if not previous.exists():write_json(previous,self.project)
            cleaned['revision']+=1;cleaned['savedAt']=utc()
            write_json(self.project_path,cleaned);self.project=cleaned
            return self.get_project()

    def export(self,revision):
        with self.project_lock:
            project=self.get_project()
            if type(revision) is not int or revision!=project['revision']:raise Problem('Проект изменился; сохраните текущую ревизию',409)
            if not project['selectedVideos']:raise Problem('Сначала выберите видео')
            # Recheck exact frame identity before producing constraints for reconstruction.
            project=self.normalize(project)
            chosen=set(project['selectedVideos']);adjacency={v:set() for v in chosen};anchors=[];required={}
            for v in chosen:self.verify_source(self.videos[v])
            for anchor in project['anchors']:
                observations=[o for o in anchor['observations'] if o['videoId'] in chosen]
                if not anchor['confirmed'] or len(observations)<2:continue
                ids={o['videoId'] for o in observations}
                for v in ids:adjacency[v].update(ids-{v})
                anchors.append(dict(id=anchor['id'],label=anchor['label'],worldVariable='landmark:'+anchor['id'],
                    worldPosition=None,geometryStatus='pending',samePhysicalPoint=True,observations=observations))
                for o in observations:required[(o['videoId'],o['frame'])]=o
            remaining=set(chosen);components=[]
            while remaining:
                pending=[min(remaining)];component=[]
                while pending:
                    v=pending.pop()
                    if v not in remaining:continue
                    remaining.remove(v);component.append(v);pending.extend(adjacency[v])
                components.append(sorted(component))
            warnings=[]
            if not anchors:warnings.append('Нет подтверждённых общих якорей; это только черновик набора.')
            if len(components)>1:warnings.append('Якоря пока не связывают все выбранные видео.')
            repeated=[a['id'] for a in anchors if len({o['rgbSHA256'] for o in a['observations']})<2]
            if repeated:warnings.append('Одинаковые пиксели не являются новым ракурсом: '+', '.join(repeated))
            warnings.append('2D-подтверждение пользователя не является проверкой 3D. Нужны совместная оценка камер, параллакс, циклы и отложенные ракурсы.')
            validation=dict(selectedVideos=len(chosen),sharedAnchorCount=len(anchors),anchorComponents=components,
                geometryStatus='pending',readyForGeometryValidation=bool(anchors and len(components)==1),warnings=warnings)
            videos=[{key:self.videos[v][key] for key in ('id','sourceSHA256','sourcePath','nativeWidth','nativeHeight','frameCount','fps','fpsRational','fullFrameIndex')} for v in sorted(chosen)]
            job=dict(schemaVersion=1,createdAt=utc(),scope=self.graph['scope'],scopeFingerprint=self.scope_fingerprint,
                projectRevision=revision,sourceGraphSHA256=digest(self.graph_path),videos=videos,anchors=anchors,
                requiredFrames=list(required.values()),pixelConvention='zero-based native pixel centres',
                globalFrame=dict(id='opening-zone:'+self.scope_fingerprint,initialized=False,
                    validatedAnchorRegistryRequiredBeforeResultAcceptance=True,
                    reuseAnchorCoordinatesAcrossResults=True,reestimateAnchorCoordinatesIndependentlyPerVideo=False,
                    registryChangesInvalidatePriorResults=True,
                    initialization='One accepted joint calibration must define and persist the gauge and validated 3D anchor coordinates. Current anchors have 2D observations only.'),
                jointOptimization=dict(coordinateSystems=1,allSelectedVideosIncluded=True,shared3DLandmarkVariables=True,
                    allowIndependentVideoScale=False,allowIndependentPerViewDepthWarp=False,
                    forceIncludeAnchorFrames=True,opaqueSolidObjectPriorRequired=True,
                    cameraCalibration='joint estimation; inferred intrinsics are uncertain priors, not known FOV',
                    anchorContradictions='stop and report; never silently discard or duplicate a confirmed anchor',
                    objectRepresentation='one shared opaque solid per physical wall or bridge, not per-view depth sheets',
                    unknownThickness='inferred prior only, not measured',unobservedBackground='unknown, no fabricated surface'),
                validation=validation,reconstructionStarted=False)
            directory=self.output/'exports';directory.mkdir(exist_ok=True)
            path=directory/f'joint-job-r{revision:05d}.json'
            if path.exists():
                existing=json.loads(path.read_text())
                if existing['projectRevision']==revision:return dict(url=self.url(path),validation=existing['validation'])
            write_json(path,job)
            return dict(url=self.url(path),validation=validation)

    def candidates(self,video_a,video_b):
        self.video(video_a);self.video(video_b)
        self.ensure_candidates()
        return dict(candidates=self.candidate_cache.get((video_a,video_b),[]))

    def ensure_candidates(self):
        with self.candidate_lock:
            if self.candidate_cache is None:self.candidate_cache=self.build_candidates()

    def overlaps(self,video_id=None):
        if video_id:self.video(video_id)
        self.ensure_candidates()
        pairs=[]
        for (a,b),candidates in self.candidate_cache.items():
            if not candidates or (video_id and a!=video_id) or (not video_id and a>b):continue
            best=candidates[0]
            pairs.append(dict(videoA=a,videoB=b,frameA=best['frameA'],frameB=best['frameB'],
                score=best.get('verified2DMatches',0),candidateCount=len(candidates),label=best['label'],status='suggested',
                thumbnailA=f"/api/frame-image?video={a}&frame={best['frameA']}",
                thumbnailB=f"/api/frame-image?video={b}&frame={best['frameB']}",
                candidateId=best['id']))
        return dict(pairs=sorted(pairs,key=lambda p:(-p['score'],p['videoA'],p['videoB'])),
                    geometryStatus='pending',note='Предложения 2D, не проверенные физические якоря')

    def build_candidates(self):
        filename=self.world/'game-overlap-20261024T113000Z-a81d4e62/pair-results.jsonl'
        if not filename.exists():return {}
        content=defaultdict(list)
        for video in self.videos.values():
            for frame in video['fullFrameIndex']:
                content[frame['contentKey']].append((video['id'],frame['frame']))
        best={}
        with filename.open() as stream:
            for line in stream:
                row=json.loads(line)
                if row.get('status')!='accepted_geometric_2d' or row['a'] not in content or row['b'] not in content:continue
                model=max((m for m in row['models'].values() if m.get('fit_status')=='accepted_2d'),key=lambda m:m['inliers'],default=None)
                if not model:continue
                ids=model['inlier_indices'];score=len(ids)
                sampled=ids[::max(1,len(ids)//24)][:24]
                matches=[dict(a=row['xy_a'][i],b=row['xy_b'][i]) for i in sampled]
                for va,fa in content[row['a']]:
                    for vb,fb in content[row['b']]:
                        if va==vb:continue
                        for a,b,frame_a,frame_b,points in ((va,vb,fa,fb,matches),(vb,va,fb,fa,[dict(a=m['b'],b=m['a']) for m in matches])):
                            key=(a,b,frame_a,frame_b)
                            if key in best and best[key][0]>=score:continue
                            ident=hashlib.sha256(':'.join(map(str,key)).encode()).hexdigest()[:16]
                            best[key]=(score,dict(id='candidate-'+ident,videoA=a,videoB=b,frameA=frame_a,frameB=frame_b,
                                xyA=points[0]['a'],xyB=points[0]['b'],matches=points,label=f'SIFT: {score} совпадений 2D',
                                verified2DMatches=score,status='suggested',geometryStatus='pending'))
        grouped=defaultdict(list)
        for (a,b,_,_),value in best.items():grouped[(a,b)].append(value)
        return {key:[c for _,c in sorted(values,key=lambda v:-v[0])[:4]] for key,values in grouped.items()}


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--graph',type=Path,default=DEFAULT_GRAPH)
    parser.add_argument('--output',type=Path,default=WORLD/'zone-map')
    parser.add_argument('--port',type=int,default=8768)
    parser.add_argument('--publish-ui-only',action='store_true')
    args=parser.parse_args()
    if args.publish_ui_only:
        publish_ui(args.output);print('UI updated without restarting or modifying the project');return
    workspace=Workspace(args.graph,output=args.output)
    import fcntl
    project_lock=(workspace.output/'editor.lock').open('a')
    try:fcntl.flock(project_lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
    except BlockingIOError:raise SystemExit('Эта рабочая область уже открыта другим сервером')
    publish_ui(workspace.output)
    write_json(workspace.output/'analysis.json',analysis())
    class Handler(SimpleHTTPRequestHandler):
        def __init__(self,*a,**kw):super().__init__(*a,directory=str(WORLD),**kw)
        def end_headers(self):
            path=urlsplit(self.path).path
            if path.endswith('/') or path.endswith('.html'):self.send_header('Cache-Control','no-store')
            super().end_headers()
        def respond(self,data,status=200):
            body=json.dumps(data,ensure_ascii=False,allow_nan=False).encode()
            self.send_response(status);self.send_header('Content-Type','application/json; charset=utf-8')
            self.send_header('Cache-Control','no-store');self.send_header('Content-Length',str(len(body)));self.end_headers();self.wfile.write(body)
        def media(self,head=False):
            path=workspace.local_url(urlsplit(self.path).path)
            if not path.is_file():raise Problem('Видеофайл отсутствует',404)
            size=path.stat().st_size
            try:start,end,partial=range_bounds(self.headers.get('Range'),size)
            except Problem:
                self.send_response(416);self.send_header('Content-Range',f'bytes */{size}');self.send_header('Content-Length','0');self.end_headers();return
            self.send_response(206 if partial else 200)
            self.send_header('Content-Type',mimetypes.guess_type(str(path))[0] or 'application/octet-stream')
            self.send_header('Accept-Ranges','bytes');self.send_header('Content-Length',str(end-start+1 if size else 0))
            if partial:self.send_header('Content-Range',f'bytes {start}-{end}/{size}')
            self.end_headers()
            if not head:
                try:
                    with path.open('rb') as stream:
                        stream.seek(start);remaining=end-start+1
                        while remaining>0:
                            data=stream.read(min(65536,remaining))
                            if not data:break
                            self.wfile.write(data);remaining-=len(data)
                except (BrokenPipeError,ConnectionResetError):pass
        def do_HEAD(self):
            if Path(urlsplit(self.path).path).suffix.lower() in ('.mp4','.webm'):
                try:self.media(head=True)
                except Problem as error:self.send_error(error.status,str(error))
            else:super().do_HEAD()
        def do_GET(self):
            parsed=urlsplit(self.path);query=parse_qs(parsed.query)
            try:
                if parsed.path=='/api/graph':return self.respond(workspace.graph)
                if parsed.path=='/api/project':return self.respond(workspace.get_project())
                if parsed.path=='/api/analysis':return self.respond(analysis())
                if parsed.path=='/api/frame':return self.respond(workspace.frame(query.get('video',[''])[0],int(query.get('frame',['-1'])[0])))
                if parsed.path=='/api/frame-image':
                    frame=workspace.frame(query.get('video',[''])[0],int(query.get('frame',['-1'])[0]))
                    data=workspace.local_url(frame['imageUrl']).read_bytes()
                    self.send_response(200);self.send_header('Content-Type','image/png');self.send_header('Cache-Control','no-store');self.send_header('Content-Length',str(len(data)));self.end_headers();self.wfile.write(data);return
                if parsed.path=='/api/candidates':return self.respond(workspace.candidates(query.get('videoA',[''])[0],query.get('videoB',[''])[0]))
                if parsed.path=='/api/overlaps':return self.respond(workspace.overlaps(query.get('video',[None])[0]))
                if Path(parsed.path).suffix.lower() in ('.mp4','.webm'):return self.media()
                super().do_GET()
            except Problem as error:self.respond(dict(error=str(error)),error.status)
            except (ValueError,KeyError):self.respond(dict(error='Неверный запрос'),400)
            except OSError:self.respond(dict(error='Файл недоступен'),503)
        def do_POST(self):
            try:
                if self.headers.get_content_type()!='application/json':raise Problem('Только JSON',415)
                origin=self.headers.get('Origin')
                if origin and origin not in (f'http://127.0.0.1:{args.port}',f'http://localhost:{args.port}'):raise Problem('Запись только с локальной страницы',403)
                size=int(self.headers.get('Content-Length','0'))
                if not 0<size<=2*1024*1024:raise Problem('Недопустимый размер проекта',413)
                body=json.loads(self.rfile.read(size))
                if self.path=='/api/project':return self.respond(workspace.save_project(body))
                if self.path=='/api/export':return self.respond(workspace.export(body.get('revision')))
                raise Problem('Неизвестный маршрут',404)
            except Problem as error:self.respond(dict(error=str(error)),error.status)
            except (ValueError,KeyError,TypeError):self.respond(dict(error='Неверный JSON или поля запроса'),400)
            except OSError:self.respond(dict(error='Не удалось сохранить файл'),503)
        def log_message(self,*a):pass
    server=ThreadingHTTPServer(('127.0.0.1',args.port),Handler)
    print(f'Zone routes and shared anchors: http://127.0.0.1:{args.port}/'+workspace.output.relative_to(WORLD).as_posix()+'/',flush=True)
    server.serve_forever()


if __name__=='__main__':main()

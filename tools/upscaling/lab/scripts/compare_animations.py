#!/usr/bin/env python3
"""Private synchronized source / RealESRNet / RealESRGAN sequence viewer."""
import argparse
import html
import json
from pathlib import Path

from PIL import Image, ImageDraw

ROOT = Path(__file__).resolve().parents[1]
BASE = ROOT / 'data/animation-tests'


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--name', default='comparison-v1')
    args = parser.parse_args()
    if not args.name or any(c not in 'abcdefghijklmnopqrstuvwxyz0123456789-_' for c in args.name):
        parser.error('Invalid private comparison name')
    source = json.loads((BASE / 'inputs-v1/manifest.json').read_text())
    output = BASE / args.name
    output.mkdir(exist_ok=True, mode=0o700)
    runs = ['realesrnet-20-v1', 'realesrgan-20-v1']
    data = []
    cards = []
    complete_frames = 0
    completed = 0
    for case in source['cases']:
        resource = case['resource']
        if not all((BASE / run / resource / 'sequence.json').exists() for run in runs):
            cards.append(f'<article class="pending"><h2>{html.escape(case["label"])}</h2><p>Waiting for both neural runs.</p></article>')
            continue
        results = [json.loads((BASE / run / resource / 'sequence.json').read_text()) for run in runs]
        for result in results:
            if len(result['frames']) != len(case['frames']):
                raise ValueError('Partial sequence cannot enter the comparison')
            for original, restored in zip(case['frames'], result['frames']):
                if original['frameId'] != restored['frameId'] or original['metadata'] != restored['metadata']:
                    raise ValueError('Source frame/metadata disagreement between models')
        completed += 1
        complete_frames += len(case['frames'])
        width, height = case['canvas']['size']
        title = html.escape(case['label'])
        cards.append(f'''<article id="card-{resource}"><h2>{completed:02d}. {title}</h2>
<p>{resource} · {len(case['frames'])} source frames · nominal {sum(max(1,f['metadata']['durationTicks']) * 41 for f in case['frames'])} ms</p>
<div class="labels"><span>Original ×4</span><span>RealESRNet ×4</span><span>RealESRGAN ×4</span></div>
<canvas id="c-{resource}" width="{width*12+48}" height="{height*4}" aria-label="Synchronized three-way animation: {title}"></canvas>
<div class="controls"><button data-pause="{resource}">Pause / play</button><button data-step="{resource}">Next frame</button><input data-seek="{resource}" type="range" min="0" max="{len(case['frames'])-1}" value="0" aria-label="Frame"><output id="f-{resource}">Loading frames</output></div>
<p><a href="{resource}-first.png">Full-size first frame</a> · <a href="../{runs[0]}/{resource}/comparison.webp">RealESRNet animation</a> · <a href="../{runs[1]}/{resource}/comparison.webp">RealESRGAN animation</a></p></article>''')
        data.append({'resource': resource, 'width': width, 'height': height, 'origin': case['canvas']['origin'],
                     'frames': [{'index': f['index'], 'x': f['metadata']['x'], 'y': f['metadata']['y'],
                                 'durationTicks': f['metadata']['durationTicks'],
                                 'ms': max(1, f['metadata']['durationTicks']) * 41} for f in case['frames']]})
        first = case['frames'][0]
        image = Image.open(BASE / 'inputs-v1' / first['file']).convert('RGBA')
        board = Image.new('RGBA', (width * 12 + 48, height * 4 + 26), '#454950')
        x = (first['metadata']['x'] - case['canvas']['origin'][0]) * 4
        y = (first['metadata']['y'] - case['canvas']['origin'][1]) * 4 + 26
        images = [image.resize((image.width * 4, image.height * 4), Image.Resampling.NEAREST)]
        images += [Image.open(BASE / run / resource / 'neural/0000.png').convert('RGBA') for run in runs]
        draw = ImageDraw.Draw(board)
        for i, (label, image) in enumerate(zip(['Original x4', 'RealESRNet x4', 'RealESRGAN x4'], images)):
            dx = i * (width * 4 + 24)
            draw.text((dx + 4, 4), label, fill='white')
            board.alpha_composite(image, (dx + x, y))
        board.convert('RGB').save(output / f'{resource}-first.png')
    page = f'''<!doctype html><html lang="en"><meta charset="utf-8"><meta name="viewport" content="width=device-width">
<title>Neverhood: 20 neural animation comparisons</title><style>
body{{background:#20242a;color:#edf0f3;font:16px/1.5 sans-serif;margin:24px auto;max-width:1440px;padding:0 16px}}a{{color:#a5d7ff}}article{{background:#2c333c;border:1px solid #4c5764;padding:18px;margin:24px 0;border-radius:10px}}canvas{{display:block;width:100%;max-height:700px;object-fit:contain;background:repeating-conic-gradient(#50565f 0 25%,#626a75 0 50%) 0/24px 24px}}.labels{{display:grid;grid-template-columns:repeat(3,1fr);text-align:center;font-weight:bold;margin:12px 0}}button{{min-height:44px;padding:8px 16px;cursor:pointer}}.controls{{display:flex;gap:12px;flex-wrap:wrap;align-items:center;margin-top:12px}}input{{min-width:140px;flex:1}}output{{min-width:190px}}.pending{{opacity:.6}}@media(max-width:600px){{body{{padding:0 8px}}article{{padding:10px}}.labels{{font-size:12px}}}}
</style><h1>20 complete animations: two neural models</h1><p><strong>{completed}/20 complete comparisons, {complete_frames} source frames.</strong> All three columns share exactly the same frame and timing. No frame interpolation.</p>
<p>Nominal 41 ms per source tick, not a recorded gameplay schedule. Source offsets are retained around a fixed anchor; entity movement and event pauses are not simulated. Embedded palettes are not scene-runtime-validated. Index 64 removal is test-only for four selected cases. These independent-frame models have not passed temporal quality review.</p>
<div class="controls"><button id="pause-all">Pause all</button><button id="play-all">Play all</button><label>Background <select id="background"><option value="checker">Checker</option><option value="light">Light</option><option value="dark">Dark</option></select></label></div>
<p><a href="manifest.json">Comparison manifest</a></p>''' + ''.join(cards)
    page += '<script>const sequences=' + json.dumps(data) + ''';
window.animationPlayers={};window.loadingErrors=[];
function loadImage(url){return new Promise((resolve,reject)=>{const im=new Image();im.onload=()=>resolve(im);im.onerror=()=>reject(new Error('Image failed: '+url));im.src=url})}
for(const s of sequences){const canvas=document.getElementById('c-'+s.resource),ctx=canvas.getContext('2d'),seek=document.querySelector('[data-seek="'+s.resource+'"]'),out=document.getElementById('f-'+s.resource);
const p={index:0,paused:false,ready:false,last:0,images:[]};window.animationPlayers[s.resource]=p;
p.draw=()=>{if(!p.ready)return;const f=s.frames[p.index];ctx.clearRect(0,0,canvas.width,canvas.height);ctx.imageSmoothingEnabled=false;for(let k=0;k<3;k++){const im=p.images[p.index][k],x=k*(s.width*4+24)+(f.x-s.origin[0])*4,y=(f.y-s.origin[1])*4;if(k===0)ctx.drawImage(im,x,y,im.width*4,im.height*4);else ctx.drawImage(im,x,y)}seek.value=p.index;out.textContent='Frame '+p.index+'/'+(s.frames.length-1)+' · '+f.ms+' ms'};
p.step=()=>{p.paused=true;p.index=(p.index+1)%s.frames.length;p.draw()};document.querySelector('[data-step="'+s.resource+'"]').onclick=p.step;document.querySelector('[data-pause="'+s.resource+'"]').onclick=()=>{p.paused=!p.paused;p.last=performance.now()};seek.oninput=()=>{p.paused=true;p.index=Number(seek.value);p.draw()};
Promise.all(s.frames.map(f=>{const name=String(f.index).padStart(4,'0')+'.png';return Promise.all([loadImage('../inputs-v1/'+s.resource+'/'+name),loadImage('../realesrnet-20-v1/'+s.resource+'/neural/'+name),loadImage('../realesrgan-20-v1/'+s.resource+'/neural/'+name)])})).then(images=>{p.images=images;p.ready=true;p.last=performance.now();p.draw()}).catch(e=>{window.loadingErrors.push(e.message);out.textContent=e.message});
function tick(t){if(p.ready&&!p.paused){if(t-p.last>=s.frames[p.index].ms){p.index=(p.index+1)%s.frames.length;p.last=t;p.draw()}}requestAnimationFrame(tick)}requestAnimationFrame(tick)}
document.getElementById('pause-all').onclick=()=>Object.values(window.animationPlayers).forEach(p=>p.paused=true);document.getElementById('play-all').onclick=()=>Object.values(window.animationPlayers).forEach(p=>{p.paused=false;p.last=performance.now()});
document.getElementById('background').onchange=e=>{for(const c of document.querySelectorAll('canvas')){c.style.background=e.target.value==='light'?'#eee':e.target.value==='dark'?'#111':null}};
</script></html>'''
    (output / 'index.html').write_text(page)
    (output / 'manifest.json').write_text(json.dumps({'private': True, 'completedSequences': completed,
        'comparedSourceFrames': complete_frames, 'models': ['RealESRNet_x4plus', 'RealESRGAN_x4plus'],
        'sequences': data}, indent=2) + '\n')
    print(json.dumps({'directory': str(output), 'completedSequences': completed, 'sourceFrames': complete_frames}, indent=2))


if __name__ == '__main__':
    main()

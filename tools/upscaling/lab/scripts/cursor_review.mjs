import assert from 'node:assert/strict';
import { readFile, writeFile } from 'node:fs/promises';
import { createRequire } from 'node:module';
import { fileURLToPath } from 'node:url';

const require = createRequire(import.meta.url);
const { chromium } = require('/tmp/kilo/node_modules/playwright');
const base = fileURLToPath(new URL('../data/cursor-study/', import.meta.url));
const manifest = JSON.parse(await readFile(base + 'manifest.json', 'utf8'));
const candidates = JSON.parse(await readFile(base + 'candidates.json', 'utf8'));
const contract = JSON.parse(await readFile(base + 'contract.json', 'utf8'));
const blenderValidation = JSON.parse(await readFile(base + 'blender-sculpt/fitted-v2/validation.json', 'utf8'));
const blenderData = JSON.stringify({ modelRevision: blenderValidation.modelRevision, frames: blenderValidation.frames.map(({ ordinal, mask }) => ({ ordinal, mask: { iou_vs_nearest: mask.iou_vs_nearest } })) }).replaceAll('<', '\\u003c');
const browser = await chromium.launch({ executablePath: '/usr/bin/google-chrome', headless: true });
const page = await browser.newPage();
const errors = [];
page.on('pageerror', error => errors.push(error.message));
await page.setContent('<canvas width="128" height="128"></canvas>');
for (const record of candidates.frames) {
  const svg = await readFile(base + record.authoredSVG, 'utf8');
  const data = await page.evaluate(async svg => {
    const image = new Image();
    image.src = 'data:image/svg+xml;base64,' + btoa(svg);
    await image.decode();
    const canvas = document.querySelector('canvas'), context = canvas.getContext('2d');
    context.clearRect(0, 0, 128, 128); context.drawImage(image, 0, 0);
    return canvas.toDataURL('image/png').split(',')[1];
  }, svg);
  await writeFile(base + record.authoredSVG.replace('.svg', '.png'), Buffer.from(data, 'base64'));
}
const data = JSON.stringify({ frames: manifest.frames, candidates, contract }).replaceAll('<', '\\u003c');
const html = `<!doctype html><html lang="en"><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Private Cursor Atelier</title><style>
:root{color-scheme:light;--paper:#eee6d4;--ink:#302c25;--muted:#736859;--line:#c6bba4;--accent:#94432c}*{box-sizing:border-box}body{margin:0;background:var(--paper);color:var(--ink);font:16px/1.5 Georgia,serif}header,main,footer{max-width:1440px;margin:auto;padding:24px 32px}header{border-bottom:1px solid var(--line);display:flex;align-items:end;justify-content:space-between;gap:32px}h1{font-size:clamp(36px,5vw,70px);font-weight:400;line-height:1;margin:10px 0}small,.meta,label,button,select,output{font:12px/1.5 ui-monospace,monospace}.eyebrow{letter-spacing:.14em;color:var(--accent);text-transform:uppercase}header p{max-width:460px;color:var(--muted);margin-bottom:0}.toolbar{display:flex;gap:16px;flex-wrap:wrap;align-items:end;padding:0 0 20px;border-bottom:1px solid var(--line)}label{display:grid;gap:5px}select,button{padding:9px 12px;min-height:42px;background:transparent;border:1px solid var(--line);color:inherit}button{cursor:pointer}button:hover{background:#ded3bc}.legend{color:var(--accent);margin:14px 0}.grid{display:grid;grid-template-columns:repeat(4,minmax(0,1fr));gap:1px;background:var(--line);border:1px solid var(--line)}article{background:var(--paper);padding:16px}h2{font-size:21px;font-weight:400;margin:0 0 4px}article p{min-height:60px;font-size:13px;color:var(--muted);margin:4px 0 12px}.well{position:relative;min-height:196px;display:flex;align-items:center;justify-content:center;background:#403d3a}.well canvas{width:192px;height:192px;max-width:100%;object-fit:contain}.strip{display:flex;justify-content:space-around;gap:8px;margin-top:14px}.strip img{width:64px;height:64px;max-width:30%;object-fit:contain}.native{image-rendering:pixelated}#stage{display:block;width:100%;height:auto;aspect-ratio:4/3;background:#35312b;touch-action:none;cursor:crosshair}h3{font-size:25px;font-weight:400;margin-bottom:8px}.stagebar{display:flex;justify-content:space-between;flex-wrap:wrap;gap:12px}.stagebar p{max-width:800px;color:var(--muted)}.atlas{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:24px;margin-top:24px}.atlas img{max-width:100%;height:auto}.atlas summary{cursor:pointer;padding:12px 0;border-top:1px solid var(--line)}a{color:var(--accent)}pre{white-space:pre-wrap;font:12px/1.7 ui-monospace,monospace;border-top:1px solid var(--line);padding-top:16px}footer{color:var(--muted);border-top:1px solid var(--line)}@media(max-width:800px){header{display:block}.grid{grid-template-columns:repeat(2,minmax(0,1fr))}header,main,footer{padding:20px}.atlas{grid-template-columns:1fr}}@media(prefers-reduced-motion:reduce){*{scroll-behavior:auto}}
label{min-width:0;max-width:100%}select{min-width:0;max-width:100%}pre{overflow-wrap:anywhere}.meta{overflow-wrap:anywhere}@media(max-width:800px){.toolbar label{flex:1 1 100%;width:100%}.toolbar select{width:100%}}
#grid [hidden]{display:none!important}
#grid>article{display:grid;grid-template-rows:64px 128px 196px auto;align-content:start}@media(max-width:520px){#grid>article{grid-template-rows:auto auto 196px auto}#grid>article p{min-height:0}}
#grid{grid-template-columns:repeat(5,minmax(0,1fr))}#stage{aspect-ratio:8/9}@media(max-width:1100px){#grid{grid-template-columns:repeat(3,minmax(0,1fr))}}@media(max-width:800px){#grid{grid-template-columns:repeat(2,minmax(0,1fr))}}@media(max-width:520px){#grid{grid-template-columns:minmax(0,1fr)}}
</style><header><div><small class="eyebrow">Private study / The Neverhood</small><h1>Cursor Atelier</h1></div><p>Seven gestures. Three original poses each. Compare the moving silhouette and the click point, not one attractive still. Nothing here replaces the game cursor.</p></header><main>
<div class="toolbar"><label>Scene palette<select id="sheet"></select></label><label>Gesture / source row<select id="row"></select></label><label>Inspection background<select id="bg"><option value="dark">Charcoal</option><option value="light">Ivory</option><option value="checker">Checker</option><option value="room">Room crop</option></select></label><label>Frame control<select id="phase"><option value="animate">Animate / original 6-tick loop</option><option value="0">Frame 0</option><option value="1">Frame 1</option><option value="2">Frame 2</option></select></label><button id="pause">Pause</button><output id="status"></output></div>
<p class="meta legend" id="binding"></p><div class="grid" id="grid"></div>
<div class="stagebar"><div><h3>Hotspot alignment bench</h3><p>Move or touch the room. All five candidates stay on the same logical click point. Vertical dividers change the rendering only, never the hit coordinate. The crosshair is the engine hotspot; it is not necessarily inside the visible tip.</p></div></div><canvas id="stage" width="1280" height="1440" aria-label="Interactive cursor alignment test with five variants"></canvas>
<div class="atlas"><details><summary>Original native gestures / first room, 4x nearest</summary><img src="sheets/6520a400/contact.png" alt="All 21 source cursor frames"></details><details><summary>Original native gestures / window palette, 4x nearest</summary><img src="sheets/41108c00/contact.png" alt="All 21 window cursor frames"></details></div>
<details><summary>338-sheet index / row4 diagnostic thumbnails</summary><p>Only the three focus sheets have source-established scene colors here. Other thumbnails deliberately use the first-room palette for inspection, NOT as a runtime binding. Each sheet folder retains all21 native frames, source indices/raw payload, and a complete4x nearest sheet.</p><img src="all-sheets-index.png" style="max-width:100%;height:auto" alt="All338 cursor sheet hashes and diagnostic row4 previews"></details>
<h3>Contract and evidence</h3><p><a href="manifest.json">Source manifest</a> / <a href="contract.json">Engine contract</a> / <a href="engine-map.json">264 mapped sheet usages</a> / <a href="candidates.json">Candidate provenance</a> / <a href="REPORT.md">Review notes</a> / <a href="validation.json">Validation</a></p><details><summary>Exact hotspots, timing, state rules and integration gate</summary><pre id="contract"></pre></details></main><footer>Local private derivatives. Source-derived and authored outputs are labeled separately. No uploads, GPU inference, runtime changes, or approval implied.</footer>
<script>const DATA=${data};
const $=id=>document.getElementById(id), variants=['nearest','smooth','neural','authored','blender'];
const titles=['Original / exact 4x','Conservative / non-neural','RealESRNet / RGB only','Authored / clay hypothesis','Blender / tail swing'];
const descriptions=['Original indices and frame ordinals. Pixel replication is the reference, not an HD restoration.','Bicubic foreground color + SDF silhouette. No invented detail; inspect thin parts and tip displacement.','Official local FP32 weights, CPU. Same alpha as conservative reference; colors may drift.','Source-traced outline and source-color foundation + authored translucent clay glaze and subtle grain. Not a freehand redraw or recovered detail.','Full 3D clay. Fixed cone and joint; tail swings center / left / right. Native 1024 px masters. Available only for first-room 6520a400, row 4.'];
const images=new Map(), rooms=new Map();for(const s of DATA.contract.focusSheets){const im=new Image();im.src='room-'+s.paletteResource+'.png';rooms.set(s.resource,im)}let room=rooms.get('6520a400');
for(const f of DATA.frames)for(const v of variants){const path=framePath(f,v);if(path&&!images.has(path)){const im=new Image();im.src=path;images.set(path,im)}}
for(const s of DATA.contract.focusSheets){const o=document.createElement('option');o.value=s.resource;o.textContent=s.label;$('sheet').append(o)}
for(let r=0;r<7;r++){const o=document.createElement('option');o.value=r;o.textContent=r+' / '+DATA.contract.rows[r].label;$('row').append(o)}$('row').value='4';$('sheet').value='6520a400';
variants.forEach((v,i)=>{const a=document.createElement('article');a.innerHTML='<h2>'+titles[i]+'</h2><p>'+descriptions[i]+'</p><div class="well"><canvas width="192" height="192"></canvas></div><div class="strip">'+[0,1,2].map(f=>'<img alt="Original ordinal '+f+'">').join('')+'</div>';$('grid').append(a)});
$('contract').textContent=JSON.stringify(DATA.contract,null,2);
let paused=matchMedia('(prefers-reduced-motion: reduce)').matches,tick=0,last=0,pointer={x:320,y:240};
$('pause').onclick=()=>{paused=!paused;$('pause').textContent=paused?'Play':'Pause'};$('pause').textContent=paused?'Play':'Pause';
function selected(f){return DATA.frames.find(x=>x.resource===$('sheet').value&&x.row===+$('row').value&&x.frame===f)}
function framePath(record,v){return v==='blender'?(record.resource==='6520a400'&&record.row===4?'blender-sculpt/fitted-v2/f'+record.frame+'-clay-1024.png?v=tail-swing-v4':null):record.native.replace('-native.png','-'+v+'.png')}
function frameImage(record,v){return images.get(framePath(record,v))}
function cross(c,x,y,size){c.save();c.strokeStyle='#57dbdf';c.lineWidth=1;c.beginPath();c.moveTo(x-size,y);c.lineTo(x+size,y);c.moveTo(x,y-size);c.lineTo(x,y+size);c.stroke();c.restore()}
function backdrop(c,w,h){const b=$('bg').value;c.fillStyle=b==='light'?'#ede6d4':'#403d3a';c.fillRect(0,0,w,h);if(b==='checker'){for(let y=0;y<h;y+=12)for(let x=0;x<w;x+=12){c.fillStyle=(x/12+y/12)%2?'#8b857c':'#b4ad9e';c.fillRect(x,y,12,12)}}if(b==='room'&&room.complete)c.drawImage(room,250,130,100,100,0,0,w,h)}
function draw(){room=rooms.get($('sheet').value);const f=$('phase').value==='animate'?Math.floor(tick/2)%3:+$('phase').value,record=selected(f),hot=DATA.contract.rows[record.row].hotspot;
$('status').textContent='tick '+tick+' / frame '+f+' / hotspot '+hot.join(',');const binding=DATA.contract.focusSheets.find(s=>s.resource===record.resource);$('binding').textContent=binding.paletteNote;
document.querySelectorAll('#grid > article').forEach((a,i)=>{const c=a.querySelector('canvas').getContext('2d');backdrop(c,192,192);c.imageSmoothingEnabled=variants[i]!=='nearest';c.imageSmoothingQuality='high';const im=frameImage(record,variants[i]),available=!!framePath(record,variants[i]);a.dataset.available=String(available);if(im?.complete&&im.naturalWidth)c.drawImage(im,0,0,192,192);else if(!available){c.fillStyle='#fff1d2';c.font='12px monospace';c.fillText('Only first-room r4',20,96)}cross(c,hot[0]*6,hot[1]*6,7);a.querySelector('.strip').hidden=!available;a.querySelectorAll('img').forEach((im,f)=>{const path=framePath(selected(f),variants[i]);if(path)im.src=path;else im.removeAttribute('src');im.style.background=$('bg').value==='light'?'#ede6d4':'#403d3a'})});
const c=$('stage').getContext('2d');c.clearRect(0,0,1280,1440);variants.forEach((v,i)=>{const ox=(i%2)*640,oy=Math.floor(i/2)*480;c.save();c.beginPath();c.rect(ox,oy,640,480);c.clip();if(room.complete&&room.naturalWidth)c.drawImage(room,ox,oy,640,480);c.fillStyle='#171612c9';c.fillRect(ox,oy,640,42);c.fillStyle='#fff1d2';c.font='18px Georgia';c.fillText(titles[i]+' / 32 logical px',ox+14,oy+28);const py=oy+pointer.y,px=ox+pointer.x;const im=frameImage(record,v);c.imageSmoothingEnabled=v!=='nearest';if(im?.complete&&im.naturalWidth)c.drawImage(im,px-hot[0],py-hot[1],32,32);else if(!framePath(record,v))c.fillText('Blender is modeled only for first-room r4.',ox+20,oy+80);cross(c,px,py,7);c.restore();c.strokeStyle='#eee6d466';c.strokeRect(ox,oy,640,480)});window.cursorReviewState={tick,frame:f,resource:record.resource,row:record.row,hotspot:hot,logicalPointer:pointer,variantCount:variants.length,blenderAvailable:!!framePath(record,'blender'),loaded:[...images.values()].filter(i=>i.complete&&i.naturalWidth).length}}
const move=e=>{const r=e.currentTarget.getBoundingClientRect();pointer={x:((e.clientX-r.left)/r.width*e.currentTarget.width)%640,y:((e.clientY-r.top)/r.height*e.currentTarget.height)%480}};$('stage').onpointermove=move;$('stage').onpointerdown=move;
function loop(time){if(!last)last=time;if(!paused&&time-last>=DATA.contract.tickMilliseconds){const n=Math.floor((time-last)/DATA.contract.tickMilliseconds);tick=(tick+n)%6;last+=n*DATA.contract.tickMilliseconds}else if(paused)last=time;draw();requestAnimationFrame(loop)}requestAnimationFrame(loop);
</script><script>window.CURSOR_BLENDER_RESULTS=${blenderData};</script><script src="blender-comparison.js?v=tail-swing-v4"></script></html>`;
await writeFile(base + 'index.html', html);
await page.goto(new URL('file://' + base + 'index.html').href);
await page.waitForFunction(count => window.cursorReviewState?.loaded === count, manifest.frames.length * 4 + 3);
await page.setViewportSize({ width: 1440, height: 1100 });
await page.screenshot({ path: base + 'review-desktop.png', fullPage: true });
await page.selectOption('#phase', '2');
assert.equal(await page.locator('#phase').inputValue(), '2');
await page.waitForFunction(() => window.cursorReviewState.frame === 2);
const states = [];
for (const sheet of contract.focusSheets) for (let row = 0; row < 7; row++) for (let phase = 0; phase < 3; phase++) {
  await page.selectOption('#sheet', sheet.resource); await page.selectOption('#row', String(row)); await page.selectOption('#phase', String(phase));
  await page.waitForFunction(({ resource, row, phase }) => window.cursorReviewState.resource === resource && window.cursorReviewState.row === row && window.cursorReviewState.frame === phase, { resource: sheet.resource, row, phase });
  states.push(await page.evaluate(() => window.cursorReviewState));
}
await page.selectOption('#phase', 'animate');
const timingStates = await page.evaluate(() => new Promise(resolve => {
  const states = new Map();
  function collect() {
    const state = window.cursorReviewState;
    states.set(state.tick, { tick: state.tick, frame: state.frame });
    if (states.size === 6) resolve([...states.values()]);
    else requestAnimationFrame(collect);
  }
  requestAnimationFrame(collect);
}));
for (const state of timingStates) assert.equal(state.frame, Math.floor(state.tick / 2));
await page.locator('#pause').click();
const pausedTick = await page.evaluate(() => window.cursorReviewState.tick);
await page.evaluate(() => new Promise(resolve => setTimeout(resolve, 130)));
assert.equal(await page.evaluate(() => window.cursorReviewState.tick), pausedTick);
await page.setViewportSize({ width: 390, height: 844 });
await page.screenshot({ path: base + 'review-mobile.png', fullPage: true });
assert.equal(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth), true);
assert.deepEqual(errors, []);
await writeFile(base + 'browser-validation.json', JSON.stringify({ states, timingStates, pauseVerified: true, errors, mobileOverflow: false, fileURLWorks: true }, null, 2));
await browser.close();
console.log(JSON.stringify({ svgRasterized: candidates.frames.length, browserStates: states.length, errors }));

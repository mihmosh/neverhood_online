// Real browser tests use an isolated QA project, never the user's annotations.
import assert from 'node:assert/strict';
import {chromium} from '/tmp/kilo/node_modules/playwright/index.mjs';

const origin=process.env.ZONE_QA_ORIGIN||'http://127.0.0.1:8769';
const url=origin+'/zone-map-qa/';
const browser=await chromium.launch({headless:true,
 executablePath:'/home/mosha/.cache/ms-playwright/chromium-1217/chrome-linux64/chrome',args:['--no-sandbox']});
const errors=[],bad=[];
const page=await browser.newPage({viewport:{width:1440,height:1000}});
page.on('pageerror',e=>errors.push(e.message));
page.on('response',r=>{if(r.status()>=400&&r.status()!==409)bad.push([r.status(),r.url()])});
async function get(path){const r=await page.request.get(origin+path);assert.equal(r.status(),200);return r.json()}
async function point(side,x,y){
 const box=await page.locator(`#frame-${side}-overlay`).boundingBox();
 const scale=Math.min(box.width/320,box.height/240);
 await page.mouse.click(box.x+(box.width-320*scale)/2+(x+.5)*scale,
                       box.y+(box.height-240*scale)/2+(y+.5)*scale);
}
try{
 const initial=await get('/api/project');
 assert.ok(!initial.anchors.length||initial.notes?.startsWith('QA integration'),'Never overwrite non-QA data');
 const reset=await page.request.post(origin+'/api/project',{data:{revision:initial.revision,selectedVideos:[],anchors:[],notes:'QA integration only; not physical/user anchor data'}});
 assert.equal(reset.status(),200);
 await page.goto(url);
 await page.waitForFunction(()=>document.querySelectorAll('#video-cards [data-video-id]').length===47);
 const graph=await get('/api/graph');
 assert.equal(graph.videos.length,47);assert.equal(graph.edges.length,43);
 assert.equal(await page.locator('#video-cards [data-video-id]').count(),47);
 assert.equal(await page.locator('#route-state').innerText(),'Вид 0 / 1');
 const forward=graph.edges.find(e=>e.from===graph.initialNode&&e.videoId==='0008a0c3');
 assert.ok(forward);
 await page.locator('[data-tab="routes"]').click();
 assert.equal(await page.locator('#route-graph [data-graph-resource]').count(),47);
 await page.locator('#route-graph [data-graph-resource="0008a0c3"] .card-open').click();
 await page.waitForFunction(()=>document.querySelector('#hero-player').readyState>=2);
 const playback=await page.locator('#hero-player').evaluate(async video=>{await video.play();return{duration:video.duration,paused:video.paused}});
 assert.ok(playback.duration>0&&!playback.paused,'Real local video plays after a normal graph-card click');
 await page.locator('#hero-player').evaluate(video=>{video.currentTime=Math.max(0,video.duration-.03);video.play()});
 const destination=graph.nodes.find(n=>n.id===forward.to);
 await page.waitForFunction(text=>document.querySelector('#route-state').textContent===text,`Вид ${destination.scene} / ${destination.index}`);
 await page.locator('#route-back').click();
 assert.equal(await page.locator('#route-state').innerText(),'Вид 0 / 1');
 await page.locator('[data-tab="materials"]').click();
 const still=graph.videos.find(v=>v.kind==='still');
 const heldNode=graph.nodes.find(n=>n.heldVideoId===still.id);
 await page.locator(`#video-cards [data-video-id="${still.id}"] .card-open`).click();
 assert.equal(await page.locator('#route-state').innerText(),`Вид ${heldNode.scene} / ${heldNode.index}`);
 assert.equal(await page.locator('#hero-player').isVisible(),false);
 const exit=graph.edges.find(e=>e.videoId==='00094245');
 await page.locator('#video-cards [data-video-id="00094245"] .card-open').click();
 await page.waitForFunction(()=>document.querySelector('#hero-player').readyState>=2);
 await page.locator('#hero-player').evaluate(v=>{v.currentTime=v.duration-.03;v.play()});
 await page.waitForFunction(label=>document.querySelector('#route-state').textContent===label,graph.nodes.find(n=>n.id===exit.to).label);
 await page.locator('#hero-play').click();
 await page.waitForFunction(()=>document.querySelector('#hero-player').currentTime>.1&&!document.querySelector('#hero-player').ended);
 assert.equal(await page.locator('#route-state').innerText(),`Вид ${graph.nodes.find(n=>n.id===exit.from).scene} / ${graph.nodes.find(n=>n.id===exit.from).index}`);
 await page.locator('#hero-player').evaluate(v=>v.pause());
 await page.locator('#select-all').click();assert.equal(await page.locator('#selected-count').innerText(),'47');
 await page.locator('#clear-selection').click();
 for(const id of ['2028a041','0008a0c3'])await page.locator(`#video-cards input[data-select-video="${id}"]`).check();
 assert.equal(await page.locator('#selected-count').innerText(),'2');
 await page.locator('[data-tab="compare"]').click();
 await page.locator('#frame-a-video').selectOption('2028a041');
 await page.locator('#frame-b-video').selectOption('0008a0c3');
 await page.locator('#frame-a-index').fill('0');await page.locator('#frame-a-freeze').click();
 await page.locator('#frame-b-index').fill('0');await page.locator('#frame-b-freeze').click();
 await page.waitForFunction(()=>[...document.querySelectorAll('.native-stage img')].filter(i=>!i.hidden).length===2&&
  [...document.querySelectorAll('.native-stage img')].filter(i=>!i.hidden).every(i=>i.complete&&i.naturalWidth===320));
 await page.locator('#frame-a-overlay').scrollIntoViewIfNeeded();await point('a',100,90);
 await page.locator('#frame-b-overlay').scrollIntoViewIfNeeded();await point('b',100,90);
 await page.locator('#anchor-label').fill('QA integration: test point, not physical assertion');
 await page.locator('#anchor-confirm').check();
 await page.locator('#add-anchor').click();
 const saveResponse=page.waitForResponse(r=>r.url().endsWith('/api/project')&&r.request().method()==='POST');
 await page.locator('#save-project').click();assert.equal((await saveResponse).status(),200);
 const saved=await get('/api/project');
 assert.deepEqual(saved.selectedVideos.sort(),['0008a0c3','2028a041']);
 assert.equal(saved.anchors.length,1);assert.equal(saved.anchors[0].geometryStatus,'pending');
 assert.equal(saved.anchors[0].observations.length,2);
 for(const o of saved.anchors[0].observations){assert.equal(o.x,100);assert.equal(o.y,90);assert.equal(o.width,320);assert.ok(o.pngSHA256&&o.rgbSHA256)}
 await page.locator('#export-project').click();
 await page.waitForFunction(()=>!document.querySelector('#download-export').hidden);
 const exported=await page.locator('#download-export').getAttribute('href');
 const jobResponse=await page.request.get(exported);assert.equal(jobResponse.status(),200);
 const job=await jobResponse.json();
 assert.equal(job.videos.length,2);assert.equal(job.anchors.length,1);assert.equal(job.requiredFrames.length,2);
 assert.equal(job.jointOptimization.coordinateSystems,1);assert.equal(job.jointOptimization.allowIndependentVideoScale,false);
 assert.equal(job.globalFrame.reuseAnchorCoordinatesAcrossResults,true);
 assert.equal(job.globalFrame.validatedAnchorRegistryRequiredBeforeResultAcceptance,true);
 assert.equal(job.globalFrame.initialized,false);
 assert.equal(job.anchors[0].worldPosition,null);assert.equal(job.anchors[0].geometryStatus,'pending');
 assert.equal(job.reconstructionStarted,false);
 await page.reload();await page.waitForFunction(()=>document.querySelectorAll('#anchor-list .anchor-row').length===1);
 const second=await browser.newPage();await second.goto(url);await second.waitForFunction(()=>document.querySelectorAll('#video-cards [data-video-id]').length===47);
 await page.locator('#video-cards input[data-select-video="00080044"]').check();await page.locator('#save-project').click();
 await page.waitForFunction(revision=>document.querySelector('#project-status').textContent.includes(String(revision)),saved.revision+1);
 await second.locator('#video-cards input[data-select-video="00084242"]').check();await second.locator('#save-project').click();
 await second.waitForFunction(()=>!document.querySelector('#conflict-banner').hidden);
 const authoritative=await get('/api/project');assert.ok(authoritative.selectedVideos.includes('00080044'));assert.ok(!authoritative.selectedVideos.includes('00084242'));
 await second.close({runBeforeUnload:false});
 await page.locator('#video-search').fill('2028a041');assert.equal(await page.locator('#video-cards [data-video-id]').count(),1);
 await page.locator('#video-search').fill('');
 await page.screenshot({path:'/tmp/kilo/zone-map-qa-desktop.png'});
 await page.setViewportSize({width:390,height:844});
 assert.equal(await page.evaluate(()=>document.documentElement.scrollWidth>innerWidth),false);
 await page.screenshot({path:'/tmp/kilo/zone-map-qa-mobile.png',fullPage:true});
 assert.deepEqual(errors,[]);assert.deepEqual(bad,[]);
 console.log(JSON.stringify({nodes:graph.nodes.length,edges:graph.edges.length,videos:graph.videos.length,
  playback,anchorId:saved.anchors[0].id,revision:saved.revision,nativeCoordinates:'100,90 in 320x240',
  jointJob:exported,conflictProtected:true,geometryPending:true,reconstructionStarted:false,errors,bad},null,2));
}finally{await browser.close()}

// Real Chromium regression checks. No packages or browser downloads required.
import assert from 'node:assert/strict';
import {readFile} from 'node:fs/promises';
import {chromium} from '/tmp/kilo/node_modules/playwright/index.mjs';

const run=process.env.FLIGHT_RUN || '/home/mosha/neverhood-upscaling/data/world-reconstruction/opening-zone-20261024T135634Z-50bdb881';
const url=process.env.FLIGHT_URL || 'http://localhost:8766/opening-zone-20261024T135634Z-50bdb881/viewer.html';
const canonical=JSON.parse(await readFile(`${run}/cameras.json`,'utf8'));
const browser=await chromium.launch({executablePath:'/home/mosha/.cache/ms-playwright/chromium-1217/chrome-linux64/chrome',headless:true,args:['--no-sandbox','--use-gl=angle','--use-angle=swiftshader','--enable-unsafe-swiftshader']});
const errors=[],requests=[];
const page=await browser.newPage({viewport:{width:1440,height:1100},deviceScaleFactor:1});
page.on('pageerror',e=>errors.push(e.message));
page.on('console',e=>{if(e.type()==='error')errors.push(e.text())});
page.on('request',r=>requests.push(r.url()));
const state=()=>page.evaluate(()=>window.flightViewer.state);
const distance=(a,b)=>Math.hypot(...a.map((v,i)=>v-b[i]));
const waitDraw=async old=>page.waitForFunction(n=>window.flightViewer.state.drawCount>n,old,{timeout:30000});
const reset=async()=>{const old=await state();await page.locator('#reset').click();await waitDraw(old.drawCount)};
const keyMove=async(key,boost=false)=>{
 await page.locator('canvas').focus();const before=await state();
 if(boost)await page.keyboard.down('Shift');await page.keyboard.down(key);
 await page.waitForFunction(t=>window.flightViewer.state.movementSeconds>=t,before.movementSeconds+.3,{timeout:30000});await page.keyboard.up(key);if(boost)await page.keyboard.up('Shift');
 await page.waitForTimeout(150);return {before,after:await state()};
};
try {
 await page.goto(url,{waitUntil:'load',timeout:120000});
 await page.waitForFunction(()=>window.flightViewer?.state.drawCount>0,null,{timeout:120000});
 const initial=await state();assert.equal(initial.mode,'fly');assert.equal(initial.sourceFrame,1000);
 assert.equal(await page.locator('#camera option').count(),24);
 assert.deepEqual(initial.position,canonical.cameras[0].cam2world.slice(0,3).map(r=>r[3]));
 assert.deepEqual(initial.intrinsics,canonical.cameras[0].intrinsics);
 assert.ok(initial.near>0&&initial.far>initial.near&&initial.projection.every(Number.isFinite));
 await page.screenshot({path:'/tmp/kilo/opening-flight-desktop.png',fullPage:true});
 await page.locator('#display').selectOption('points');await page.waitForTimeout(100);
 const movements={};
 for(const key of ['w','s','a','d','q','e','Space','Control']){
  await reset();const result=await keyMove(key);const d=distance(result.before.position,result.after.position);
  assert.ok(d>initial.speed*.025,`${key} must move camera: ${d}`);
  assert.notDeepEqual(result.before.viewMatrix,result.after.viewMatrix,`${key} must change view matrix`);
  const delta=result.after.position.map((v,i)=>v-result.before.position[i]);
  const basis=result.before.orientation,axis=['a','d'].includes(key)?0:2;
  if(['w','s','a','d'].includes(key)){
   const along=delta.reduce((s,v,i)=>s+v*basis[i][axis],0);
   assert.ok(['s','a'].includes(key)?along<0:along>0,`${key} correct camera-space direction`);
  }
  movements[key]=d;
 }
 await reset();const normal=await keyMove('w');await reset();const boosted=await keyMove('w',true);
 const boostRatio=(distance(boosted.before.position,boosted.after.position)/boosted.after.movementSeconds)/(distance(normal.before.position,normal.after.position)/normal.after.movementSeconds);
 assert.ok(Math.abs(boostRatio-5)<1e-6,`Shift world-units/s ratio ${boostRatio}`);
 await reset();await page.locator('canvas').hover();await page.mouse.wheel(0,-250);await page.waitForTimeout(100);
 assert.ok((await state()).speed>initial.speed,'wheel changes speed, not model zoom');
 assert.deepEqual((await state()).position,initial.position);

 // Real pointer lock, mouse yaw/pitch, Escape and Tab release without a keyboard trap.
 await reset();await page.locator('canvas').click();
 await page.waitForFunction(()=>window.flightViewer.state.pointerLocked,null,{timeout:10000});
 await page.mouse.move(800,600);await page.mouse.move(920,640);await page.waitForTimeout(200);
 const turned=await state();assert.ok(Math.abs(turned.yaw)>0);assert.notDeepEqual(turned.orientation,initial.orientation);
 assert.deepEqual(turned.position,initial.position,'mouse turns camera without moving model or position');
 await page.keyboard.press('Escape');await page.waitForFunction(()=>!window.flightViewer.state.pointerLocked);
 await page.locator('canvas').click();await page.waitForFunction(()=>window.flightViewer.state.pointerLocked);
 await page.keyboard.press('Tab');await page.waitForFunction(()=>!window.flightViewer.state.pointerLocked);
 assert.equal(await page.locator('canvas').evaluate(c=>c===document.activeElement),false,'Tab leaves canvas');
 await reset();assert.deepEqual((await state()).orientation,initial.orientation);assert.deepEqual((await state()).position,initial.position);

 // Drag fallback must work even when Pointer Lock API is absent.
 await page.locator('canvas').evaluate(c=>Object.defineProperty(c,'requestPointerLock',{value:undefined,configurable:true}));
 const box=await page.locator('canvas').boundingBox();
 await page.mouse.move(box.x+box.width/2,box.y+box.height/2);await page.mouse.down();
 await page.mouse.move(box.x+box.width/2+140,box.y+box.height/2+80,{steps:5});await page.mouse.up();await page.waitForTimeout(100);
 assert.ok(Math.abs((await state()).yaw)>0,'fallback drag turns camera');
 await page.mouse.move(box.x+box.width/2,box.y+box.height/2);await page.mouse.down();
 // Synthetic pointer movement extends the actual captured drag to exercise clamp extremes.
 await page.locator('canvas').evaluate(c=>c.dispatchEvent(new PointerEvent('pointermove',{pointerId:1,clientX:700,clientY:-100000})));
 await page.mouse.up();assert.ok(Math.abs((await state()).pitch)<=Math.PI/2-.009);assert.ok(Math.abs((await state()).pitch)>1.55);

 // All 24 exact source K/poses, not an orbit of a single source.
 for(let i=0;i<canonical.cameras.length;i++){
  const before=await state();await page.locator('#camera').selectOption(String(i));await waitDraw(before.drawCount);
  const current=await state(),expected=canonical.cameras[i];
  assert.equal(current.cameraIndex,i);assert.deepEqual(current.sourcePose,expected.cam2world);
  assert.deepEqual(current.intrinsics,expected.intrinsics);
  assert.deepEqual(current.position,expected.cam2world.slice(0,3).map(r=>r[3]));
  assert.deepEqual(current.orientation,expected.cam2world.slice(0,3).map(r=>r.slice(0,3)));
 }
 await reset();await page.locator('canvas').focus();await page.keyboard.down('w');await page.waitForTimeout(150);
 await page.evaluate(()=>window.dispatchEvent(new Event('blur')));const blurred=await state();
 await page.waitForTimeout(250);assert.deepEqual((await state()).position,blurred.position);assert.deepEqual((await state()).pressed,[]);
 await page.keyboard.up('w');
 await page.locator('canvas').focus();await page.keyboard.down('w');await page.locator('#camera').focus();
 const focusBlur=await state();await page.waitForTimeout(200);assert.deepEqual((await state()).position,focusBlur.position);await page.keyboard.up('w');
 await page.keyboard.press('w');await page.waitForTimeout(100);assert.deepEqual((await state()).position,focusBlur.position,'select focus does not fly');

 // Idle frames stop. Hidden pages clear input and do not render until visible again.
 await page.waitForTimeout(100);const idle=await state();await page.waitForTimeout(200);assert.equal((await state()).drawCount,idle.drawCount);assert.equal((await state()).rafPending,false);
 await page.locator('canvas').focus();await page.keyboard.down('w');
 await page.evaluate(()=>{Object.defineProperty(document,'hidden',{value:true,configurable:true});document.dispatchEvent(new Event('visibilitychange'))});
 const hidden=await state();await page.waitForTimeout(200);assert.equal((await state()).drawCount,hidden.drawCount);assert.deepEqual((await state()).pressed,[]);assert.equal((await state()).rafPending,false);
 await page.keyboard.up('w');await page.evaluate(()=>{delete document.hidden;document.dispatchEvent(new Event('visibilitychange'))});
 await reset();await page.locator('#display').selectOption('surface');await page.waitForTimeout(500);
 assert.equal(await page.evaluate(()=>document.documentElement.scrollWidth>innerWidth),false);
 const mobile=await browser.newPage({viewport:{width:390,height:844},deviceScaleFactor:2,isMobile:true,hasTouch:true});
 mobile.on('pageerror',e=>errors.push(e.message));mobile.on('console',e=>{if(e.type()==='error')errors.push(e.text())});
 await mobile.goto(url,{waitUntil:'load',timeout:120000});await mobile.waitForFunction(()=>window.flightViewer?.state.drawCount>0,null,{timeout:120000});
 assert.equal(await mobile.evaluate(()=>document.documentElement.scrollWidth>innerWidth),false,'mobile has no horizontal overflow');
 assert.equal(await mobile.locator('canvas').evaluate(c=>c.width),780,'DPR backing width');
 assert.equal(await mobile.locator('.touch').isVisible(),true);
 await mobile.screenshot({path:'/tmp/kilo/opening-flight-mobile-page.png',fullPage:true});
 await mobile.locator('canvas').scrollIntoViewIfNeeded();
 await mobile.screenshot({path:'/tmp/kilo/opening-flight-mobile.png'});
 await mobile.locator('#display').selectOption('points');
 const mobileBefore=await mobile.evaluate(()=>window.flightViewer.state);
 const button=mobile.locator('[data-move="KeyW"]');await button.scrollIntoViewIfNeeded();
 const touchBox=await button.boundingBox(),cdp=await mobile.context().newCDPSession(mobile);
 await cdp.send('Input.dispatchTouchEvent',{type:'touchStart',touchPoints:[{x:touchBox.x+20,y:touchBox.y+20}]});await mobile.waitForTimeout(400);
 await cdp.send('Input.dispatchTouchEvent',{type:'touchEnd',touchPoints:[]});await mobile.waitForTimeout(100);
 const mobileAfter=await mobile.evaluate(()=>window.flightViewer.state);
 assert.ok(distance(mobileBefore.position,mobileAfter.position)>0,'mobile touch button moves camera');assert.deepEqual(mobileAfter.touchPressed,[]);
 const mobileCanvas=await mobile.locator('canvas').boundingBox();
 await cdp.send('Input.dispatchTouchEvent',{type:'touchStart',touchPoints:[{x:150,y:mobileCanvas.y+100}]});
 await cdp.send('Input.dispatchTouchEvent',{type:'touchMove',touchPoints:[{x:230,y:mobileCanvas.y+140}]});
 await cdp.send('Input.dispatchTouchEvent',{type:'touchEnd',touchPoints:[]});await mobile.waitForTimeout(100);
 assert.ok(Math.abs((await mobile.evaluate(()=>window.flightViewer.state)).yaw)>0,'mobile drag changes yaw');
 await mobile.close();
 assert.deepEqual(errors,[]);assert.ok(requests.every(u=>new URL(u).origin===new URL(url).origin),'no CDN/network dependencies');
 console.log(JSON.stringify({url,vertices:initial.vertices,triangles:initial.triangles,sourceCameras:24,movements,boostRatio,errors,requests,screenshots:['/tmp/kilo/opening-flight-desktop.png','/tmp/kilo/opening-flight-mobile.png']},null,2));
} finally {await browser.close()}

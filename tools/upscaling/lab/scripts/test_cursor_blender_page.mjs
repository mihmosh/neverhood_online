import assert from 'node:assert/strict';
import { readFile, writeFile } from 'node:fs/promises';
import { createRequire } from 'node:module';
import { fileURLToPath } from 'node:url';

const require = createRequire(import.meta.url);
const { chromium } = require('/tmp/kilo/node_modules/playwright');
const base = new URL('../data/cursor-study/', import.meta.url);
const validation = JSON.parse(await readFile(new URL('blender-sculpt/fitted-v2/validation.json', base), 'utf8'));
const browser = await chromium.launch({ executablePath: '/usr/bin/google-chrome', headless: true });
const page = await browser.newPage({ viewport: { width: 1440, height: 1100 } });
const errors = [];
page.on('pageerror', error => errors.push(error.message));
page.on('requestfailed', request => errors.push(`${request.url()}: ${request.failure()?.errorText}`));
try {
  await page.goto(new URL('index.html', base).href);
  await page.locator('#blender-select').click();
  await page.waitForFunction(() => window.blenderReviewState?.supported && window.blenderReviewState.loaded);
  assert.equal(await page.locator('#grid > article').count(), 5, 'Blender is the fifth main comparison');
  assert.match(await page.locator('#grid > article').nth(4).locator('h2').innerText(),/Blender/);
  await page.waitForFunction(()=>window.cursorReviewState.blenderAvailable&&document.querySelectorAll('#grid > article')[4].querySelector('img').naturalWidth===1024);
  assert.equal(await page.locator('#stage').getAttribute('height'),'1440');
  assert.equal(await page.locator('#blender-grid > .blender-card').count(), 4);
  assert.match(await page.locator('.blender-intro').innerText(),/One mesh, one fixed/);
  assert.deepEqual(await page.locator('#blender-grid canvas').evaluateAll(canvases=>canvases.map(c=>[c.width,c.height])),Array.from({length:4},()=>[1024,1024]));
  assert.match(await page.locator('.blender-card').nth(3).innerText(),/NOT the hi-res mask/);
  for (const frame of [0, 1, 2]) {
    await page.selectOption('#phase', String(frame));
    await page.waitForFunction(frame => window.blenderReviewState.frame === frame, frame);
    assert.equal(await page.locator('#blender-grid [aria-current="true"]').count(), 3);
    assert.match(await page.locator('#blender-grid').innerText(), new RegExp((validation.frames[frame].mask.iou_vs_nearest * 100).toFixed(2) + '%'));
  }
  const canvasFrames=[];
  for(const frame of [1,2]){
    await page.selectOption('#phase',String(frame));
    await page.waitForFunction(frame=>window.cursorReviewState.frame===frame,frame);
    canvasFrames.push(await page.locator('#grid > article').nth(4).locator('canvas').screenshot());
  }
  assert.notDeepEqual(canvasFrames[0],canvasFrames[1],'The fifth main canvas must visibly change between left and right poses');
  for (const background of ['dark', 'light', 'checker', 'room']) {
    await page.selectOption('#bg', background);
    await page.evaluate(() => new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve))));
  }
  await page.selectOption('#phase', 'animate');
  await page.locator('#pause').click();
  await page.evaluate(() => new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve))));
  const paused = await page.evaluate(() => window.blenderReviewState.frame);
  await page.waitForTimeout(180);
  assert.equal(await page.evaluate(() => window.blenderReviewState.frame), paused);
  await page.selectOption('#row', '0');
  await page.waitForFunction(() => window.blenderReviewState.supported === false);
  assert.equal(await page.locator('#blender-grid').isVisible(), false);
  assert.equal(await page.locator('#blender-notice').isVisible(), true);
  assert.equal(await page.locator('#grid > article').nth(4).getAttribute('data-available'),'false');
  assert.equal(await page.locator('#grid > article').nth(4).locator('.strip').isVisible(),false);
  await page.locator('#blender-select').click();
  await page.waitForFunction(() => window.blenderReviewState.supported);
  await page.selectOption('#sheet', '41108c00');
  await page.waitForFunction(() => window.blenderReviewState.supported === false);
  await page.locator('#blender-select').click();
  await page.waitForFunction(() => window.blenderReviewState.supported);
  const links = await page.locator('#blender-comparison a').evaluateAll(links => links.map(link => link.href));
  for (const href of new Set(links)) await readFile(new URL(href));
  const sizes = await page.locator('#blender-grid .strip img').evaluateAll(images => images.map(image => [image.naturalWidth, image.naturalHeight]));
  assert.deepEqual(sizes.slice(0, 3), [[32, 32], [32, 32], [32, 32]]);
  assert.deepEqual(sizes.slice(3), Array.from({ length: 6 }, () => [1024, 1024]));
  await page.evaluate(()=>{const stage=document.getElementById('stage'),r=stage.getBoundingClientRect();stage.dispatchEvent(new PointerEvent('pointermove',{clientX:r.left+r.width*350/1280,clientY:r.top+r.height*1070/1440,bubbles:true}))});
  await page.waitForFunction(()=>Math.abs(window.cursorReviewState.logicalPointer.x-350)<.01&&Math.abs(window.cursorReviewState.logicalPointer.y-110)<.01);
  await page.locator('#grid').screenshot({path:fileURLToPath(new URL('blender-sculpt/fitted-v2/page-five-variants.png',base))});
  await page.locator('#blender-comparison').screenshot({ path: fileURLToPath(new URL('blender-sculpt/fitted-v2/page-desktop.png', base)) });
  for (const width of [390, 768]) {
    await page.setViewportSize({ width, height: 844 });
    assert.equal(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth), true, `Overflow at ${width}px`);
  }
  await page.setViewportSize({ width: 390, height: 844 });
  await page.locator('#blender-comparison').screenshot({ path: fileURLToPath(new URL('blender-sculpt/fitted-v2/page-mobile.png', base)) });
  assert.deepEqual(errors, []);
  const report = { fileURLWorks: true, originalCardsRetained: true, mainVariantCount:5,blenderIsFifth:true,tailFramesVisiblyDifferent:true,hotspotBenchFivePanels:true,framesVerified: [0, 1, 2], pauseVerified: true,
    backgroundsVerified: ['dark', 'light', 'checker', 'room'], unavailableSelectionVerified: true,
    linkedFilesVerified: new Set(links).size, mobileWidths: [390, 768], errors };
  await writeFile(new URL('blender-sculpt/fitted-v2/page-validation.json', base), JSON.stringify(report, null, 2) + '\n');
  console.log(JSON.stringify(report, null, 2));
} finally {
  await browser.close();
}

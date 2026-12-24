// Media-only real-browser smoke test; never reads or writes project annotations.
import assert from 'node:assert/strict';
import {readFile} from 'node:fs/promises';
import {chromium, firefox} from '/home/mosha/.nvm/versions/node/v22.22.2/lib/node_modules/playwright/index.mjs';

const origin = process.env.ZONE_MEDIA_ORIGIN || 'http://127.0.0.1:8768';
const index = JSON.parse(await readFile(new URL('../data/world-reconstruction/zone-map/media-index.json', import.meta.url)));
assert.equal(Object.keys(index.videos).length, 34);
assert.equal(Object.keys(index.stills).length, 13);
assert.deepEqual(index.failures, {});
assert.ok(index.totalBytes < 200_000_000);
for (const still of Object.values(index.stills)) {
  assert.equal(still.status, 'still');
  assert.equal(still.frameCount, 3);
  assert.equal(still.url, null);
}

for (const [name, engine, executablePath] of [
  ['chromium', chromium, '/home/mosha/.cache/ms-playwright/chromium-1217/chrome-linux64/chrome'],
  ['firefox', firefox, '/home/mosha/.cache/ms-playwright/firefox-1511/firefox/firefox'],
]) {
  const browser = await engine.launch({headless: true, executablePath,
    args: name === 'chromium' ? ['--no-sandbox'] : []});
  try {
    const page = await browser.newPage({viewport: {width: 384, height: 844}});
    const errors = [];
    page.on('pageerror', error => errors.push(error.message));
    await page.route('**/*', route => {
      assert.equal(new URL(route.request().url()).origin, origin, 'Private media must remain same-origin');
      return route.continue();
    });
    await page.goto(origin + '/zone-map/media-index.json');
    // Replace only this test page's DOM, without running or changing the editor.
    await page.setContent('<video muted playsinline style="width:320px;height:240px"></video>');
    assert.equal(await page.locator('video').evaluate(v => v.canPlayType('video/webm; codecs="vp8"')), 'probably');
    for (const [id, item] of Object.entries(index.videos)) {
      const result = await page.locator('video').evaluate(async (video, item) => {
        video.pause();
        video.src = item.url;
        video.load();
        const timeout = setTimeout(() => video.dispatchEvent(new Event('test-timeout')), 10000);
        try {
          await new Promise((resolve, reject) => {
            video.onloadeddata = resolve;
            video.onerror = () => reject(new Error(`media error ${video.error?.code}: ${video.error?.message}`));
            video.addEventListener('test-timeout', () => reject(new Error('media timeout')), {once: true});
          });
          const before = video.currentTime;
          await video.play();
          await new Promise((resolve, reject) => {
            const check = () => {
              if (video.error) return reject(new Error(video.error.message));
              if (video.currentTime > before + .1) return resolve();
              video.requestVideoFrameCallback(check);
            };
            video.requestVideoFrameCallback(check);
            video.addEventListener('test-timeout', () => reject(new Error('playback did not advance')), {once: true});
          });
          video.pause();
          return {before, after: video.currentTime, duration: video.duration,
            width: video.videoWidth, height: video.videoHeight, error: video.error,
            decoded: video.getVideoPlaybackQuality().totalVideoFrames};
        } finally {
          clearTimeout(timeout);
        }
      }, item);
      assert.ok(result.after > result.before + .1, `${name} ${id}: time advances`);
      assert.ok(result.decoded >= 2, `${name} ${id}: decoded multiple frames`);
      assert.equal(result.width, 320);
      assert.equal(result.height, 240);
      assert.equal(result.error, null);
      assert.ok(Math.abs(result.duration - item.duration) <= .0021);
      console.log(`${name} ${id}: WebM.play ${result.before.toFixed(3)} -> ${result.after.toFixed(3)}, ${result.decoded} decoded`);
    }
    assert.deepEqual(errors, []);
  } finally {
    await browser.close();
  }
}
console.log('PASS: 34/34 WebMs play and advance in both Chromium and Firefox; 13 explicit stills.');

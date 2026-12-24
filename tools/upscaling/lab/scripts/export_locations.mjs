#!/usr/bin/env node
import assert from 'node:assert/strict';
import fs from 'node:fs/promises';
import { createReadStream } from 'node:fs';
import path from 'node:path';
import { fileURLToPath } from 'node:url';
import { createHash, randomUUID } from 'node:crypto';
import { spawn } from 'node:child_process';

const ROOT = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '..');
const SOURCE = path.resolve(ROOT, '../../..');
const OUT = path.join(ROOT, 'data/locations');
const ENGINE = path.join(SOURCE, 'scummvm/engines/neverhood');
const BINDING = '974ab9a3f8f9411a21306ad4fe7742467eb510025274a9a2c5ec28c906990548';
const DAT_SHA = 'b86cb788237ace2988f7a8b7b02fddd213f29e2cac4e19764e6e3b29342894c6';
const POLICY = 'locations-390-v1';
const EXPECTED = { navigation: 312, cinematic: 42, finale: 5, 'story-recordings': 21, 'cannon-actions': 10 };
const LEGACY = { '008a0861': 'courtyard-approach', '020c1001': 'mushroom-approach' };
const EXCLUDED = new Set(['04581081', '10982841']);
const dryRun = process.argv.includes('--dry-run');
assert(process.argv.slice(2).every(a => a === '--dry-run'), 'Only --dry-run is accepted');
const hex = n => n.toString(16).padStart(8, '0');
const sha = bytes => createHash('sha256').update(bytes).digest('hex');
const json = async p => JSON.parse(await fs.readFile(p, 'utf8'));
const exists = async p => fs.lstat(p).then(() => true, e => { if (e.code === 'ENOENT') return false; throw e; });
const relative = p => path.relative(OUT, p).split(path.sep).join('/');
const started = Date.now();

async function digest(p) {
  const h = createHash('sha256');
  for await (const chunk of createReadStream(p)) h.update(chunk);
  return h.digest('hex');
}

async function run(command, args) {
  return new Promise((resolve, reject) => {
    const child = spawn(command, args, { stdio: ['ignore', 'pipe', 'pipe'] });
    let stdout = '', stderr = '';
    child.stdout.on('data', b => { stdout += b; });
    child.stderr.on('data', b => { stderr += b; });
    child.on('error', reject);
    child.on('close', code => code === 0 ? resolve(stdout) : reject(new Error(`${command} exited ${code}: ${stderr}\n${args.join(' ')}`)));
  });
}

// link() publishes a complete same-filesystem temporary file without replacing anything.
async function atomic(target, build) {
  const temporary = `${target}.export-${randomUUID()}.tmp`;
  try {
    await build(temporary);
    const fd = await fs.open(temporary, 'r');
    try { await fd.sync(); } finally { await fd.close(); }
    await fs.link(temporary, target);
  } finally {
    await fs.unlink(temporary).catch(e => { if (e.code !== 'ENOENT') throw e; });
  }
}

async function immutableJson(target, value) {
  if (await exists(target)) {
    assert.deepEqual(await json(target), value, `Refusing to replace different manifest: ${target}`);
  } else {
    await atomic(target, p => fs.writeFile(p, JSON.stringify(value, null, 2) + '\n', { flag: 'wx' }));
  }
}

async function classify() {
  const candidatePath = path.join(SOURCE, 'private-research/inputs/video-candidates.json');
  const catalog = await json(candidatePath);
  assert.equal(catalog.sourceBinding, BINDING);
  assert.equal(catalog.uniqueVideos, 550);
  assert.equal(catalog.videoResources, 551);
  assert.equal(catalog.videos.length, 550);
  const byHash = new Map();
  for (const v of catalog.videos) {
    assert.equal(v.id, v.sourceSHA256);
    for (const id of v.resourceIds) {
      const h = id.split(':').at(-1);
      assert(!byHash.has(h), `Ambiguous resource hash ${h}`);
      byHash.set(h, v);
    }
  }
  const references = new Map();
  const inputs = [];
  const texts = new Map();
  async function sourceText(rel) {
    if (!texts.has(rel)) {
      const text = await fs.readFile(path.join(ENGINE, rel), 'utf8');
      texts.set(rel, text);
      inputs.push({ path: `scummvm/engines/neverhood/${rel}`, sha256: sha(text) });
    }
    return texts.get(rel);
  }
  function add(h, category, origin) {
    if (h === '00000000' || EXCLUDED.has(h)) return;
    assert(byHash.has(h), `Missing video ${h}`);
    const old = references.get(h);
    assert(!old || old.category === category, `Conflicting classification ${h}`);
    if (!old) references.set(h, { category, origins: [] });
    references.get(h).origins.push(origin);
  }
  function array(text, name) {
    const matches = [...text.matchAll(new RegExp(`${name}\\[\\]\\s*=\\s*\\{([^}]+)`, 'g'))];
    assert.equal(matches.length, 1, `Expected one array ${name}`);
    return [...matches[0][1].matchAll(/0x([0-9A-Fa-f]+)/g)].map(m => hex(parseInt(m[1], 16)));
  }
  const modules = (await fs.readdir(path.join(ENGINE, 'modules'))).filter(f => /^module\d+\.cpp$/.test(f)).sort();
  const navCalls = new Map();
  let literalCount = 0, dynamicCount = 0, listCount = 0;
  for (const name of modules) {
    const rel = `modules/${name}`, text = await sourceText(rel);
    for (const m of text.matchAll(/createNavigationScene\((.*?), which/g)) {
      const ids = [...m[1].matchAll(/0x([0-9A-Fa-f]+)/g)];
      assert(ids.length > 0, `Unexpected navigation expression: ${m[0]}`);
      for (const id of ids) {
        const h = hex(parseInt(id[1], 16));
        if (!navCalls.has(h)) navCalls.set(h, []);
        navCalls.get(h).push({ path: `scummvm/engines/neverhood/${rel}`, line: text.slice(0, m.index).split('\n').length, expression: m[1] });
      }
    }
    for (const m of text.matchAll(/createSmackerScene\(([^\n]+)/g)) {
      const origin = { path: `scummvm/engines/neverhood/${rel}`, line: text.slice(0, m.index).split('\n').length, call: m[0] };
      const literal = m[1].match(/^0x([0-9A-Fa-f]+),/);
      if (literal) { add(hex(parseInt(literal[1], 16)), 'cinematic', origin); literalCount++; }
      else if (m[1].startsWith('getGlobalVar(V_CANNON_SMACKER_NAME),')) {
        assert.equal(name, 'module3000.cpp'); dynamicCount++;
        for (const h of array(text, 'kScene3009CannonActionVideos')) add(h, 'cannon-actions', { ...origin, table: 'kScene3009CannonActionVideos', variable: 'V_CANNON_SMACKER_NAME' });
      } else {
        const list = m[1].match(/^(kSmackerFileHashList0[67]),/);
        assert(list && name === 'module1100.cpp', `Unexpected SmackerScene expression ${m[0]}`);
        listCount++;
        for (const h of array(text, list[1])) add(h, 'cinematic', { ...origin, table: list[1] });
      }
    }
  }
  assert.equal(literalCount, 38); assert.equal(listCount, 2); assert.equal(dynamicCount, 1);
  const datPath = path.join(SOURCE, 'web/public/runtime/neverhood.dat');
  const b = await fs.readFile(datPath);
  assert.equal(sha(b), DAT_SHA, 'Navigation data changed');
  assert.equal(b.readUInt32LE(0), 0x11223344); assert.equal(b.readUInt32LE(4), 0);
  let p = 8;
  const u = () => { const n = b.readUInt32LE(p); p += 4; return n; };
  const skip = n => { p += n; assert(p <= b.length); };
  for (const type of ['messages', 'rects', 'hits']) {
    const count = u();
    for (let i = 0; i < count; i++) {
      u(); const size = u();
      for (let j = 0; j < size; j++) {
        if (type === 'messages') skip(6);
        if (type === 'hits') skip(10);
        if (type === 'rects') { skip(8); skip(u() * 12); }
      }
    }
  }
  const navigationLists = u(), seen = new Set(); let navigationItems = 0;
  assert.equal(navigationLists, 51); assert.equal(navCalls.size, 51);
  for (let i = 0; i < navigationLists; i++) {
    const listId = hex(u()), count = u();
    assert(navCalls.has(listId)); assert(!seen.has(listId)); seen.add(listId);
    for (let index = 0; index < count; index++) {
      const hashes = [u(), u(), u(), u()].map(hex);
      const interactive = b[p++], middleFlag = b[p++]; u(); navigationItems++;
      assert.equal(interactive, 1);
      for (let field = 1; field < 4; field++) {
        if (field === 3 && middleFlag) continue;
        add(hashes[field], 'navigation', {
          path: 'web/public/runtime/neverhood.dat', listId, index,
          field: ['fileHash', 'leftSmackerFileHash', 'rightSmackerFileHash', 'middleSmackerFileHash'][field],
          middleFlag, calls: navCalls.get(listId),
        });
      }
    }
  }
  assert.equal(navigationItems, 145);
  const finale = await sourceText('modules/module1300.cpp');
  const initial = [...finale.matchAll(/new SmackerPlayer\(_vm, this, 0x([0-9A-Fa-f]+)/g)];
  assert.equal(initial.length, 1);
  add(hex(parseInt(initial[0][1], 16)), 'finale', { path: 'scummvm/engines/neverhood/modules/module1300.cpp', scene: 'Scene1317', role: 'initial' });
  const assignments = [...finale.matchAll(/_smackerFileHash = 0x([0-9A-Fa-f]+)/g)];
  assert.equal(assignments.length, 5);
  for (const m of assignments) add(hex(parseInt(m[1], 16)), 'finale', { path: 'scummvm/engines/neverhood/modules/module1300.cpp', scene: 'Scene1317', line: finale.slice(0, m.index).split('\n').length });
  const disk = await sourceText('diskplayerscene.cpp');
  const recordings = array(disk, 'kDiskplayerSmackerFileHashes'); assert.equal(recordings.length, 21);
  for (const [index, h] of recordings.entries()) add(h, 'story-recordings', { path: 'scummvm/engines/neverhood/diskplayerscene.cpp', table: 'kDiskplayerSmackerFileHashes', index, call: 'DiskplayerScene::playDisk' });
  const selected = new Map();
  for (const [h, evidence] of references) {
    const v = byHash.get(h);
    assert(!selected.has(v.id), `Unexpected selected SHA alias ${h}`);
    selected.set(v.id, { source: v, hash: h, ...evidence });
  }
  const videos = [...selected.values()].sort((a, b) => a.category.localeCompare(b.category) || a.hash.localeCompare(b.hash));
  assert.equal(videos.length, 390);
  const counts = {};
  for (const v of videos) counts[v.category] = (counts[v.category] || 0) + 1;
  assert.deepEqual(counts, Object.fromEntries(Object.entries(EXPECTED).sort(([a], [b]) => a.localeCompare(b))));
  assert.equal(videos.reduce((n, v) => n + v.source.frameCount, 0), 41884);
  inputs.push({ path: 'web/public/runtime/neverhood.dat', sha256: DAT_SHA });
  inputs.push({ path: 'private-research/inputs/video-candidates.json', sha256: await digest(candidatePath) });
  const indexPath = path.join(SOURCE, 'private-assets/index.jsonl');
  const rows = (await fs.readFile(indexPath, 'utf8')).trim().split('\n').map(JSON.parse);
  assert.equal(rows.find(r => r.table === 'catalogmeta' && r.key === 'source-binding').value, BINDING);
  const resources = new Map(rows.filter(r => r.table === 'resources').map(r => [r.id, r]));
  const aliases = new Map(rows.filter(r => r.table === 'aliases').map(r => [r.requested_id, r]));
  for (const { source: v } of videos) for (const id of v.resourceIds) {
    const alias = aliases.get(id); assert.equal(alias.status, 'resolved');
    assert.equal(resources.get(alias.resolved_id).payload_blob, v.sourceSHA256);
  }
  inputs.push({ path: 'private-assets/index.jsonl', sha256: await digest(indexPath) });
  return { videos, inputs: inputs.sort((a, b) => a.path.localeCompare(b.path)), counts };
}

async function probe(file) {
  return JSON.parse(await run('ffprobe', ['-v', 'error', '-threads', '2', '-count_frames', '-show_streams', '-show_format', '-of', 'json', file]));
}

function rate(s) { const [a, b] = s.split('/').map(Number); assert(a > 0 && b > 0); return a / b; }
function validateVideo(probed, v, kind) {
  const streams = probed.streams.filter(s => s.codec_type === 'video'); assert.equal(streams.length, 1);
  const s = streams[0], fps = v.frameRate.numerator / v.frameRate.denominator;
  assert.equal(Number(s.nb_read_frames), v.frameCount, `${kind}: frame count ${v.requestedHash}`);
  assert.equal(s.width, v.probedWidth, `${kind}: width`); assert.equal(s.height, v.probedHeight, `${kind}: height`);
  // Matroska's nanosecond DefaultDuration can approximate a rational frame rate.
  assert(Math.abs(rate(s.r_frame_rate) / fps - 1) < 0.00001, `${kind}: unexpected FPS ${s.r_frame_rate}`);
  const duration = Number(s.duration ?? s.tags?.DURATION?.split(':').reduce((n, part) => n * 60 + Number(part), 0));
  if (Number.isFinite(duration)) assert(Math.abs(duration - v.durationSeconds) < 0.003, `${kind}: video duration ${duration}`);
  if (kind === 'ffv1') assert.equal(s.codec_name, 'ffv1');
  if (kind === 'mp4') { assert.equal(s.codec_name, 'h264'); assert.equal(s.pix_fmt, 'yuv420p'); }
  return s;
}

function audio(probed) { return probed.streams.filter(s => s.codec_type === 'audio'); }
function compact(s) {
  return Object.fromEntries(['index', 'codec_type', 'codec_name', 'pix_fmt', 'width', 'height', 'r_frame_rate', 'avg_frame_rate', 'time_base', 'nb_read_frames', 'duration', 'sample_fmt', 'sample_rate', 'channels', 'channel_layout', 'start_time'].filter(k => s[k] !== undefined).map(k => [k, s[k]]));
}

async function mediaHash(file, audioIndex = null) {
  const args = ['-v', 'error', '-nostdin', '-threads', '2', '-i', file, '-map', audioIndex === null ? '0:v:0' : `0:a:${audioIndex}`, '-threads', '2'];
  if (audioIndex === null) args.push('-an', '-c:v', 'rawvideo', '-pix_fmt', 'rgb24', '-fps_mode', 'passthrough');
  else args.push('-vn', '-c:a', 'pcm_s16le');
  args.push('-f', 'hash', '-hash', 'sha256', 'pipe:1');
  const result = (await run('ffmpeg', args)).trim();
  assert(/^SHA256=[a-f0-9]{64}$/.test(result)); return result.slice(7);
}

async function protectedFiles(directory) {
  const result = [];
  async function walk(dir) {
    for (const entry of (await fs.readdir(dir, { withFileTypes: true })).sort((a, b) => a.name.localeCompare(b.name))) {
      const p = path.join(dir, entry.name);
      if (dir === directory && ['original.smk', 'export-manifest.json'].includes(entry.name)) continue;
      if (entry.isDirectory()) await walk(p);
      else {
        assert(entry.isFile(), `Refusing symlink or special file ${p}`);
        const stat = await fs.stat(p, { bigint: true });
        result.push({ path: path.relative(directory, p), bytes: Number(stat.size), mtimeNs: String(stat.mtimeNs), sha256: await digest(p) });
      }
    }
  }
  await walk(directory); return result;
}

async function exportOne(item) {
  const { source: v, hash, category, origins } = item;
  const legacy = Boolean(LEGACY[hash]);
  const directory = path.join(OUT, LEGACY[hash] ?? category, hash);
  if (legacy) assert(await exists(path.join(directory, 'manifest.json')));
  const protectedBefore = legacy ? await protectedFiles(directory) : [];
  const metadataPath = path.join(directory, legacy ? 'export-manifest.json' : 'manifest.json');
  const previous = await exists(metadataPath) ? await json(metadataPath) : null;
  if (previous) {
    assert.equal(previous.policy, POLICY); assert.equal(previous.source.sha256, v.sourceSHA256);
    assert.equal(previous.category, category);
  }
  const original = path.join(SOURCE, 'private-assets', v.relativeAssetPath);
  assert(original.startsWith(path.join(SOURCE, 'private-assets/blobs/')));
  assert.equal(await digest(original), v.sourceSHA256, `Source checksum ${hash}`);
  const header = await fs.open(original, 'r'); const bytes = Buffer.alloc(104);
  try { assert.equal((await header.read(bytes, 0, 104, 0)).bytesRead, 104); } finally { await header.close(); }
  assert.equal(bytes.subarray(0, 4).toString(), v.codec);
  assert.equal(bytes.readUInt32LE(4), v.storedWidth); assert.equal(bytes.readUInt32LE(8), v.storedHeight);
  assert.equal(bytes.readUInt32LE(12), v.frameCount); assert.equal(bytes.readUInt32LE(20), v.sourceFlags);
  assert.equal(v.sourceFlags, 0, `Unsupported Smacker display/ring flags ${hash}`);
  assert.equal(v.ringFrame, false);
  assert.equal(v.decodedWidth, v.probedWidth); assert.equal(v.decodedHeight, v.probedHeight);
  const sourceProbe = await probe(original); validateVideo(sourceProbe, v, 'smacker');
  const sourceAudio = audio(sourceProbe);
  for (const s of sourceAudio) assert(['u8', 'u8p', 's16', 's16p'].includes(s.sample_fmt), `Unexpected source audio precision ${s.sample_fmt}`);
  const disk = await fs.statfs(OUT); assert(disk.bavail * disk.bsize > 512 * 1024 ** 2, 'Less than 512 MiB free');
  await fs.mkdir(directory, { recursive: true });
  const smk = path.join(directory, 'original.smk');
  if (!await exists(smk)) await atomic(smk, p => fs.copyFile(original, p, fs.constants.COPYFILE_EXCL));
  assert.equal(await digest(smk), v.sourceSHA256, `Copied original ${hash}`);
  const copyProbe = await probe(smk); validateVideo(copyProbe, v, 'smacker');
  assert.equal(audio(copyProbe).length, sourceAudio.length);
  const outputs = [];
  for (const [name, kind, codec] of [
    ['original.ffv1.mkv', 'ffv1', ['-c:v', 'ffv1', '-level', '3', '-pix_fmt', 'bgr0', '-c:a', 'pcm_s16le', '-f', 'matroska']],
    ['preview.mp4', 'mp4', ['-c:v', 'libx264', '-crf', '18', '-pix_fmt', 'yuv420p', '-c:a', 'aac', '-b:a', '192k', '-movflags', '+faststart', '-f', 'mp4']],
  ]) {
    const target = path.join(directory, name);
    if (!await exists(target)) {
      assert(!legacy, `Missing protected legacy output ${target}`);
      await atomic(target, async p => {
        await run('ffmpeg', ['-v', 'error', '-xerror', '-nostdin', '-n', '-threads', '2', '-i', smk, '-map', '0:v:0', '-map', '0:a?', '-map_metadata', '-1', '-filter_threads', '2', '-threads', '2', ...codec, '-fps_mode', 'passthrough', p]);
        const check = await probe(p); validateVideo(check, v, kind);
        assert.equal(audio(check).length, sourceAudio.length, `${kind}: missing audio`);
      });
    }
    const checked = await probe(target); validateVideo(checked, v, kind);
    const targetAudio = audio(checked);
    if (legacy) assert.equal(targetAudio.length, 0, 'Legacy research copies should have no audio');
    else {
      assert.equal(targetAudio.length, sourceAudio.length, `${hash}: audio count`);
      for (let i = 0; i < sourceAudio.length; i++) {
        assert.equal(targetAudio[i].codec_name, kind === 'ffv1' ? 'pcm_s16le' : 'aac');
        assert.equal(targetAudio[i].sample_rate, sourceAudio[i].sample_rate);
        assert.equal(targetAudio[i].channels, sourceAudio[i].channels);
      }
    }
    const checksum = await digest(target);
    if (previous) assert.equal(previous.outputs.find(o => o.path === name).sha256, checksum, `Changed completed output ${target}`);
    if (legacy) {
      const old = await json(path.join(directory, 'manifest.json'));
      assert.equal(old.source.sourceSHA256, v.sourceSHA256);
      assert.equal(old.outputs.find(o => o.file === name).sha256, checksum);
    }
    outputs.push({ path: name, sha256: checksum, bytes: (await fs.stat(target)).size, streams: checked.streams.map(compact), containerDurationSeconds: Number(checked.format.duration), preservedLegacy: legacy });
  }
  const sourceRGB = await mediaHash(smk);
  const ffv1RGB = await mediaHash(path.join(directory, 'original.ffv1.mkv'));
  assert.equal(ffv1RGB, sourceRGB, `${hash}: lossless RGB mismatch`);
  const pcmVerification = [];
  if (!legacy) for (let i = 0; i < sourceAudio.length; i++) {
    const sourcePCM = await mediaHash(smk, i);
    const ffv1PCM = await mediaHash(path.join(directory, 'original.ffv1.mkv'), i);
    assert.equal(ffv1PCM, sourcePCM, `${hash}: lossless PCM mismatch ${i}`);
    pcmVerification.push({ audioIndex: i, pcmS16LESHA256: sourcePCM });
  }
  if (legacy) assert.deepEqual(await protectedFiles(directory), protectedBefore, `Protected files changed during export ${hash}`);
  const manifest = {
    version: 1, private: true, policy: POLICY, sourceBinding: BINDING, category,
    engineLocation: null, categoryMeaning: 'Technical playback role; not an established world location or visual content annotation.',
    categoryProvenance: origins,
    source: {
      sha256: v.sourceSHA256, bytes: v.sourceBytes, resourceHashes: v.resourceIds.map(id => id.split(':').at(-1)), resourceIds: v.resourceIds,
      selectedResourceHash: hash, originalPath: path.relative(directory, original),
      frameCount: v.frameCount, fps: v.frameRate, durationSeconds: v.durationSeconds,
      storedWidth: v.storedWidth, storedHeight: v.storedHeight, decodedWidth: v.decodedWidth, decodedHeight: v.decodedHeight,
      smackerFlags: v.sourceFlags, ringFrame: v.ringFrame, streams: sourceProbe.streams.map(compact),
    },
    original: { path: 'original.smk', sha256: v.sourceSHA256, bytes: (await fs.stat(smk)).size, streams: copyProbe.streams.map(compact) },
    outputs,
    audio: {
      sourceTracks: sourceAudio.length,
      policy: legacy ? 'Existing FFV1 and MP4 are unchanged silent research copies. Exact original.smk retains any source audio.' : 'All source audio tracks mapped in source order; PCM s16le in FFV1 and AAC 192k in MP4; original.smk is bit-exact.',
      ffv1Tracks: audio({ streams: outputs[0].streams }).length,
      mp4Tracks: audio({ streams: outputs[1].streams }).length,
    },
    validation: { ffprobeCountFrames: true, dimensionsMatch: true, fpsRelativeTolerance: 0.00001, videoDurationToleranceSeconds: 0.003, losslessRGBSHA256: sourceRGB, losslessPCM: pcmVerification },
    transforms: { resize: false, interpolation: false, frameRateConversion: false, ffv1PixelFormat: legacy ? 'preserved existing' : 'bgr0', previewPixelFormat: 'yuv420p', previewCRF: 18 },
    preservedFiles: protectedBefore,
  };
  await immutableJson(metadataPath, manifest);
  return { directory: relative(directory), manifest: relative(metadataPath), manifestSHA256: await digest(metadataPath), ...manifest };
}

async function main() {
  const selection = await classify();
  const bytes = selection.videos.reduce((n, v) => n + v.source.sourceBytes, 0);
  const frames = selection.videos.reduce((n, v) => n + v.source.frameCount, 0);
  const duration = selection.videos.reduce((n, v) => n + v.source.durationSeconds, 0);
  const disk = await fs.statfs(OUT), free = disk.bavail * disk.bsize;
  const reserve = selection.videos.reduce((n, v) => n + v.source.frameCount * v.source.probedWidth * v.source.probedHeight * 4, 0) + bytes * 3 + 2 * 1024 ** 3;
  assert(free > reserve, `Insufficient space: free ${free}, conservative reserve ${reserve}`);
  console.log(JSON.stringify({ policy: POLICY, selected: selection.videos.length, counts: selection.counts, frames, durationSeconds: duration, sourceBytes: bytes, freeBytes: free, reserveBytes: reserve, dryRun }));
  if (dryRun) return;
  const results = new Array(selection.videos.length); let next = 0, completed = 0, failure;
  async function worker() {
    while (!failure && next < selection.videos.length) {
      const i = next++;
      try {
        results[i] = await exportOne(selection.videos[i]);
        completed++;
        if (completed % 10 === 0 || completed === selection.videos.length) console.log(`Validated ${completed}/390: ${results[i].directory}`);
      } catch (error) { failure ??= error; }
    }
  }
  await Promise.all([worker(), worker()]);
  if (failure) throw failure;
  assert.equal(results.length, 390); assert(results.every(Boolean));
  const outputBytes = results.reduce((n, r) => n + r.original.bytes + r.outputs.reduce((a, o) => a + o.bytes, 0), 0);
  const versions = {};
  for (const tool of ['ffmpeg', 'ffprobe']) versions[tool] = (await run(tool, ['-version'])).split('\n')[0];
  const manifest = {
    version: 1, private: true, policy: POLICY, sourceBinding: BINDING,
    sourceRoot: path.relative(OUT, SOURCE), groupsAreLocations: false,
    selection: { counts: selection.counts, uniqueVideos: 390, totalFrames: frames, durationSeconds: Number(duration.toFixed(8)), sourceBytes: bytes, mediaBytes: outputBytes, excludedHashes: [...EXCLUDED].sort() },
    inputProvenance: selection.inputs, versions,
    audio: { sourceTracks: results.reduce((n, r) => n + r.audio.sourceTracks, 0), ffv1Tracks: results.reduce((n, r) => n + r.audio.ffv1Tracks, 0), mp4Tracks: results.reduce((n, r) => n + r.audio.mp4Tracks, 0), preservedLegacyVideos: 2 },
    videos: results,
  };
  await immutableJson(path.join(OUT, 'manifest.json'), manifest);
  console.log(JSON.stringify({ complete: true, ...manifest.selection, audio: manifest.audio, elapsedSeconds: (Date.now() - started) / 1000, manifest: path.join(OUT, 'manifest.json'), manifestSHA256: await digest(path.join(OUT, 'manifest.json')) }));
}

main().catch(e => { console.error(e.stack); process.exitCode = 1; });

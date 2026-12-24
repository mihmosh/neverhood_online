import { createHash } from 'node:crypto';
import { mkdir, readFile, stat, writeFile } from 'node:fs/promises';
import { dirname, resolve } from 'node:path';
import { fileURLToPath } from 'node:url';
import { setTimeout as delay } from 'node:timers/promises';

const base = resolve(dirname(fileURLToPath(import.meta.url)), '../data/seedvr2-probe-v1');
const token = process.env.REPLICATE_API_TOKEN;
if (!token) throw new Error('REPLICATE_API_TOKEN is missing; supply the ignored local .env with node --env-file.');
const redact = text => String(text).replaceAll(token, '[REDACTED]').replace(/r8_[A-Za-z0-9_-]+/g, '[REDACTED]');
const sha = bytes => createHash('sha256').update(bytes).digest('hex');
const save = (path, value) => writeFile(path, JSON.stringify(value, null, 2) + '\n', { mode: 0o600 });
const readJSON = async path => JSON.parse(await readFile(path, 'utf8'));
const terminal = new Set(['succeeded', 'failed', 'canceled']);

async function api(path, options = {}) {
  if (!/^[a-zA-Z0-9_/?=&.-]+$/.test(path)) throw new Error('Unsafe API path');
  const response = await fetch(`https://api.replicate.com/v1/${path}`, {
    ...options, redirect: 'error', signal: AbortSignal.timeout(75000),
    headers: { Authorization: `Bearer ${token}`, 'Content-Type': 'application/json', ...options.headers },
  });
  const text = await response.text();
  if (!response.ok) throw new Error(`Replicate HTTP ${response.status}: ${redact(text).slice(0, 1200)}`);
  return JSON.parse(text);
}

async function inspect() {
  const model = await api('models/zsxkib/seedvr2');
  const version = model.latest_version;
  if (!version?.id || !version.openapi_schema) throw new Error('No usable model version');
  const metadata = { model: 'zsxkib/seedvr2', version: version.id, createdAt: new Date().toISOString(),
    inputSchema: version.openapi_schema.components.schemas.Input };
  await mkdir(resolve(base, 'runs'), { recursive: true, mode: 0o700 });
  const path = resolve(base, 'runs/model.json');
  let previous;
  try { previous = await readJSON(path); } catch (error) { if (error.code !== 'ENOENT') throw error; }
  if (previous && previous.version !== metadata.version) throw new Error('Pinned model changed; create a new experiment instead of mixing versions.');
  await save(path, metadata);
  console.log(JSON.stringify({ authenticated: true, model: metadata.model, version: metadata.version, inputs: Object.keys(metadata.inputSchema.properties) }, null, 2));
  return metadata;
}

async function downloadOutput(value, destination) {
  let url = new URL(value);
  for (let redirects = 0; redirects < 4; redirects++) {
    if (url.protocol !== 'https:' || !(url.hostname === 'replicate.delivery' || url.hostname.endsWith('.replicate.delivery'))) throw new Error('Unexpected output host');
    const response = await fetch(url, { headers: { Authorization: `Bearer ${token}` }, redirect: 'manual', signal: AbortSignal.timeout(120000) });
    if ([301, 302, 303, 307, 308].includes(response.status)) { url = new URL(response.headers.get('location'), url); continue; }
    if (!response.ok) throw new Error(`Output download HTTP ${response.status}`);
    const limit = 128 * 1024 ** 2;
    if (Number(response.headers.get('content-length')) > limit) throw new Error('Output exceeds download budget');
    const chunks = []; let length = 0;
    for await (const chunk of response.body) { length += chunk.length; if (length > limit) throw new Error('Output exceeds download budget'); chunks.push(chunk); }
    const bytes = Buffer.concat(chunks);
    await writeFile(destination, bytes, { mode: 0o600 });
    return { file: destination, bytes: bytes.length, sha256: sha(bytes) };
  }
  throw new Error('Too many output redirects');
}

async function run() {
  const model = await inspect();
  const inputPath = resolve(base, 'input/input.mp4'), media = await readFile(inputPath);
  const sourceMetadata = await readJSON(resolve(base, 'input/source-metadata.json'));
  if (!Number.isSafeInteger(sourceMetadata.fps) || sourceMetadata.fps < 1 || sourceMetadata.fps > 120) throw new Error('Invalid source FPS');
  if (media.length > 4 * 1024 ** 2) throw new Error('Probe input exceeds the 4 MiB data-URL budget');
  const configs = [
    { name: 'A-3b', model_variant: '3b', apply_color_fix: false },
    { name: 'B-7b', model_variant: '7b', apply_color_fix: false },
    { name: 'C-3b-colorfix', model_variant: '3b', apply_color_fix: true },
  ];
  const common = { seed: 314159, sample_steps: 1, cfg_scale: 1, sp_size: 1, fps: sourceMetadata.fps };
  const summary = { private: true, model: model.model, version: model.version, input: { file: inputPath, bytes: media.length, sha256: sha(media) },
    budget: { maximumPredictions: 3, cancelAfter: '3m', automaticFailedRetries: false }, common, results: [] };
  for (const config of configs) {
    const { name, ...settings } = config, directory = resolve(base, 'runs', name);
    await mkdir(directory, { recursive: true, mode: 0o700 });
    const request = { version: model.version, input: { ...common, ...settings, media: `data:video/mp4;base64,${media.toString('base64')}` } };
    const requestDigest = sha(JSON.stringify(request));
    let prediction;
    try { prediction = await readJSON(resolve(directory, 'prediction.json')); }
    catch (error) { if (error.code !== 'ENOENT') throw error; }
    const intentFile = resolve(directory, 'request.json');
    if (!prediction) {
      try {
        await stat(intentFile);
        throw new Error(`Previous creation intent for ${name} has no recorded ID. Inspect Replicate before retrying to avoid duplicate charges.`);
      } catch (error) { if (error.code !== 'ENOENT') throw error; }
      await save(intentFile, { requestDigest, settings: { ...common, ...settings }, inputSHA256: summary.input.sha256, version: model.version, attemptedAt: new Date().toISOString() });
      console.log(`${name}: creating one prediction (cancel-after 3 minutes)`);
      prediction = await api('predictions', { method: 'POST', headers: { Prefer: 'wait=60', 'Cancel-After': '3m' }, body: JSON.stringify(request) });
      await save(resolve(directory, 'prediction.json'), prediction);
    } else {
      const intent = await readJSON(intentFile);
      if (intent.requestDigest !== requestDigest) throw new Error('Existing prediction belongs to different settings/input');
    }
    const deadline = Date.now() + 210000;
    while (!terminal.has(prediction.status)) {
      if (Date.now() > deadline) {
        await api(`predictions/${prediction.id}/cancel`, { method: 'POST' });
        throw new Error(`Canceled ${name} after bounded wait`);
      }
      await delay(4000);
      prediction = await api(`predictions/${prediction.id}`);
      await save(resolve(directory, 'prediction.json'), prediction);
    }
    const record = { name, id: prediction.id, status: prediction.status, settings: { ...common, ...settings }, metrics: prediction.metrics,
      web: prediction.urls?.web, error: prediction.error };
    if (prediction.status === 'succeeded') {
      const output = typeof prediction.output === 'string' ? prediction.output : Array.isArray(prediction.output) ? prediction.output[0] : null;
      if (!output) throw new Error('Unexpected output schema');
      record.output = await downloadOutput(output, resolve(directory, 'output.mp4'));
    }
    summary.results.push(record);
    await save(resolve(base, 'runs/summary.json'), summary);
    console.log(`${name}: ${prediction.status}; GPU seconds ${prediction.metrics?.predict_time ?? 'unreported'}; ${prediction.id}`);
  }
  console.log(JSON.stringify(summary, null, 2));
}

async function runPapina() {
  const model = await api('models/papina/seedvr2');
  const version = model.latest_version;
  if (!version?.id) throw new Error('No published papina version');
  const source = await readJSON(resolve(base, 'input/source-metadata.json'));
  const media = await readFile(resolve(base, 'input/input.mp4'));
  const settings = { model_variant: '7b', seed: 314159, sample_steps: 1, cfg_scale: 1, sp_size: 1,
    fps: source.fps, apply_color_fix: false, resolution: 720, max_resolution: 1280 };
  const properties = version.openapi_schema?.components.schemas.Input.properties;
  if (!properties || !Object.keys(settings).every(key => properties[key]) || !properties.media) throw new Error('Papina input schema does not support the intended comparison');
  const directory = resolve(base, 'runs/D-papina-7b');
  await mkdir(directory, { recursive: true, mode: 0o700 });
  const request = { version: version.id, input: { ...settings, media: `data:video/mp4;base64,${media.toString('base64')}` } };
  const digest = sha(JSON.stringify(request)), intentFile = resolve(directory, 'request.json');
  let prediction;
  try { prediction = await readJSON(resolve(directory, 'prediction.json')); }
  catch (error) { if (error.code !== 'ENOENT') throw error; }
  if (!prediction) {
    try { await stat(intentFile); throw new Error('Previous papina creation intent exists without an ID; inspect account before retrying.'); }
    catch (error) { if (error.code !== 'ENOENT') throw error; }
    await save(intentFile, { requestDigest: digest, model: 'papina/seedvr2', version: version.id, settings,
      inputSHA256: sha(media), attemptedAt: new Date().toISOString() });
    console.log(JSON.stringify({ model: 'papina/seedvr2', version: version.id, settings, maximumNewPredictions: 1, cancelAfter: '3m' }, null, 2));
    prediction = await api('predictions', { method: 'POST', headers: { Prefer: 'wait=60', 'Cancel-After': '3m' }, body: JSON.stringify(request) });
    await save(resolve(directory, 'prediction.json'), prediction);
  } else if ((await readJSON(intentFile)).requestDigest !== digest) throw new Error('Existing papina job has a different input/version');
  const deadline = Date.now() + 210000;
  while (!terminal.has(prediction.status)) {
    if (Date.now() > deadline) { await api(`predictions/${prediction.id}/cancel`, { method: 'POST' }); throw new Error('Papina job canceled after bounded wait'); }
    await delay(4000);
    prediction = await api(`predictions/${prediction.id}`);
    await save(resolve(directory, 'prediction.json'), prediction);
  }
  const record = { name: 'D-papina-7b', model: 'papina/seedvr2', version: version.id, settings, inputSHA256: sha(media),
    id: prediction.id, status: prediction.status, metrics: prediction.metrics, web: prediction.urls?.web, error: prediction.error };
  if (prediction.status === 'succeeded') {
    const output = typeof prediction.output === 'string' ? prediction.output : Array.isArray(prediction.output) ? prediction.output[0] : null;
    if (!output) throw new Error('Unexpected papina output');
    record.output = await downloadOutput(output, resolve(directory, 'output.mp4'));
  }
  await save(resolve(directory, 'result.json'), record);
  console.log(JSON.stringify(record, null, 2));
  if (record.status !== 'succeeded') process.exitCode = 2;
}

const mode = process.argv[2] || 'inspect';
(mode === 'inspect' ? inspect() : mode === 'run' ? run() : mode === 'papina' ? runPapina() : Promise.reject(new Error('Usage: node --env-file=... seedvr2_replicate_probe.mjs inspect|run|papina')))
  .catch(error => { console.error(redact(error.message)); process.exitCode = 1; });

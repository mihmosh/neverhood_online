#!/usr/bin/env node
import fs from 'node:fs';
import path from 'node:path';
import { fileURLToPath } from 'node:url';
import { createHash } from 'node:crypto';
import { DatabaseSync } from 'node:sqlite';

const research = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '..');
const repo = path.resolve(research, '../../..');
const root = path.join(repo, 'private-assets');
const output = path.join(research, 'data', 'room-backgrounds');
const engine = path.join(repo, 'scummvm', 'engines', 'neverhood');
const sha = bytes => createHash('sha256').update(bytes).digest('hex');
const hex = value => value.toString(16).padStart(8, '0');
const escape = text => String(text).replace(/[&<>"']/g, c => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' })[c]);
const references = new Map();

function scan(directory) {
  for (const entry of fs.readdirSync(directory, { withFileTypes: true })) {
    const file = path.join(directory, entry.name);
    if (entry.isDirectory()) scan(file);
    else if (/\.(cpp|h)$/.test(entry.name)) {
      const lines = fs.readFileSync(file, 'utf8').split('\n');
      for (const [index, text] of lines.entries()) {
        for (const match of text.matchAll(/\b0x([\da-f]{8})\b/gi)) {
          const hash = match[1].toLowerCase();
          const refs = references.get(hash) ?? [];
          refs.push({ file: path.relative(engine, file), line: index + 1, text: text.trim(),
            directBackground: /setBackground\(\s*0x/i.test(text) });
          references.set(hash, refs);
        }
      }
    }
  }
}

scan(engine);
for (const directory of [output, path.join(output, 'inputs')]) {
  if (fs.existsSync(directory) && fs.lstatSync(directory).isSymbolicLink()) throw new Error('Symlink output forbidden');
  fs.mkdirSync(directory, { recursive: true, mode: 0o700 });
}
const db = new DatabaseSync(path.join(root, 'catalog.sqlite'), { readOnly: true });
try {
  const blob = digest => {
    const row = db.prepare('SELECT path,size FROM blobs WHERE sha256=?').get(digest);
    if (!row) throw new Error(`Missing blob ${digest}`);
    const file = path.resolve(root, row.path);
    if (!file.startsWith(root + path.sep)) throw new Error('Unsafe blob path');
    const bytes = fs.readFileSync(file);
    if (bytes.length !== row.size || sha(bytes) !== digest) throw new Error(`Corrupt blob ${digest}`);
    return bytes;
  };
  const rows = db.prepare(`SELECT a.requested_hash,f.*,a.requested_hash AS active_hash
    FROM aliases a JOIN resources r ON r.id=a.resolved_id
    JOIN decodedframes f ON f.resource_id=r.id
    WHERE a.status='resolved' AND r.type=2 ORDER BY a.requested_hash`).all();
  const entries = [], unresolved = [];
  for (const row of rows) {
    const resource = hex(row.active_hash);
    const refs = references.get(resource) ?? [];
    // Full-width images include Hall of Records panels and scrolling backgrounds.
    if (row.width < 640 && !refs.some(ref => ref.directBackground)) continue;
    const modules = [...new Set(refs.map(ref => ref.file.match(/(?:^|\/)(module\d+)\.(?:cpp|h)$/)?.[1]).filter(Boolean))].sort();
    const group = modules[0] ?? (refs.some(ref => /menumodule|diskplayerscene/.test(ref.file)) ? 'interface' : 'other');
    const base = { resource, resolvedResource: hex(row.resolved_hash), frame: row.frame_index,
      width: row.width, height: row.height, group, modules, references: refs,
      classification: modules.length ? 'game-module-reference' : group === 'interface' ? 'interface' : 'unclassified',
      directBackground: refs.some(ref => ref.directBackground), frameId: row.id,
      indexedSHA256: row.indexed_blob, paletteStatus: row.palette_status };
    if (!row.png_blob) {
      const file = `unresolved/${resource}-${String(row.frame_index).padStart(3, '0')}.indices8`;
      const directory = path.join(output, 'unresolved');
      if (fs.existsSync(directory) && fs.lstatSync(directory).isSymbolicLink()) throw new Error('Symlink unresolved output forbidden');
      fs.mkdirSync(directory, { recursive: true, mode: 0o700 });
      const pixels = blob(row.indexed_blob);
      if (pixels.length !== row.width * row.height) throw new Error('Unexpected indexed raster size');
      const destination = path.join(output, file);
      if (fs.existsSync(destination) && sha(fs.readFileSync(destination)) !== row.indexed_blob)
        throw new Error(`Refusing to overwrite modified input ${file}`);
      fs.writeFileSync(destination, pixels, { mode: 0o600 });
      unresolved.push({ ...base, file, sha256: row.indexed_blob, format: 'Row-major uint8 palette indices, no padding.',
        reason: 'No embedded palette; scene palette required. Role is not confirmed.' });
      continue;
    }
    const bytes = blob(row.png_blob);
    if (bytes.readUInt32BE(0) !== 0x89504e47 || bytes.readUInt32BE(16) !== row.width || bytes.readUInt32BE(20) !== row.height)
      throw new Error(`Invalid PNG ${resource}`);
    const file = `inputs/${group}/${resource}-${String(row.frame_index).padStart(3, '0')}.png`;
    const directory = path.dirname(path.join(output, file));
    if (fs.existsSync(directory) && fs.lstatSync(directory).isSymbolicLink()) throw new Error('Symlink group forbidden');
    fs.mkdirSync(directory, { recursive: true, mode: 0o700 });
    const destination = path.join(output, file);
    if (fs.existsSync(destination) && sha(fs.readFileSync(destination)) !== row.png_blob)
      throw new Error(`Refusing to overwrite modified input ${file}`);
    fs.writeFileSync(destination, bytes, { mode: 0o600 });
    const palette = db.prepare('SELECT blob FROM palettes WHERE id=?').get(row.palette_id);
    entries.push({ ...base, file, sha256: row.png_blob, paletteSHA256: palette.blob, alpha: 'opaque' });
  }
  const baseline = fs.readFileSync(path.join(research, 'data', 'room-baselines', 'inputs', '4086520e-000.png'));
  if (entries.find(entry => entry.resource === '4086520e')?.sha256 !== sha(baseline))
    throw new Error('First room differs from the previous export');
  const manifest = { version: 1, private: true, sourceBinding: db.prepare("SELECT value FROM catalogmeta WHERE key='source-binding'").get().value,
    scale: 1, selection: 'Active bitmap resources with width >= 640, plus direct literal setBackground references.',
    palettePolicy: 'Original embedded palette, opaque. No runtime palette fades, lighting changes, overlays or sprites are baked in.',
    groupingPolicy: 'Source hash references, not an exhaustive scene/state mapping. Shared resources list all referencing modules.',
    notes: ['Includes room views, puzzle close-ups, Hall of Records panels and alternate bitmap states.',
      'Interface and unclassified full-width images are retained separately to avoid silently dropping assets.',
      'Actual navigation scenes are Smacker videos and are not part of this bitmap export.',
      'Dynamic scene palette variants are not enumerated; this is a source bitmap export, not gameplay screenshots.'],
    count: entries.length, unresolved, entries };
  fs.writeFileSync(path.join(output, 'manifest.json'), JSON.stringify(manifest, null, 2) + '\n', { mode: 0o600 });
  const groups = [...new Set(entries.map(entry => entry.group))].sort();
  const html = `<!doctype html><html lang="ru"><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Neverhood: original backgrounds</title><style>
body{font:16px system-ui;background:#202020;color:#eee;margin:24px}a{color:#b8d7ff}nav{display:flex;gap:14px;flex-wrap:wrap}section{display:grid;grid-template-columns:repeat(auto-fill,minmax(min(320px,100%),1fr));gap:20px}figure{margin:0;background:#303030;padding:10px}img{display:block;width:100%;height:auto}figcaption{padding-top:8px}small{color:#bbb}h2{margin-top:36px}
</style><h1>Neverhood: original backgrounds</h1><p>${entries.length} PNG. Native resolution, original embedded palettes, no upscaling.</p>
<p>Room views, puzzle states and Hall of Records panels; interface and unclassified images are separate. Runtime lighting/palette changes and sprite overlays are not included. Navigation videos are outside this bitmap export.</p>
<p><a href="manifest.json">Manifest and source references</a></p><nav>${groups.map(group => `<a href="#${group}">${group}</a>`).join('')}</nav>
${groups.map(group => `<h2 id="${group}">${group}</h2><section>${entries.filter(entry => entry.group === group).map(entry => `<figure><a href="${entry.file}"><img loading="lazy" src="${entry.file}" alt="${entry.resource}"></a><figcaption><a href="${entry.file}">${entry.resource}</a> <small>${entry.width} x ${entry.height}</small><br><small>${escape(entry.modules.join(', ') || entry.classification)}</small></figcaption></figure>`).join('')}</section>`).join('\n')}
<p>Unresolved source palettes: ${unresolved.length}. See manifest.</p></html>`;
  fs.writeFileSync(path.join(output, 'index.html'), html, { mode: 0o600 });
  console.log(JSON.stringify({ output, exported: entries.length, groups: Object.fromEntries(groups.map(group => [group, entries.filter(entry => entry.group === group).length])), unresolved }, null, 2));
} finally {
  db.close();
}

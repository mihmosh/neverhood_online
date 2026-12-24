import fs from 'node:fs';
import path from 'node:path';
import { fileURLToPath } from 'node:url';
import { createHash } from 'node:crypto';

const root = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '..');
const file = path.join(root, '../../../web/public/runtime/neverhood.dat');
const bytes = fs.readFileSync(file);
let offset = 8;
const read = size => {
  if (offset + size > bytes.length) throw new Error('Truncated engine data');
  const value = size === 2 ? bytes.readUInt16LE(offset) : bytes.readUInt32LE(offset);
  offset += size; return value;
};
const count = () => { const value = read(4); if (value > 65536) throw new Error('Oversized data table'); return value; };
const hex = value => value.toString(16).padStart(8, '0');
const rectangle = () => [read(2), read(2), read(2), read(2)];
const messages = new Map(), rectangles = new Map(), hits = new Map();
for (let i = 0, n = count(); i < n; i++) {
  const id = hex(read(4)), values = [];
  for (let j = 0, n = count(); j < n; j++) values.push({ message: hex(read(2)), value: hex(read(4)) });
  messages.set(id, values);
}
for (let i = 0, n = count(); i < n; i++) {
  const id = hex(read(4)), values = [];
  for (let j = 0, n = count(); j < n; j++) {
    const rect = rectangle(), subRects = [];
    for (let k = 0, n = count(); k < n; k++) subRects.push({ rect: rectangle(), messageList: hex(read(4)) });
    values.push({ rect, subRects });
  }
  rectangles.set(id, values);
}
for (let i = 0, n = count(); i < n; i++) {
  const id = hex(read(4)), values = [];
  for (let j = 0, n = count(); j < n; j++) values.push({ rect: rectangle(), type: hex(read(2)) });
  hits.set(id, values);
}
const roots = ['004b4270','004b4478','004b4298','004b4470','004b4428','004b4448','004b44b8',
  '004b44a8','004b44a0','004b43d0','004b4480','004b41e0','004b4148'];
const rectIds = ['004b43a0','004b4418'];
for (const id of rectIds) {
  if (!rectangles.has(id)) throw new Error(`Missing scene rect list ${id}`);
  for (const item of rectangles.get(id)) for (const sub of item.subRects) roots.push(sub.messageList);
}
const selected = new Map();
for (const id of roots) {
  if (!messages.has(id)) throw new Error(`Missing scene message list ${id}`);
  selected.set(id, messages.get(id));
}
for (const values of selected.values()) for (const value of values) {
  if (messages.has(value.value)) selected.set(value.value, messages.get(value.value));
}
const output = path.join(root, 'data/room2-hd');
fs.mkdirSync(output, { recursive: true, mode: 0o700 });
const report = { scene: 'Scene1002', source: '../neverhood/web/public/runtime/neverhood.dat',
  sourceSHA256: createHash('sha256').update(bytes).digest('hex'),
  schema: 'Unmodified staticdata.cpp:51-148',
  note: 'Declared room roots plus actual rect links and exact message-list references; conditional execution still follows original engine state.',
  messages: Object.fromEntries(selected), rectangles: Object.fromEntries(rectIds.map(id => [id, rectangles.get(id)])),
  hits: hits.get('004b4138') };
fs.writeFileSync(path.join(output, 'source-tables.json'), JSON.stringify(report, null, 2) + '\n');
const relevant = Object.fromEntries([...selected].map(([id, values]) => [id, values.filter(v =>
  ['00004805','0000482e','0000482f','0000481f','00004817','00004819','00004816','0000480d'].includes(v.message))]));
console.log(JSON.stringify({ file: path.join(output, 'source-tables.json'), messageLists: selected.size,
  relevant, hitTypes: [...new Set(report.hits.map(hit => hit.type))] }, null, 2));

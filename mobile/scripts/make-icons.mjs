// Writes the app icons without any image dependency. The output is deterministic.
// Usage: node scripts/make-icons.mjs
import { writeFileSync } from 'node:fs';
import { deflateSync } from 'node:zlib';

const SIZE = 1024;
const PLUM = [0x30, 0x20, 0x39, 255]; const CLEAR = [0, 0, 0, 0];
const TILES = [[0x68, 0x40, 0x8b], [0xc6, 0xa1, 0xe7], [0x17, 0x6c, 0x76], [0x85, 0xd0, 0xd8], [0xf6, 0xee, 0xfb], [0x46, 0x5f, 0x8c], [0xa9, 0xc4, 0xf2], [0xd6, 0xc6, 0xe0], [0x68, 0x40, 0x8b]];

const crcTable = Array.from({ length: 256 }, (_, n) => {
  let c = n;
  for (let k = 0; k < 8; k++) c = c & 1 ? 0xedb88320 ^ (c >>> 1) : c >>> 1;
  return c >>> 0;
});
function crc(bytes) {
  let c = 0xffffffff;
  for (const byte of bytes) c = crcTable[(c ^ byte) & 0xff] ^ (c >>> 8);
  return (c ^ 0xffffffff) >>> 0;
}
function chunk(type, data) {
  const body = Buffer.concat([Buffer.from(type, 'latin1'), data]);
  const out = Buffer.alloc(body.length + 8);
  out.writeUInt32BE(data.length, 0); body.copy(out, 4); out.writeUInt32BE(crc(body), body.length + 4);
  return out;
}

/** A 3 × 3 mosaic with `margin` pixels around it. */
function png(margin, background) {
  const gap = 24; const tile = Math.floor((SIZE - 2 * margin - 2 * gap) / 3);
  const cell = position => {
    const offset = position - margin; const index = Math.floor(offset / (tile + gap));
    return offset >= 0 && index < 3 && offset - index * (tile + gap) < tile ? index : -1;
  };
  const rows = Buffer.alloc(SIZE * (SIZE * 4 + 1));
  for (let y = 0; y < SIZE; y++) {
    const start = y * (SIZE * 4 + 1) + 1; const row = cell(y);
    for (let x = 0; x < SIZE; x++) {
      const column = cell(x);
      rows.set(row >= 0 && column >= 0 ? [...TILES[row * 3 + column], 255] : background, start + x * 4);
    }
  }
  const header = Buffer.alloc(13);
  header.writeUInt32BE(SIZE, 0); header.writeUInt32BE(SIZE, 4); header.set([8, 6, 0, 0, 0], 8);
  return Buffer.concat([Buffer.from([0x89, 0x50, 0x4e, 0x47, 0x0d, 0x0a, 0x1a, 0x0a]), chunk('IHDR', header),
    chunk('IDAT', deflateSync(rows, { level: 9 })), chunk('IEND', Buffer.alloc(0))]);
}
for (const [name, margin, background] of [['icon', 192, PLUM], ['adaptive-icon', 300, CLEAR], ['splash', 340, CLEAR]]) {
  writeFileSync(new URL(`../assets/${name}.png`, import.meta.url), png(margin, background));
}

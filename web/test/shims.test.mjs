import assert from 'node:assert/strict';
import test from 'node:test';
import { installBuffer, WebBuffer } from '../shims/buffer.mjs';
import { randomUUID } from '../shims/node-crypto.mjs';

const UUID_V4 = /^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$/;

test('concat decodes text split inside a multi-byte character', () => {
  const text = '\uFEFFplan ▦ émigré 𝛑';
  const bytes = new TextEncoder().encode(text);
  for (let cut = 0; cut <= bytes.length; cut++) {
    const joined = WebBuffer.concat([bytes.slice(0, cut), bytes.slice(cut)]);
    assert.equal(joined.toString('utf8'), text);
    assert.equal(joined.toString('utf8'), Buffer.concat([bytes]).toString('utf8'));
  }
  const empty = WebBuffer.concat([]);
  assert.ok(empty instanceof Uint8Array);
  assert.equal(empty.toString('utf8'), '');
  assert.throws(() => empty.toString('hex'), /utf8/);
});

test('installBuffer never replaces an existing Buffer', () => {
  const browser = {}; installBuffer(browser);
  assert.equal(browser.Buffer, WebBuffer);
  const node = { Buffer }; installBuffer(node);
  assert.equal(node.Buffer, Buffer);
});

test('randomUUID is v4 with and without crypto.randomUUID', t => {
  assert.match(randomUUID(), UUID_V4);
  const real = globalThis.crypto;
  const original = Object.getOwnPropertyDescriptor(globalThis, 'crypto');
  t.after(() => Object.defineProperty(globalThis, 'crypto', original));
  Object.defineProperty(globalThis, 'crypto', { configurable: true,
    value: { getRandomValues: array => real.getRandomValues(array) } });
  const values = new Set(Array.from({ length: 200 }, () => randomUUID()));
  assert.equal(values.size, 200);
  for (const value of values) assert.match(value, UUID_V4);
});

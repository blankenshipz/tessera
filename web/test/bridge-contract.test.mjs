import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import test from 'node:test';
import contract from '../../desktop/ipc-contract.cjs';
import { ControlConnection } from '../../desktop/connection.mjs';
import { createBridge } from '../bridge-core.mjs';
import {
  connectionFreeMethods, desktopOnlyMethods, downloadMethods, localMethods, proxiedMethods, undefinedMethods,
} from '../bridge-methods.mjs';

const main = readFileSync(new URL('../../desktop/main.mjs', import.meta.url), 'utf8');
const classified = [...proxiedMethods, ...localMethods, ...downloadMethods, ...Object.keys(desktopOnlyMethods), ...undefinedMethods];

test('every desktop bridge method is classified exactly once', () => {
  assert.equal(new Set(classified).size, classified.length);
  assert.deepEqual([...classified].sort(), [...contract.rendererMethods].sort());
});

test('each proxied method is a pure pass-through on the desktop', () => {
  for (const name of proxiedMethods) {
    assert.equal(typeof ControlConnection.prototype[name], 'function', name);
    const match = new RegExp(`\\b${name}: (?:\\(([^)]*)\\)|(\\w+)) => connection\\.${name}\\(([^)]*)\\)[,\\s]`).exec(main);
    assert.ok(match, `${name} is not a pass-through in main.mjs`);
    assert.equal(match[1] ?? match[2], match[3], `${name} arguments differ`);
  }
});

test('the connection-free set matches main.mjs', () => {
  const block = /const connectionFree = new Set\(\[([\s\S]*?)\]\)/.exec(main)[1];
  const desktop = [...block.matchAll(/'(\w+)'/g)].map(match => match[1]).filter(name => !undefinedMethods.includes(name));
  assert.deepEqual([...connectionFreeMethods].sort(), desktop.sort());
});

test('the installed bridge exposes every method except the undefined ones', () => {
  const { api } = createBridge({ ControlConnection, fetchImpl: async () => { throw new Error('no network'); },
    origin: 'https://web.test', navigate() {}, saveBlob() {} });
  assert.deepEqual(Object.keys(api).sort(), classified.filter(name => !undefinedMethods.includes(name)).sort());
  assert.ok(Object.isFrozen(api));
  assert.equal(api.namespaceSelectKubeconfig, undefined);
});

test('every Trading method is proxied by name and none is a generic request', () => {
  const trading = contract.rendererMethods.filter(name => /trading/i.test(name));
  assert.equal(trading.length, 27);
  assert.deepEqual(proxiedMethods.filter(name => /trading/i.test(name)).sort(), [...trading].sort());
  assert.ok(!trading.some(name => /request|fetch|send|path/i.test(name)));
});

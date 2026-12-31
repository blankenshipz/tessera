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

test('openMcpOAuthUrl navigates only to an HTTPS page on the pinned host', async () => {
  const visits = []; const requests = [];
  const { api } = createBridge({ ControlConnection, origin: 'https://web.test', navigate: url => visits.push(url), saveBlob() {},
    fetchImpl: async path => {
      requests.push(path);
      return new Response(JSON.stringify(path === '/web/auth/session' ? { csrf: 'csrf-1' }
        : { principal_id: 'owner', org_id: 'org', role: 'human', kind: 'local_owner' }));
    } });
  const pin = 'https://login.example.com/authorize';
  await assert.rejects(api.openMcpOAuthUrl('not-connected', pin, pin));
  const { id } = await api.connect({ name: 'Personal workspace' });
  requests.length = 0;
  await assert.rejects(api.openMcpOAuthUrl('another-connection', pin, pin));

  for (const url of ['https://evil.example/authorize', 'https://login.example.com.evil.example/authorize',
    'https://sub.login.example.com/authorize', 'https://login.example.com:444/authorize',
    'https://login.example.com@evil.example/authorize']) {
    await assert.rejects(api.openMcpOAuthUrl(id, url, pin), /^Error: Refused/, url);
  }
  for (const url of ['http://login.example.com/authorize', 'javascript:alert(1)', 'data:text/html,x',
    'https://user:pass@login.example.com/authorize']) {
    await assert.rejects(api.openMcpOAuthUrl(id, url, pin), /Refused: MCP sign-in needs an HTTPS/, url);
  }
  // The pin must be HTTPS too, so the desktop's loopback exception does not apply here.
  for (const plain of ['http://login.example.com/authorize', 'http://127.0.0.1:9000/authorize']) {
    await assert.rejects(api.openMcpOAuthUrl(id, plain, plain), /Refused: MCP sign-in needs an HTTPS/, plain);
  }
  for (const [url, pinned] of [['/authorize', pin], [null, pin], [pin, undefined], [pin, ''], [`${pin}?${'x'.repeat(8192)}`, pin]]) {
    await assert.rejects(api.openMcpOAuthUrl(id, url, pinned), /Invalid MCP authorization URL/);
  }
  assert.deepEqual(visits, [], 'a refusal opens nothing');

  const allowed = `${pin}?state=s&code_challenge=c`;
  assert.deepEqual(await api.openMcpOAuthUrl(id, allowed, pin), { opened: true });
  assert.deepEqual(visits, [allowed]);
  assert.deepEqual(requests, [], 'the address is never sent to the control plane');
});

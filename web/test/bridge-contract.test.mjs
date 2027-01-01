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
  assert.equal(trading.length, 36);
  assert.deepEqual(proxiedMethods.filter(name => /trading/i.test(name)).sort(), [...trading].sort());
  assert.ok(!trading.some(name => /request|fetch|send|path/i.test(name)));
});

test('the page bridge sends connection registration and confirmation for the root owner only', async () => {
  const link = { connector_id: 'conn_1', principal_kind: 'service_account', external_account_label: 'docs-bot' };
  for (const [kind, expected] of [['local_owner', ['POST /mcp-connections k1', 'POST /mcp-connections/link_1/confirm k2']], ['human_session', []]]) {
    const sent = [];
    const { api } = createBridge({ ControlConnection, origin: 'https://web.test', navigate() {}, saveBlob() {}, fetchImpl: async (path, options) => {
      if (!path.includes('/mcp-')) return new Response(JSON.stringify(path === '/web/auth/session' ? { csrf: 'csrf-1' } : { principal_id: 'p', org_id: 'org', role: 'human', kind }));
      sent.push(`${options.method} ${path.slice(path.indexOf('/mcp-'))} ${new Headers(options.headers).get('Idempotency-Key')}`);
      return new Response('{}');
    } });
    const { id } = await api.connect({ name: 'Personal workspace' });
    const calls = [() => api.createMcpConnection(id, link, 'k1'), () => api.confirmMcpConnection(id, 'link_1', { expected_account_label: 'docs-bot' }, 'k2')];
    for (const call of calls) { if (expected.length) await call(); else await assert.rejects(call(), /Only the root owner .*Nothing was sent/); }
    assert.deepEqual(sent, expected);
  }
});

test('the page bridge sends a grant and its revocation with their terms and command keys', async () => {
  const sent = []; const grant = { agent_principal_id: 'agent_1', connection_id: 'link_1', tool_class: 'read_only', max_effect_class: 'read_only', allow_unattended: false, max_calls_per_day: 5, expires_at: '2027-01-31T00:00:00Z' };
  const { api } = createBridge({ ControlConnection, origin: 'https://web.test', navigate() {}, saveBlob() {}, fetchImpl: async (path, options) => {
    if (!path.includes('/mcp-')) return new Response(JSON.stringify(path === '/web/auth/session' ? { csrf: 'csrf-1' } : { principal_id: 'p', org_id: 'org', role: 'human', kind: 'local_owner' }));
    sent.push([`${options.method} ${path.slice(path.indexOf('/projects/'))}`, new Headers(options.headers).get('Idempotency-Key'), JSON.parse(options.body)]);
    return new Response('{}');
  } });
  const { id } = await api.connect({ name: 'Personal workspace' });
  await api.createProjectMcpGrant(id, 'p1', grant, 'k1'); await api.revokeProjectMcpGrant(id, 'p1', 'grant_1', { reason: 'done' }, 'k2');
  assert.deepEqual(sent, [['POST /projects/p1/mcp-grants', 'k1', grant], ['POST /projects/p1/mcp-grants/grant_1/revoke', 'k2', { reason: 'done' }]]);
});

test('openMcpOAuthUrl navigates only to an HTTPS page on the pinned host', async () => {
  const visits = []; const requests = []; let record;
  const { api } = createBridge({ ControlConnection, origin: 'https://web.test', navigate: url => visits.push(url), saveBlob() {},
    fetchImpl: async path => {
      requests.push(path);
      if (path.endsWith('/mcp-connectors/conn_1')) return new Response(JSON.stringify(record));
      return new Response(JSON.stringify(path === '/web/auth/session' ? { csrf: 'csrf-1' }
        : { principal_id: 'owner', org_id: 'org', role: 'human', kind: 'local_owner' }));
    } });
  const pin = 'https://login.example.com/authorize';
  const open = (id, url, oauth_authorization_endpoint, connector_id = 'conn_1') => {
    record = { connector_id, oauth_authorization_endpoint };
    return api.openMcpOAuthUrl(id, 'conn_1', url);
  };
  await assert.rejects(open('not-connected', pin, pin));
  const { id } = await api.connect({ name: 'Personal workspace' });
  requests.length = 0;
  await assert.rejects(open('another-connection', pin, pin));

  for (const url of ['https://evil.example/authorize', 'https://login.example.com.evil.example/authorize',
    'https://sub.login.example.com/authorize', 'https://login.example.com:444/authorize',
    'https://login.example.com@evil.example/authorize']) {
    await assert.rejects(open(id, url, pin), /^Error: Refused/, url);
  }
  for (const url of ['http://login.example.com/authorize', 'javascript:alert(1)', 'data:text/html,x',
    'https://user:pass@login.example.com/authorize']) {
    await assert.rejects(open(id, url, pin), /Refused: MCP sign-in needs an HTTPS/, url);
  }
  // The pin must be HTTPS too, so the desktop's loopback exception does not apply here.
  for (const plain of ['http://login.example.com/authorize', 'http://127.0.0.1:9000/authorize']) {
    await assert.rejects(open(id, plain, plain), /Refused: MCP sign-in needs an HTTPS/, plain);
  }
  for (const [url, pinned] of [['/authorize', pin], [null, pin], [pin, undefined], [pin, ''], [`${pin}?${'x'.repeat(8192)}`, pin]]) {
    await assert.rejects(open(id, url, pinned), /Invalid MCP authorization URL/);
  }
  await assert.rejects(open(id, pin, pin, 'conn_2'), /Invalid MCP authorization URL/, 'another record gives no pin');
  assert.deepEqual(visits, [], 'a refusal opens nothing');

  const allowed = `${pin}?state=s&code_challenge=c`;
  assert.deepEqual(await open(id, allowed, pin), { opened: true });
  assert.deepEqual(visits, [allowed]);
  assert.ok(requests.every(path => path.endsWith('/mcp-connectors/conn_1')), 'only the record is read; the address is never sent');
});

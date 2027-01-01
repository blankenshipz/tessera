import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import test from 'node:test';
import { ControlConnection } from '../../desktop/connection.mjs';
import { createAdapterFetch, createBridge, SENTINEL_ENDPOINT } from '../bridge-core.mjs';

const ORIGIN = 'https://tessera.example.test';
const identity = { principal_id: 'owner', org_id: 'org', role: 'human', kind: 'local_owner' };
const json = (body, status = 200) => new Response(JSON.stringify(body), { status });

function harness(routes = {}) {
  const calls = []; const visits = [];
  const table = { '/web/auth/session': () => json({ csrf: 'csrf-1' }), '/web/api/me': () => json(identity), ...routes };
  const { api, connection, link } = createBridge({ ControlConnection, origin: ORIGIN,
    navigate: path => visits.push(path), saveBlob() {},
    fetchImpl: async (path, init) => {
      calls.push({ path, ...init });
      const route = table[path.split('?')[0]];
      if (!route) throw new TypeError(`unexpected ${path}`);
      return route(init);
    } });
  const connect = () => api.connect({ name: 'Personal workspace', endpoint: 'http://ignored.example' });
  return { api, connection, link, calls, visits, connect, table };
}

test('connect uses the web session and reports the page origin', async () => {
  const { api, calls, connect } = harness();
  assert.equal(await api.status(), null);
  const state = await connect();
  assert.equal(state.endpoint, ORIGIN);
  assert.equal(state.principalId, 'owner');
  assert.equal((await api.status()).endpoint, ORIGIN);
  assert.deepEqual(calls.map(call => call.path), ['/web/auth/session', '/web/api/me']);
});

test('requests go to the proxy with CSRF and without a bearer token', async () => {
  const { api, calls, connect } = harness({ '/web/api/projects': () => json({ projects: [], id: 'p' }) });
  const { id } = await connect();
  await api.projects(id, { offset: 0, limit: 10 });
  await api.createProject(id, { name: 'Pilot' }, 'key-1');
  const [read, write] = calls.slice(-2);
  assert.equal(read.path, '/web/api/projects?offset=0&limit=10');
  assert.equal(write.method, 'POST');
  assert.equal(write.headers['Idempotency-Key'], 'key-1');
  assert.equal(write.headers['X-Tessera-Automation'], 'desktop-owner');
  assert.equal(write.body, '{"name":"Pilot"}');
  for (const call of calls.slice(1)) {
    assert.equal(call.headers['X-Tessera-Web-CSRF'], 'csrf-1');
    assert.ok(!Object.keys(call.headers).some(name => name.toLowerCase() === 'authorization'));
    assert.equal(call.credentials, 'same-origin');
    assert.equal(call.redirect, 'error');
    assert.equal(call.mode, undefined, 'same-origin mode would send Origin: null');
  }
  assert.ok(!JSON.stringify(calls).includes('AAAA'));
});

test('the adapter only accepts its own sentinel and needs a session', async () => {
  const fetchImpl = async () => json({});
  await assert.rejects(createAdapterFetch({ fetchImpl, csrf: () => 'c' })('https://control.invalid.example/me'), /Unexpected/);
  await assert.rejects(createAdapterFetch({ fetchImpl, csrf: () => null })(`${SENTINEL_ENDPOINT}/me`), /No web session/);
});

test('a 401 disconnects and returns to sign-in', async () => {
  const { api, visits, connect } = harness({ '/web/api/projects': () => json({}, 401) });
  const { id } = await connect();
  await assert.rejects(api.projects(id), /401/);
  assert.equal(await api.status(), null);
  assert.deepEqual(visits, ['/login#expired']);
});

test('connect without a session goes to sign-in instead of the proxy', async () => {
  const { calls, visits, connect } = harness({ '/web/auth/session': () => json({}, 401) });
  assert.equal(await connect(), null);
  assert.deepEqual(visits, ['/login']);
  assert.equal(calls.length, 1);
});

test('a stale or missing connection ID is refused before any request', async () => {
  const { api, calls, connect } = harness();
  const { id } = await connect();
  await connect();
  const before = calls.length;
  await assert.rejects(api.projects(id), /another context/);
  await assert.rejects(api.recovery(), /another context/);
  assert.equal(calls.length, before);
});

test('oversized arguments are refused', async () => {
  const { api, connect } = harness();
  const { id } = await connect();
  await assert.rejects(api.createProject(id, { name: 'x'.repeat(128 * 1024) }, 'k'), /too large/);
});

test('disconnect revokes the server session, then leaves', async () => {
  const { api, calls, visits, connect } = harness({ '/web/auth/logout': () => json({}) });
  await connect();
  await api.disconnect();
  const logout = calls.at(-1);
  assert.equal(logout.method, 'POST');
  assert.equal(logout.headers['X-Tessera-Web-CSRF'], 'csrf-1');
  assert.equal(await api.status(), null);
  assert.deepEqual(visits, ['/login']);
});

test('an unconfirmed sign-out is reported and does not leave', async () => {
  const { api, visits, connect } = harness({ '/web/auth/logout': () => json({}, 500) });
  await connect();
  await assert.rejects(api.disconnect(), /not confirmed/);
  assert.deepEqual(visits, []);
});

test('secretContext and studySelection validate and resolve', async () => {
  const { api, connect } = harness();
  const { id } = await connect();
  assert.equal(await api.secretContext(id, 'project_1'), undefined);
  assert.equal(await api.secretContext(id, null), undefined);
  await assert.rejects(api.secretContext(id, '../x'), /Invalid project/);
  await assert.rejects(api.studySelection(id, 's', -1, 'p'), /Invalid study/);
  assert.match(await api.commandId(), /^[0-9a-f-]{36}$/);
});

const unavailable = () => json({ detail: 'Control plane is unavailable.' }, 502);

test('an unreachable control plane takes the connection offline until a request succeeds', async () => {
  const { api, table, connect } = harness({ '/web/api/projects': unavailable });
  const { id } = await connect();
  await assert.rejects(api.projects(id), /Control plane unavailable/);
  assert.equal((await api.status()).health, 'offline');
  table['/web/api/projects'] = () => json({ projects: [] });
  await api.projects(id);
  assert.equal((await api.status()).health, 'online');
  // Another proxy in front of this server answers in its own format.
  table['/web/api/projects'] = () => new Response('<h1>Bad gateway</h1>', { status: 502 });
  await assert.rejects(api.projects(id));
  assert.equal((await api.status()).health, 'offline');
});

test('a command cut off by a 502 has an unknown outcome', async () => {
  const { api, connect } = harness({ '/web/api/projects': unavailable });
  const { id } = await connect();
  await assert.rejects(api.createProject(id, { name: 'Pilot' }, 'key-1'), /outcome is unknown/);
  assert.equal((await api.status()).health, 'offline');
});

test('an artifact download that cannot reach the control plane goes offline too', async () => {
  const { connection, connect } = harness({ '/web/api/artifact-manifests/m1/artifacts/a1/content': unavailable });
  await connect();
  await assert.rejects(connection.retrieveReleasedArtifact('m1', 'a1'), /unavailable/);
  assert.equal(connection.status().health, 'offline');
});

test('an oversized reply is an error from a reachable control plane', async () => {
  const { api, connect } = harness({ '/web/api/projects': () => json({ detail: 'Control response is too large.' }, 502) });
  const { id } = await connect();
  await assert.rejects(api.projects(id), /502/);
  assert.equal((await api.status()).health, 'online');
  const proxy = readFileSync(new URL('../../src/tessera_control/web_proxy.py', import.meta.url), 'utf8');
  assert.ok(proxy.includes('ProxyRefusal(502, "Control response is too large.")'), 'the detail matches the proxy');
});

test('the recovery probe reports offline, online, expired and disconnected', async () => {
  const { link, calls, visits, table, connect } = harness({ '/web/api/recovery': unavailable });
  assert.equal(await link.probe(), 'expired', 'no session, no request');
  assert.equal(calls.length, 0);
  await connect();
  assert.equal(await link.probe(), 'offline');
  assert.equal(calls.at(-1).path, '/web/api/recovery');
  table['/web/api/recovery'] = () => json({ state: 'active' });
  assert.equal(await link.probe(), 'online');
  table['/web/api/recovery'] = () => json({}, 401);
  assert.equal(await link.probe(), 'expired');
  assert.deepEqual(visits, ['/login#expired']);
  const sent = calls.length;
  assert.equal(await link.probe(), 'expired');
  assert.equal(calls.length, sent);
  await connect();
  table['/web/api/recovery'] = () => json({}, 403);
  assert.equal(await link.probe(), 'disconnected');
});

test('the bridge is busy while a page request is open', async () => {
  let finish;
  const { api, link, connect } = harness({ '/web/api/projects': () => new Promise(resolve => { finish = resolve; }) });
  const { id } = await connect();
  assert.equal(link.busy(), false);
  const read = api.projects(id);
  await new Promise(setImmediate);
  assert.equal(link.busy(), true);
  finish(json({}, 500));
  await assert.rejects(read);
  assert.equal(link.busy(), false);
});

test('a 504 from a proxy in front of this server counts as offline', async () => {
  const { api, table, connect } = harness();
  const { id } = await connect();
  for (const body of ['{"detail":"Gateway timeout"}', '<h1>Gateway timeout</h1>']) {
    table['/web/api/projects'] = () => new Response(body, { status: 504 });
    await assert.rejects(api.projects(id), /Control plane unavailable/);
    assert.equal((await api.status()).health, 'offline');
    await assert.rejects(api.createProject(id, { name: 'Pilot' }, 'key-1'), /outcome is unknown/);
    table['/web/api/projects'] = () => json({ projects: [] });
    await api.projects(id);
    assert.equal((await api.status()).health, 'online');
  }
});

const STALE = 'CSRF token is missing or wrong.';
/** Another tab signs in after this page connected: a new token, and by default the same identity. */
async function signedInElsewhere(routes = {}) {
  const page = harness();
  const { id } = await page.connect();
  const guarded = reply => init => init.headers['X-Tessera-Web-CSRF'] === 'csrf-2' ? reply(init) : json({ detail: STALE }, 403);
  Object.assign(page.table, {
    '/web/auth/session': () => json({ csrf: 'csrf-2' }),
    '/web/api/me': guarded(() => json(identity)),
    '/web/api/projects': guarded(() => json({ projects: [], id: 'p' })),
  }, routes);
  page.calls.length = 0;
  const sent = path => page.calls.filter(call => call.path.split('?')[0] === path);
  return { ...page, id, sent };
}

test('a sign-in in another tab renews the session and repeats the refused read', async () => {
  const { api, id, sent, visits } = await signedInElsewhere();
  assert.deepEqual(await api.projects(id), { projects: [], id: 'p' });
  assert.equal(sent('/web/auth/session').length, 1);
  assert.deepEqual(sent('/web/api/projects').map(call => call.headers['X-Tessera-Web-CSRF']), ['csrf-1', 'csrf-2']);
  assert.equal((await api.status()).health, 'online');
  await api.projects(id);
  assert.equal(sent('/web/api/projects').length, 3, 'the new token is kept');
  assert.deepEqual(visits, []);
  const server = readFileSync(new URL('../../src/tessera_control/web_server.py', import.meta.url), 'utf8');
  assert.ok(server.includes(`_detail(403, "${STALE}")`), 'the detail matches the server');
});

test('a repeated command keeps its body and Idempotency-Key', async () => {
  const { api, id, sent } = await signedInElsewhere();
  await api.createProject(id, { name: 'Pilot' }, 'key-1');
  const [first, second, ...more] = sent('/web/api/projects');
  assert.equal(more.length, 0);
  assert.equal(second.method, 'POST');
  assert.equal(second.body, first.body);
  assert.deepEqual(second.headers, { ...first.headers, 'X-Tessera-Web-CSRF': 'csrf-2' });
  assert.equal(second.headers['Idempotency-Key'], 'key-1');
});

test('a second refusal is final and disconnects', async () => {
  const { api, id, sent } = await signedInElsewhere({ '/web/api/projects': () => json({ detail: STALE }, 403) });
  await assert.rejects(api.projects(id), /403/);
  assert.equal(sent('/web/api/projects').length, 2);
  assert.equal(sent('/web/auth/session').length, 1);
  assert.equal(await api.status(), null);
});

test('a control-plane 403 is never repeated', async () => {
  for (const reply of [() => json({ detail: 'Not permitted.' }, 403), () => new Response('<h1>No</h1>', { status: 403 })]) {
    const { api, id, calls } = await signedInElsewhere({ '/web/api/projects': reply });
    await assert.rejects(api.createProject(id, { name: 'Pilot' }, 'key-1'), /403/);
    assert.equal(calls.length, 1);
    assert.equal(await api.status(), null);
  }
});

test('requests refused together share one refresh', async () => {
  const { api, id, sent } = await signedInElsewhere();
  await Promise.all([api.projects(id), api.projects(id), api.createProject(id, { name: 'Pilot' }, 'key-1')]);
  assert.equal(sent('/web/auth/session').length, 1);
  assert.equal(sent('/web/api/me').length, 1);
  assert.equal(sent('/web/api/projects').length, 6);
});

test('a refusal that arrives after the refresh uses the token already renewed', async () => {
  const { api, id, sent, table } = await signedInElsewhere();
  let refuseLate;
  const normal = table['/web/api/projects'];
  table['/web/api/projects'] = () => new Promise(resolve => { refuseLate = () => resolve(json({ detail: STALE }, 403)); });
  const late = api.projects(id); await new Promise(setImmediate);
  table['/web/api/projects'] = normal;
  await api.projects(id);
  refuseLate(); await late;
  assert.equal(sent('/web/auth/session').length, 1);
});

test('a session that is gone returns to sign-in once', async () => {
  const { api, id, visits, sent } = await signedInElsewhere({ '/web/auth/session': () => json({}, 401) });
  const results = await Promise.allSettled([api.projects(id), api.projects(id)]);
  assert.ok(results.every(result => result.status === 'rejected'));
  assert.deepEqual(visits, ['/login#expired']);
  assert.equal(sent('/web/api/projects').length, 2, 'nothing is repeated');
  assert.equal(await api.status(), null);
});

test('a command is not repeated under another identity', async () => {
  for (const change of [{ principal_id: 'someone' }, { org_id: 'other' }, { role: 'agent' }, { kind: null }, { project_id: 'p1' }]) {
    const { api, id, sent, table, connect } = await signedInElsewhere();
    table['/web/api/me'] = () => json({ ...identity, ...change });
    await assert.rejects(api.createProject(id, { name: 'Pilot' }, 'key-1'), /403/);
    assert.equal(sent('/web/api/projects').length, 1);
    assert.equal(await api.status(), null);
    // Reconnect then adopts the new identity openly.
    assert.equal((await connect()).principalId, change.principal_id ?? 'owner');
  }
});

test('a refresh that cannot be completed is an outage, not a disconnection', async () => {
  const { api, id, table } = await signedInElsewhere({ '/web/auth/session': () => { throw new TypeError('network'); } });
  await assert.rejects(api.projects(id), /unavailable/);
  assert.equal((await api.status()).health, 'offline');
  table['/web/auth/session'] = () => json({ csrf: 'csrf-2' });
  await api.projects(id);
  assert.equal((await api.status()).health, 'online');
});

test('a command refused before an outage is not reported as an unknown outcome', async () => {
  const lost = () => { throw new TypeError('network'); };
  for (const routes of [{ '/web/auth/session': lost }, { '/web/api/me': lost }, { '/web/api/me': unavailable }]) {
    const { api, id, sent, table, visits } = await signedInElsewhere(routes);
    await assert.rejects(api.createProject(id, { name: 'Pilot' }, 'key-1'), error => {
      assert.match(error.message, /unavailable or not ready \(503\)/);
      assert.doesNotMatch(error.message, /outcome is unknown/);
      return true;
    });
    assert.equal(sent('/web/api/projects').length, 1, 'the command is not sent again');
    assert.equal((await api.status()).health, 'offline');
    assert.deepEqual(visits, []);
    table['/web/auth/session'] = () => json({ csrf: 'csrf-2' });
    table['/web/api/me'] = () => json(identity);
    await api.createProject(id, { name: 'Pilot' }, 'key-1');
    assert.equal((await api.status()).health, 'online');
  }
});

test('a repeated command that gets no answer still has an unknown outcome', async () => {
  const { api, id, sent } = await signedInElsewhere({ '/web/api/projects': init => {
    if (init.headers['X-Tessera-Web-CSRF'] === 'csrf-2') throw new TypeError('network');
    return json({ detail: STALE }, 403);
  } });
  await assert.rejects(api.createProject(id, { name: 'Pilot' }, 'key-1'), /outcome is unknown/);
  assert.equal(sent('/web/api/projects').length, 2);
});

test('a refresh does not outlast the request, and a stream is never repeated', async () => {
  const refused = async () => json({ detail: STALE }, 403);
  let refreshes = 0;
  const abort = new AbortController();
  const adapter = createAdapterFetch({ fetchImpl: refused, csrf: () => 'c',
    refreshSession: () => { refreshes++; return new Promise(() => {}); } });
  const waiting = adapter(`${SENTINEL_ENDPOINT}/projects`, { signal: abort.signal });
  await new Promise(setImmediate);
  abort.abort();
  await assert.rejects(waiting, { name: 'AbortError' });
  assert.equal(refreshes, 1);
  const command = await adapter(`${SENTINEL_ENDPOINT}/projects`, { method: 'POST', body: '{}', signal: abort.signal });
  assert.deepEqual([command.status, refreshes], [503, 2], 'a refused command has a known outcome');
  const reply = await adapter(`${SENTINEL_ENDPOINT}/projects`, { method: 'POST', body: new ReadableStream() });
  assert.deepEqual([reply.status, refreshes], [403, 2]);
});

const SUMMARY = '/web/api/trading/summary';
const PROPOSAL = `smp_${'0'.repeat(32)}`;
const REJECT = `/web/api/trading/data/secmaster/proposals/${PROPOSAL}/reject`;
const DECISION = { expected_digest: 'a'.repeat(64) };

test('a Trading refusal reaches the page as a bounded result without server text', async () => {
  const { api, table, visits, connect } = harness();
  const { id } = await connect();
  for (const [status, body, code] of [
    [403, { detail: 'PRIVATE_TEXT', code: 'forbidden' }, 'forbidden'], [404, { detail: 'Not Found' }, null],
    [409, { detail: 'PRIVATE_TEXT', code: 'trading_module_disabled' }, 'trading_module_disabled'],
    [422, { detail: 'PRIVATE_TEXT', code: 'PRIVATE TEXT' }, null], [500, 'PRIVATE_TEXT', null]]) {
    table[SUMMARY] = () => json(body, status);
    const result = await api.tradingSummary(id);
    assert.deepEqual(result, { ok: false, status, code, sent: true });
    assert.equal((await api.status()).id, id, `${status} keeps the connection`);
  }
  table[SUMMARY] = () => json({ mode: 'paper' });
  assert.deepEqual(await api.tradingSummary(id), { ok: true, value: { mode: 'paper' } });
  assert.deepEqual(visits, []);
});

test('a Trading decision keeps its Idempotency-Key and body, and returns a known refusal', async () => {
  const { api, calls, connect } = harness({ [REJECT]: () => json({ detail: 'x', code: 'restore_hold' }, 409) });
  const { id } = await connect();
  assert.deepEqual(await api.tradingRejectProposal(id, PROPOSAL, DECISION, 'key-1'), { ok: false, status: 409, code: 'restore_hold', sent: true });
  const call = calls.at(-1);
  assert.equal(call.method, 'POST');
  assert.equal(call.headers['Idempotency-Key'], 'key-1');
  assert.deepEqual(JSON.parse(call.body), DECISION);
});

test('an unanswered Trading request is offline with no status', async () => {
  const { api, connect } = harness({ [SUMMARY]: unavailable, [REJECT]: unavailable });
  const { id } = await connect();
  assert.deepEqual(await api.tradingSummary(id), { ok: false, status: null, code: null, sent: true });
  assert.deepEqual(await api.tradingRejectProposal(id, PROPOSAL, DECISION, 'key-1'), { ok: false, status: null, code: null, sent: true });
  assert.equal((await api.status()).health, 'offline');
});

test('a Trading 401 disconnects and returns to sign-in', async () => {
  const { api, visits, connect } = harness({ [SUMMARY]: () => json({ code: 'unauthorized' }, 401) });
  const { id } = await connect();
  assert.deepEqual(await api.tradingSummary(id), { ok: false, status: 401, code: 'unauthorized', sent: true });
  assert.equal(await api.status(), null);
  assert.deepEqual(visits, ['/login#expired']);
});

test('a Trading decision this server refused itself was not sent, and a lost session disconnects', async () => {
  const stale = () => json({ detail: STALE }, 403);
  const other = await signedInElsewhere({ [REJECT]: stale, '/web/api/me': () => json({ ...identity, principal_id: 'someone' }) });
  assert.deepEqual(await other.api.tradingRejectProposal(other.id, PROPOSAL, DECISION, 'key-1'), { ok: false, status: 403, code: null, sent: false });
  assert.equal(await other.api.status(), null, 'another identity signed in');
  const outage = await signedInElsewhere({ [REJECT]: stale, '/web/auth/session': () => { throw new TypeError('network'); } });
  assert.deepEqual(await outage.api.tradingRejectProposal(outage.id, PROPOSAL, DECISION, 'key-1'), { ok: false, status: 503, code: null, sent: false });
  assert.equal((await outage.api.status()).health, 'offline');
});

test('inbox reads and commands cross the bridge, and a refusal keeps the session', async () => {
  const item = 'campaign_approval:camp_1'; const decide = '/web/api/inbox/campaign_approval%3Acamp_1/decide';
  const decision = { action: 'approve', subject_digest: 'd'.repeat(64), expected_revision: 3 };
  const { api, calls, table, visits, connect } = harness({ '/web/api/projects/p1/inbox': () => json({ items: [] }), [decide]: () => json({ item_id: item }) });
  const { id } = await connect();
  assert.deepEqual(await api.ownerInbox(id, 'p1', { limit: 1 }), { ok: true, value: { items: [] } });
  assert.equal(calls.at(-1).path, '/web/api/projects/p1/inbox?include_snoozed=false&limit=1');
  assert.equal((await api.decideInboxItem(id, item, decision, 'key-1')).ok, true);
  assert.equal(calls.at(-1).headers['Idempotency-Key'], 'key-1'); assert.deepEqual(JSON.parse(calls.at(-1).body), decision);
  for (const [status, code] of [[403, null], [409, 'item_changed'], [409, 'module_disabled_on_server']]) {
    table[decide] = () => json({ detail: 'PRIVATE_TEXT', ...(code ? { code } : {}) }, status);
    assert.deepEqual(await api.decideInboxItem(id, item, decision, 'key-1'), { ok: false, status, code, sent: true });
    assert.equal((await api.status()).id, id);
  }
  await assert.rejects(api.ownerInbox('other', null), /another context/); assert.deepEqual(visits, []);
});

test('agent memory and shared contexts cross the bridge from the reduced replies of the web server', async () => {
  const at = '2030-01-01T00:00:00Z'; const memory = '/web/api/projects/p1/memory-records'; const shared = '/web/api/projects/p1/agent-contexts';
  const { api, calls, table, visits, connect } = harness({ [memory]: () => json({ total: 2, quota_warning: false, quota: { active_records: 1, max_records: 2000, by_kind: { fact: { active_records: 1 } } }, records: [{ project_id: 'p1', updated_at: at }] }),
    [shared]: () => json({ contexts: [{ project_id: 'p1', created_at: at, classification: 'public', artifact: true }, { project_id: 'p1', created_at: at, classification: 'project', artifact: false }] }) });
  const { id } = await connect();
  assert.deepEqual(await api.agentMemoryCounts(id, 'p1', 'unpinned'), { ok: true, value: { total: 2, active: 1, max_active: 2000, near_limit: false, by_kind: { fact: 1 }, newest_at: at } });
  assert.equal(calls.at(-1).path, `${memory}?pinned=false&limit=1`);
  assert.deepEqual((await api.agentContextFacts(id, 'p1', { offset: 0, limit: 40 })).value.contexts, [{ created_at: at, classification: 'public', artifact: true }, { created_at: at, classification: 'project', artifact: false }]);
  assert.equal(calls.at(-1).path, `${shared}?offset=0&limit=40`);
  for (const next_offset of [null, 40]) { table[shared] = () => json({ contexts: [], next_offset }); assert.deepEqual(await api.agentContextFacts(id, 'p1', { offset: 0, limit: 40 }), { ok: true, value: { contexts: [], next_offset } }); }
  table[shared] = () => json({}); await assert.rejects(api.agentContextFacts(id, 'p1'), /usable shared contexts/);
  for (const status of [403, 404, 408]) {
    table[memory] = () => json({ detail: 'PRIVATE_TEXT' }, status);
    assert.deepEqual(await api.agentMemoryCounts(id, 'p1', 'pinned'), { ok: false, status, code: null, sent: true }); assert.equal((await api.status()).id, id);
  }
  await assert.rejects(api.agentMemoryCounts('other', 'p1', 'pinned'), /another context/); assert.deepEqual(visits, []);
});

test('approving a campaign whose module is disabled on the server says who can enable it', async () => {
  const { api, connect } = harness({ '/web/api/campaigns/c1/approve': () => json({ code: 'module_disabled_on_server', detail: 'PRIVATE_TEXT' }, 409) });
  const { id } = await connect();
  await assert.rejects(api.approveCampaign(id, 'c1', { expected_revision: 1, expected_spec_digest: 'a'.repeat(64) }, 'key-1'),
    { message: 'This campaign needs a domain module that is not enabled on this server. The owner can enable it on the Modules page, then try again.' });
  assert.equal((await api.status()).id, id);
});

test('the readiness card gets only the module of a campaign, and the HTTP status of a refusal', async () => {
  const path = '/web/api/campaigns/c1'; const digest = 'd'.repeat(64);
  const { api, calls, table, connect } = harness({ [path]: () => json({ id: 'c1', project_id: 'p1', spec_digest: digest, attempts: ['PRIVATE_TEXT'], spec: { module_id: 'tessera.robotics', stages: [] } }) });
  const { id } = await connect();
  assert.deepEqual(await api.campaignModule(id, 'c1'), { id: 'c1', project_id: 'p1', spec_digest: digest, spec: { module_id: 'tessera.robotics' } });
  assert.deepEqual([calls.at(-1).method, calls.at(-1).path], ['GET', path]);
  for (const status of [404, 408, 503]) {
    table[path] = () => json({ detail: 'PRIVATE_TEXT' }, status);
    await assert.rejects(api.campaignModule(id, 'c1'), error => error.httpStatus === status && !error.message.includes('PRIVATE_TEXT'));
    assert.equal((await api.status()).id, id);
  }
});

// The real servers' recorded replies, through the real bridge, desktop ControlConnection and
// sign-in page. tests/test_web_mobile_contract_fixtures.py records them and fails when they change.
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import test from 'node:test';
import { ControlConnection } from '../../desktop/connection.mjs';
import { createAdapterFetch, createBridge, SENTINEL_ENDPOINT } from '../bridge-core.mjs';
import { page, TOKEN } from './support/login-page.mjs';

const { responses } = JSON.parse(readFileSync(new URL('./fixtures/control-responses.json', import.meta.url), 'utf8'));
const STALE_CSRF = 'CSRF token is missing or wrong.';
const TOO_LARGE = 'Control response is too large.';
const UNKNOWN_OUTCOME = /^Command outcome is unknown\./;
const replayed = new Set();

function recorded(name) {
  const { status, headers, json, text } = responses[name];
  replayed.add(name);
  return new Response(text ?? JSON.stringify(json), { status, headers });
}
/** The requests that got this reply, as the page sends them. The recorder checks that the web
 * server relays the control plane's replies unchanged. */
const linesOf = name => {
  const { server, requests } = responses[name];
  return server === 'control' ? requests.map(request => request.replace(' /', ' /web/api/')) : requests;
};
const lineOf = name => linesOf(name)[0];

/** A page whose server gives recorded replies, and each only to a request that really got it. */
function replay() {
  const sent = []; const visits = []; const table = new Map();
  /** Answer one request line with these replies in turn; the last one repeats. */
  const on = (line, ...names) => {
    for (const name of names) assert.ok(linesOf(name).includes(line), `${name} was not recorded for ${line}`);
    table.set(line, names);
  };
  const answer = (...names) => { for (const name of names) on(lineOf(name), name); };
  answer('web_session', 'me', 'recovery', 'projects_empty', 'project_created');
  const { api, link } = createBridge({ ControlConnection, origin: 'https://tessera.example.test',
    navigate: path => visits.push(path), saveBlob() {},
    fetchImpl: async (path, init) => {
      const line = `${init.method} ${path}`;
      const names = table.get(line);
      assert.ok(names, `not a recorded request: ${line}`);
      sent.push({ line, headers: init.headers, body: init.body });
      return recorded(names.length > 1 ? names.shift() : names[0]);
    } });
  return { api, link, sent, visits, on, answer, count: line => sent.filter(call => call.line === line).length,
    connect: () => api.connect({ name: 'Personal workspace', endpoint: 'http://ignored.example' }) };
}
async function connected() {
  const made = replay();
  const { id } = await made.connect();
  made.sent.length = 0;
  return { ...made, id, health: async () => (await made.api.status())?.health ?? 'disconnected' };
}
const messageOf = work => work.then(() => assert.fail('must be refused'), error => error.message);
const PROJECTS = lineOf('projects_empty');
const CREATE = lineOf('project_created');
const RECOVERY = lineOf('recovery');

test('the page connects with the recorded session and identity, and an empty list is empty', async () => {
  const { api, connect, answer } = replay();
  const state = await connect();
  const { me } = responses;
  assert.deepEqual([state.principalId, state.organizationId, state.role, state.kind, state.projectId, state.health],
    [me.json.principal_id, me.json.org_id, 'human', 'local_owner', null, 'online']);
  assert.deepEqual(await api.projects(state.id), { projects: [] });
  answer('projects', 'tasks_empty');
  const [project] = (await api.projects(state.id)).projects;
  assert.deepEqual(await api.tasks(state.id, project.id), { tasks: [] });
  assert.deepEqual(await api.recovery(state.id), responses.recovery.json);
  assert.deepEqual(await api.createProject(state.id, { name: 'A' }, 'key-1'), project);
  assert.equal((await api.status()).health, 'online');
});

test('a page without a session goes to sign-in', async () => {
  const { connect, on, visits } = replay();
  on(lineOf('web_session'), 'web_signed_out');
  assert.equal(await connect(), null);
  assert.deepEqual(visits, ['/login']);
});

test('a control plane that refuses the first request leaves no connection', async () => {
  for (const [name, pattern, leaves] of [
    ['revoked', /\(401\)/, ['/login#expired']], ['web_untrusted_host', /\(400\)/, []],
    ['not_ready', /not ready \(503\)/, []], ['web_unavailable', /^Control plane unavailable\. Check that the service is running and the endpoint is reachable, then retry\.$/, []],
  ]) {
    const { api, connect, on, visits } = replay();
    on(lineOf('me'), name);
    assert.match(await messageOf(connect()), pattern, name);
    assert.equal(await api.status(), null, name);
    assert.deepEqual(visits, leaves, name);
  }
});

test('an ended session returns to sign-in, whichever server ended it', async () => {
  for (const name of ['revoked', 'web_signed_out']) {
    const { api, id, link, on, visits, health } = await connected();
    on(RECOVERY, name);
    assert.match(await messageOf(api.recovery(id)), /\(401\)/);
    assert.equal(await health(), 'disconnected');
    assert.equal(await link.probe(), 'expired');
    assert.deepEqual(visits, ['/login#expired'], name);
  }
});

test('an outage shows as offline, and the next good reply as online', async () => {
  for (const [name, pattern] of [['not_ready', /not ready \(503\)/], ['web_unavailable', /^Control plane unavailable\. Check that the service is running and the endpoint is reachable, then retry\.$/]]) {
    const { api, id, link, on, visits, health } = await connected();
    on(RECOVERY, name, name, 'recovery');
    assert.match(await messageOf(api.recovery(id)), pattern);
    assert.equal(await health(), 'offline', name);
    assert.equal(await link.probe(), 'offline', name);
    assert.equal(await link.probe(), 'online', name);
    assert.deepEqual(visits, []);
  }
});

test('only a command that got no answer has an unknown outcome, and none is sent twice', async () => {
  for (const [name, pattern, health] of [
    ['web_unavailable', UNKNOWN_OUTCOME, 'offline'],
    ['not_ready', /not ready \(503\)/, 'offline'],
    ['web_too_large', /\(502\).*command history/, 'online'],
    ['conflict', /\(409\).*No stale approval was applied/, 'online'],
    ['invalid', /\(422\).*form fields/, 'online'],
    ['forbidden_command', /\(403\).*No approval was inferred/, 'disconnected'],
  ]) {
    const page = await connected();
    page.on(CREATE, name);
    const message = await messageOf(page.api.createProject(page.id, { name: 'A' }, 'key-1'));
    assert.match(message, pattern, name);
    assert.equal(UNKNOWN_OUTCOME.test(message), name === 'web_unavailable', name);
    assert.equal(await page.health(), health, name);
    assert.equal(page.sent.length, 1, name);
    assert.deepEqual(page.visits, [], name);
  }
});

test('a refused read keeps the connection, except for a 403', async () => {
  const { api, id, answer, on, health } = await connected();
  answer('unknown_project');
  assert.match(await messageOf(api.tasks(id, 'project_missing')), /\(404\)/);
  assert.equal(await health(), 'online');
  answer('forbidden');
  assert.match(await messageOf(api.operatorHealth(id)), /\(403\).*project\/action scope/);
  assert.equal(await health(), 'disconnected');
});

test('a route that the web server does not offer is a plain refusal', async () => {
  // No page method asks for such a route, so this goes through the transport alone.
  const lines = []; let expired = 0;
  const send = createAdapterFetch({ csrf: () => 'csrf-0001', onUnauthorized: () => { expired++; },
    fetchImpl: async (path, init) => { lines.push(`${init.method} ${path}`); return recorded('web_route_refused'); } });
  assert.equal((await send(`${SENTINEL_ENDPOINT}/health/live`)).status, 404);
  assert.deepEqual([lines, expired], [linesOf('web_route_refused'), 0]);
});

test('an oversized reply is an error of one request, not an outage', async () => {
  assert.equal(responses.web_too_large.json.detail, TOO_LARGE);
  assert.equal(responses.web_too_large.status, responses.web_unavailable.status, 'only the detail tells them apart');
  const { api, id, on, health } = await connected();
  on(RECOVERY, 'web_too_large');
  assert.match(await messageOf(api.recovery(id)), /\(502\)/);
  assert.equal(await health(), 'online');
});

test('the recorded CSRF refusal is recovered from, once, without a second command key', async () => {
  assert.equal(responses.web_stale_csrf.json.detail, STALE_CSRF);
  const { api, id, sent, on, count, visits, health } = await connected();
  on(CREATE, 'web_stale_csrf', 'project_created');
  assert.equal((await api.createProject(id, { name: 'A' }, 'key-1')).id, responses.project_created.json.id);
  assert.deepEqual(sent.map(call => call.line), [CREATE, lineOf('web_session'), lineOf('me'), CREATE]);
  assert.deepEqual([sent[0].body, sent[0].headers['Idempotency-Key']], [sent[3].body, sent[3].headers['Idempotency-Key']]);
  assert.equal(await health(), 'online');
  on(PROJECTS, 'web_stale_csrf');
  assert.match(await messageOf(api.projects(id)), /\(403\)/);
  assert.equal(count(PROJECTS), 2);
  assert.equal(await health(), 'disconnected');
  assert.deepEqual(visits, []);
});

test('a CSRF refusal of an ended session returns to sign-in', async () => {
  const { api, id, on, visits, count } = await connected();
  on(CREATE, 'web_stale_csrf');
  on(lineOf('web_session'), 'web_signed_out');
  assert.match(await messageOf(api.createProject(id, { name: 'A' }, 'key-1')), /\(401\)/);
  assert.deepEqual(visits, ['/login#expired']);
  assert.equal(count(CREATE), 1);
});

test('signing out accepts the recorded confirmation', async () => {
  const { api, answer, visits, health } = await connected();
  answer('web_signed_out_by_choice');
  await api.disconnect();
  assert.equal(await health(), 'disconnected');
  assert.deepEqual(visits, ['/login']);
});

test('the sign-in page shows the server\'s reason and keeps to its wait', async t => {
  t.mock.timers.enable({ apis: ['setTimeout'] });
  let name;
  const { nodes, state, submit } = await page(t, { login: async () => recorded(name) });
  for (name of ['web_login_refused', 'web_login_unavailable', 'web_login_rate_limited']) {
    nodes['login-token'].value = TOKEN;
    await submit();
    assert.equal(nodes['login-message'].textContent, responses[name].json.detail);
    assert.equal(nodes['login-submit'].disabled, name === 'web_login_rate_limited', name);
    assert.equal(state.replaced, null);
  }
  t.mock.timers.tick(Number(responses.web_login_rate_limited.headers['retry-after']) * 1000);
  assert.equal(nodes['login-submit'].disabled, false);
  name = 'web_login';
  nodes['login-token'].value = TOKEN;
  await submit();
  assert.equal(state.replaced, '/');
});

test('every recorded reply that a page can get was replayed', () => {
  // The mobile suite covers these. A page never calls the first two routes, and the web server
  // always sends the control plane a bearer token it has accepted, its own Host and no Origin.
  const elsewhere = ['live', 'web_is_not_control', 'missing_bearer', 'bad_bearer', 'browser_origin', 'untrusted_host'].sort();
  assert.deepEqual(Object.keys(responses).filter(name => !replayed.has(name)).sort(), elsewhere);
});

import assert from 'node:assert/strict';
import { createHash } from 'node:crypto';
import { mkdtempSync, readFileSync, rmSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { dirname, join } from 'node:path';
import { fileURLToPath } from 'node:url';
import vm from 'node:vm';
import { test } from 'node:test';
import { saveReleasedArtifact } from '../artifact-save.mjs';
import { ControlConnection } from '../connection.mjs';
import { openSignInWindow } from '../mcp-sign-in.mjs';
import { safeIpcError, validateInboxArguments, validateSender, validateTradingArguments } from '../ipc-policy.mjs';
import contract from '../ipc-contract.cjs';
import { validateProtectedRequest } from '../protected-secrets.mjs';

const json = value => new Response(JSON.stringify(value));
const body = { kind: 'direction', scope: { type: 'research_program', study_id: 'study_1' } };

test('admin bridge is typed, sender/context fenced, rejects value fields before transport', async () => {
  const f = await fixture(() => json({ records: [], provider_enabled: false }));
  await f.bridge.adminWorkspace('one', 'project_1', { offset: 0, limit: 100 });
  const create = { expected_revision: 0, spec: { kind: 'secret', backend: 'fake', purpose: 'salad_management', provider: 'salad', audience: 'server_proxy', expires_at: '2030-01-01T00:00:00Z' } };
  await f.bridge.adminCreate('one', 'project_1', create, 'admin-key');
  assert.equal(f.calls[0].url, 'http://127.0.0.1:8765/admin/projects/project_1/records?offset=0&limit=100');
  assert.equal(f.calls[1].headers['Idempotency-Key'], 'admin-key');
  assert.deepEqual(JSON.parse(f.calls[1].body), create);
  await assert.rejects(f.bridge.adminCreate('one', 'project_1', { ...create, spec: { ...create.spec, value: 'PRIVATE_SENTINEL' } }, 'forbidden'), /Invalid administration metadata/);
  await assert.rejects(f.bridge.adminCommand('one', 'project_1', 'record_1', { expected_revision: 1, action: 'secret.read' }, 'forbidden'), /Invalid administration metadata/);
  await assert.rejects(f.bridge.adminCreate('stale', 'project_1', create, 'key'), /another context/);
  await assert.rejects(f.bridge.adminWorkspace('one', '../other'), /identifier/);
  f.connection.disconnect();
  await assert.rejects(f.bridge.adminWorkspace('one', 'project_1'), /another context/);
  assert.equal(f.calls.length, 2);
  assert.doesNotMatch(JSON.stringify(f.calls), /PRIVATE_SENTINEL/);
  assert.equal(f.bridge.secretRead, undefined);
  assert.equal(f.bridge.secretImport, undefined);
});

test('admin old-generation responses are discarded and remote APIs are exposed in preload', async () => {
  let finish;
  const f = await fixture(() => new Promise(resolve => { finish = resolve; }));
  const pending = f.bridge.adminWorkspace('one', 'project_1');
  await f.connect('two');
  finish(json({ records: [{ id: 'old-context' }] }));
  await assert.rejects(pending, /Connection changed/);
  for (const method of ['remoteExecutions', 'remoteExecution', 'remoteExecutionCommand']) assert.equal(typeof f.bridge[method], 'function');
  assert.equal(f.calls.length, 1);
});

test('autonomy bridge is scoped read-only and has no effect operation', async () => {
  const f = await fixture(() => json({ sessions: [] }));
  assert.deepEqual(await f.bridge.autonomySessions('one', 'task_1'), { sessions: [] });
  assert.equal(f.calls[0].url, 'http://127.0.0.1:8765/tasks/task_1/autonomy-sessions');
  assert.equal(f.calls[0].method, 'GET');
  await assert.rejects(f.bridge.autonomySessions('wrong', 'task_1'), /another context/);
  await assert.rejects(f.bridge.autonomySessions('one', '../host'), /identifier/);
  assert.equal(f.bridge.startAutonomyAction, undefined);
  assert.equal(f.calls.length, 1);
});

const signInSession = partition => ({ partition, cleared: 0, events: {}, cookies: { stored: [], async set(cookie) { this.stored.push(cookie); } },
  setPermissionRequestHandler(handler) { this.request = handler; }, setPermissionCheckHandler(handler) { this.check = handler; },
  on(name, listener) { this.events[name] = listener; }, async clearStorageData() { this.cleared += 1; } });
const signInContents = () => ({ events: {}, on(name, listener) { this.events[name] = listener; }, setWindowOpenHandler(handler) { this.open = handler; } });

async function fixture(respond = () => json({ id: 'review_1' }), nativeHelper = async () => ({ state: 'active', version: 1, providerEnabled: false }), dialog = {}, identity = {}) {
  const calls = []; const opened = []; const sessions = [];
  const connection = new ControlConnection(async (url, options) => {
    if (url.endsWith('/me')) return json({ principal_id: 'human', org_id: 'org', ...identity });
    calls.push({ url, ...options });
    return respond(url, options);
  });
  const connect = id => connection.connect({ id, name: id, endpoint: 'http://127.0.0.1:8765', token: 'x'.repeat(43) });
  await connect('one');
  const handlers = new Map();
  const frame = { url: 'tessera://app/index.html' };
  const contents = { mainFrame: frame, setWindowOpenHandler() {}, on() {}, once() {} };
  let event = { sender: contents, senderFrame: frame };
  let ready;
  // Execute the real entrypoint and registration loop, replacing only Electron
  // and native boundaries. No copied handler table or surrogate dispatcher.
  const source = readFileSync(new URL('../main.mjs', import.meta.url), 'utf8')
    .replace(/^import .*;\n/gm, '')
    .replaceAll('import.meta.url', JSON.stringify(new URL('../main.mjs', import.meta.url).href));
  vm.runInNewContext(source, {
    dirname, fileURLToPath, contract, safeIpcError, validateInboxArguments, validateSender, validateTradingArguments, validateProtectedRequest, saveReleasedArtifact, dialog, runProtectedHelper: nativeHelper, openSignInWindow,
    ControlConnection: class { constructor() { return connection; } },
    NamespaceLifecycle: class {},
    app: { enableSandbox() {}, whenReady: () => ({ then: callback => { ready = Promise.resolve().then(callback); } }), on() {} },
    protocol: { registerSchemesAsPrivileged() {}, handle() {} },
    session: { defaultSession: { setPermissionRequestHandler() {}, setPermissionCheckHandler() {} },
      fromPartition: partition => { const made = signInSession(partition); sessions.push(made); return made; } },
    ipcMain: { handle: (name, handler) => handlers.set(name, handler) },
    BrowserWindow: class {
      constructor(options) {
        this.options = options; this.events = {};
        if (options.webPreferences.session) { this.webContents = signInContents(); opened.push(this); } else this.webContents = contents;
      }
      on(name, listener) { this.events[name] = listener; }
      setTitle(title) { this.title = title; }
      loadURL(url) { this.url = url; }
    },
    join: (...parts) => parts.join('/'), process: { env: {} },
  }, { filename: 'main.mjs' });
  await ready;
  let bridge;
  vm.runInNewContext(readFileSync(new URL('../preload.cjs', import.meta.url), 'utf8'), {
    require: name => {
      assert.equal(name, 'electron');
      return {
        contextBridge: { exposeInMainWorld: (_name, value) => { bridge = value; } },
        ipcRenderer: { invoke: (name, ...args) => handlers.get(name)(event, ...args) },
      };
    },
  }, { filename: 'preload.cjs' });
  return { bridge, calls, opened, sessions, connection, connect, setEvent: value => { event = value; } };
}

test('protected enrollment uses actual sender/context dispatcher and cancels on project switch', async () => {
  const request = { project_id: 'project_1', record_id: 'admin_' + 'a'.repeat(32), expected_revision: 2, enrollment_id: 'b'.repeat(32), operation: 'enroll' };
  let release, signal;
  const f = await fixture(() => json({ revision: 2, enrollment_id: request.enrollment_id, spec: { backend: 'os_keychain' } }),
    options => { signal = options.signal; return new Promise(resolve => { release = resolve; }); });
  await assert.rejects(f.bridge.protectedSecret('one', request), /context changed/);
  await f.bridge.secretContext('one', 'project_1');
  await assert.rejects(f.bridge.protectedSecret('stale', request), /another context/);
  await assert.rejects(f.bridge.protectedSecret('one', { ...request, value: 'PRIVATE_SENTINEL' }));
  const pending = f.bridge.protectedSecret('one', request);
  while (!release) await new Promise(resolve => setImmediate(resolve));
  await assert.rejects(f.bridge.protectedSecret('one', request), /already in progress/);
  await f.bridge.secretContext('one', 'project_2');
  assert.equal(signal.aborted, true);
  release({ state: 'active' }); await assert.rejects(pending, /Connection changed/);
  assert.doesNotMatch(JSON.stringify(f.calls), /PRIVATE_SENTINEL/);
  f.setEvent({ sender: {}, senderFrame: { url: 'tessera://app/index.html' } });
  await assert.rejects(f.bridge.protectedSecret('one', request), /Untrusted/);
});

test('real preload/main dispatcher strips only connection ID for programContext and createDecision', async () => {
  const f = await fixture(url => json(url.includes('program-context') ? { study_id: 'study_1' } : { id: 'review_1' }));
  assert.deepEqual(await f.bridge.programContext('one', 'study_1'), { study_id: 'study_1' });
  assert.deepEqual(await f.bridge.createDecision('one', body, 'review-command'), { id: 'review_1' });
  assert.equal(f.calls[0].url, 'http://127.0.0.1:8765/interaction/studies/study_1/program-context');
  assert.equal(f.calls[0].method, 'GET');
  assert.equal(f.calls[1].url, 'http://127.0.0.1:8765/interaction/decisions');
  assert.equal(f.calls[1].method, 'POST');
  assert.deepEqual(JSON.parse(f.calls[1].body), body);
  assert.equal(f.calls[1].headers['Idempotency-Key'], 'review-command');
  await assert.rejects(f.bridge.createDecision('one', body), /explicit command identifier/);
  assert.equal(f.calls.length, 2);
});

test('dispatcher rejects wrong, missing, stale and disconnected connection IDs before transport', async () => {
  const f = await fixture();
  for (const id of ['wrong', undefined]) {
    await assert.rejects(f.bridge.programContext(id, 'study_1'), /another context/);
    await assert.rejects(f.bridge.createDecision(id, body, 'key'), /another context/);
  }
  await f.connect('two');
  await assert.rejects(f.bridge.programContext('one', 'study_1'), /another context/);
  await assert.rejects(f.bridge.createDecision('one', body, 'key'), /another context/);
  f.connection.disconnect();
  await assert.rejects(f.bridge.programContext('two', 'study_1'), /another context/);
  await assert.rejects(f.bridge.createDecision('two', body, 'key'), /another context/);
  assert.equal(f.calls.length, 0);
});

for (const method of ['programContext', 'createDecision']) {
  test(`${method} response from an old generation cannot cross the dispatcher`, async () => {
    let finish;
    const f = await fixture(() => new Promise(resolve => { finish = resolve; }));
    const args = method === 'programContext' ? ['study_1'] : [body, 'key'];
    const pending = f.bridge[method]('one', ...args);
    // Even reusing the ID cannot let an in-flight old generation return data.
    await f.connect('one');
    finish(json({ id: 'stale' }));
    await assert.rejects(pending, /Connection changed/);
    assert.equal(f.calls.length, 1);
    assert.equal(f.connection.status().health, 'online');
  });
}

for (const failure of ['lost response', 'invalid JSON']) {
  test(`unknown decision outcome (${failure}) is not retried; explicit retry preserves body/key`, async () => {
    let failed = false;
    const f = await fixture(() => {
      if (failed) return json({ id: 'review_1' });
      failed = true;
      if (failure === 'lost response') throw new Error('private transport details');
      return new Response('not JSON');
    });
    await assert.rejects(f.bridge.createDecision('one', body, 'same-key'), /Command outcome is unknown/);
    assert.equal(f.calls.length, 1);
    assert.deepEqual(await f.bridge.createDecision('one', body, 'same-key'), { id: 'review_1' });
    assert.equal(f.calls[0].body, f.calls[1].body);
    assert.equal(f.calls[0].headers['Idempotency-Key'], f.calls[1].headers['Idempotency-Key']);
  });
}

test('real dispatcher retains sender validation and request size limit', async () => {
  const f = await fixture();
  await assert.rejects(f.bridge.createDecision('one', { text: 'x'.repeat(128 * 1024) }, 'key'), /too large/);
  f.setEvent({ sender: {}, senderFrame: { url: 'tessera://app/index.html' } });
  await assert.rejects(f.bridge.programContext('one', 'study_1'), /Untrusted desktop message/);
  await assert.rejects(f.bridge.createDecision('one', body, 'key'), /Untrusted desktop message/);
  assert.equal(f.calls.length, 0);
});

test('operator surfaces cross the real dispatcher with sender and context fences and no bearer exposure', async () => {
  const f = await fixture(() => json({ ok: true }));
  const approval = { expected_revision: 1, expected_spec_digest: 'a'.repeat(64) };
  const calls = [['campaigns', 'p1', { offset: 0, limit: 50 }], ['recentCampaigns', 'p1', { offset: 0, limit: 50 }], ['campaign', 'camp_1'], ['campaignResultsDigest', 'camp_1'], ['campaignWaveDigest', 'p1', 'wave'],
    ['approveCampaign', 'camp_1', approval, 'key'], ['rejectCampaign', 'camp_1', { expected_revision: 1, reason: 'no' }, 'key'], ['cancelCampaign', 'camp_1', { expected_revision: 1, reason: 'no' }, 'key'],
    ['approvalDelegations', 'p1', {}], ['createApprovalDelegation', 'p1', { terms: { budget_ceiling_cents: 2, per_run_cap_cents: 1, allowed_providers: ['salad'] }, expires_at: '2027-01-01T00:00:00Z' }, 'key'],
    ['revokeApprovalDelegation', 'deleg_1', { expected_revision: 1 }, 'key'], ['unattendedAuthority', 'p1'], ['pendingCampaigns', 'deleg_1', {}],
    ['hostedAgents', 'p1'], ['hostedAgent', 'p1', 'chem'], ['agentQuestions', 'p1'], ['answerAgentQuestion', 'p1', 'run', 'q', { answer: 'yes' }, 'key'], ['sayToAgent', 'p1', 'chem', { text: 'hi' }, 'key'],
    ['pauseAgent', 'p1', 'chem', { reason: 'r' }, 'key'], ['resumeAgent', 'p1', 'chem', { reason: 'r' }, 'key'], ['stopAgent', 'p1', 'chem', { reason: 'r' }, 'key'],
    ['agentLog', 'p1', 'chem', { after: 0 }], ['operatorHealth']];
  for (const [method, ...args] of calls) {
    assert.deepEqual(await f.bridge[method]('one', ...args), { ok: true }, method);
    await assert.rejects(f.bridge[method]('stale', ...args), /another context/, method);
  }
  assert.equal(f.calls.length, calls.length);
  assert.doesNotMatch(JSON.stringify(await f.bridge.status()), /x{43}/);
  f.setEvent({ sender: {}, senderFrame: { url: 'tessera://app/index.html' } });
  for (const [method, ...args] of calls) await assert.rejects(f.bridge[method]('one', ...args), /Untrusted/, method);
  assert.equal(f.calls.length, calls.length);
});

test('agent memory and shared contexts cross the real dispatcher as facts only, with both fences', async () => {
  const text = { title: 'PRIVATE', body: 'PRIVATE' }; const at = '2030-01-01T00:00:00Z';
  const f = await fixture(url => json(url.includes('/agent-contexts') ? { contexts: [{ id: 'PRIVATE', project_id: 'p1', classification: 'public', created_at: at, ...text }], next_offset: 40 }
    : { records: [{ project_id: 'p1', updated_at: at, ...text }], total: 1, quota: { active_records: 1, by_kind: {} } }));
  const calls = [['agentMemoryCounts', 'p1', 'pinned'], ['agentContextFacts', 'p1', { offset: 0, limit: 40 }]];
  for (const [method, ...args] of calls) {
    const reply = await f.bridge[method]('one', ...args); assert.equal(reply.ok, true); assert.match(JSON.stringify(reply), /2030-01-01/); if (method === 'agentContextFacts') assert.equal(reply.value.next_offset, 40); assert.doesNotMatch(JSON.stringify(reply), /PRIVATE/);
    assert.equal(f.calls.at(-1).method, 'GET'); await assert.rejects(f.bridge[method]('stale', ...args), /another context/, method);
  }
  f.setEvent({ sender: {}, senderFrame: { url: 'tessera://app/index.html' } });
  for (const [method, ...args] of calls) await assert.rejects(f.bridge[method]('one', ...args), /Untrusted/, method);
  assert.equal(f.calls.length, calls.length);
});

test('a filesystem failure crosses the real dispatcher without its local path', async () => {
  const directory = mkdtempSync(join(tmpdir(), 'tessera-dispatch-'));
  try {
    const content = Buffer.from('artifact');
    const f = await fixture(() => new Response(content, { headers: {
      'x-tessera-artifact-sha256': createHash('sha256').update(content).digest('hex') } }), undefined,
    { showSaveDialog: async () => ({ canceled: false, filePath: join(directory, 'missing', 'result.bin') }) });
    await assert.rejects(f.bridge.saveReleasedArtifact('one', 'manifest_1', 'artifact_1'), error => {
      assert.equal(error.message, 'The file could not be read or written (ENOENT). Check its permissions and location, then try again.');
      return true;
    });
    assert.equal(f.calls.length, 1);
  } finally { rmSync(directory, { recursive: true, force: true }); }
});

test('Trading results cross the real dispatcher with their refusal code, fences and argument rules', async () => {
  const proposal = `smp_${'0'.repeat(32)}`; const decision = { expected_digest: 'a'.repeat(64) };
  let reply = () => json({ mode: 'paper' });
  const f = await fixture(() => reply());
  const refuse = (status, body) => { reply = () => new Response(JSON.stringify(body), { status }); };
  const plain = value => JSON.parse(JSON.stringify(value));
  assert.deepEqual(plain(await f.bridge.tradingSummary('one')), { ok: true, value: { mode: 'paper' } });
  refuse(409, { detail: 'PRIVATE_SENTINEL', code: 'trading_module_disabled' });
  assert.deepEqual(plain(await f.bridge.tradingSummary('one')), { ok: false, status: 409, code: 'trading_module_disabled', sent: true });
  refuse(409, { detail: 'PRIVATE_SENTINEL', code: 'restore_hold_active' });
  assert.deepEqual(plain(await f.bridge.tradingRunBuild('one', proposal, decision, 'build-key')), { ok: false, status: 409, code: 'restore_hold_active', sent: true });
  assert.equal(f.calls.at(-1).headers['Idempotency-Key'], 'build-key');
  refuse(403, { detail: 'PRIVATE_SENTINEL', code: 'owner_route_denied' });
  assert.deepEqual(plain(await f.bridge.tradingApprovePolicy('one', proposal, decision, 'key')), { ok: false, status: 403, code: 'owner_route_denied', sent: true });
  assert.equal((await f.bridge.status()).id, 'one');
  const before = f.calls.length;
  await assert.rejects(f.bridge.tradingSummary('stale'), /another context/);
  await assert.rejects(f.bridge.tradingSummary('one', { mode: 'live' }), /Unsupported Trading request/);
  await assert.rejects(f.bridge.tradingSecmasterProposal('one', '../status'), /Invalid Trading proposal/);
  await assert.rejects(f.bridge.tradingRunBuild('one', proposal, decision), /explicit command identifier/);
  assert.equal(f.bridge.tradingRequest, undefined);
  f.setEvent({ sender: {}, senderFrame: { url: 'tessera://app/index.html' } });
  await assert.rejects(f.bridge.tradingSummary('one'), /Untrusted/);
  assert.equal(f.calls.length, before);
});

test('inbox commands cross the real dispatcher with their key, refusal, connection fence and argument rules', async () => {
  const item = 'campaign_approval:camp_1'; const decision = { action: 'approve', subject_digest: 'd'.repeat(64), expected_revision: 3 };
  let reply = () => json({ item_id: item }); const f = await fixture(() => reply());
  const plain = value => JSON.parse(JSON.stringify(value));
  assert.deepEqual(plain(await f.bridge.decideInboxItem('one', item, decision, 'inbox-key')), { ok: true, value: { item_id: item } });
  assert.equal(f.calls.at(-1).headers['Idempotency-Key'], 'inbox-key'); assert.deepEqual(JSON.parse(f.calls.at(-1).body), decision);
  reply = () => new Response(JSON.stringify({ detail: 'PRIVATE_SENTINEL' }), { status: 403 });
  assert.deepEqual(plain(await f.bridge.ownerInbox('one', null)), { ok: false, status: 403, code: null, sent: true });
  assert.equal((await f.bridge.status()).id, 'one');
  const before = f.calls.length;
  await assert.rejects(f.bridge.decideInboxItem('stale', item, decision, 'key'), /another context/);
  await assert.rejects(f.bridge.decideInboxItem('one', item, { ...decision, options: {} }, 'key'), /Invalid inbox decision/);
  await assert.rejects(f.bridge.decideInboxItem('one', item, decision), /explicit command identifier/);
  await assert.rejects(f.bridge.involvement('one', 'p1', {}, 'extra'), /Unsupported inbox request/);
  assert.equal(f.calls.length, before);
});

const person = { role: 'human', kind: 'human_session' };
const mcpFixture = (respond, identity = person) => fixture(respond, undefined, undefined, identity);
const digest = 'a'.repeat(64);
const mcpCalls = [
  ['listMcpConnectors', [], 'GET', '/mcp-connectors'],
  ['getMcpConnector', ['conn_1'], 'GET', '/mcp-connectors/conn_1'],
  ['createMcpConnector', [{ kind: 'catalog', catalog_key: 'linear' }, 'key'], 'POST', '/mcp-connectors'],
  ['admitMcpConnector', ['conn_1', { expected_revision: 1, expected_admission_digest: digest, acknowledge_data_flow: true }, 'key'], 'POST', '/mcp-connectors/conn_1/admit'],
  ['revokeMcpConnector', ['conn_1', { expected_revision: 1, reason: 'r' }, 'key'], 'POST', '/mcp-connectors/conn_1/revoke'],
  ['testMcpConnector', ['conn_1', {}, 'key'], 'POST', '/mcp-connectors/conn_1/test'],
  ['listMcpConnectorSnapshots', ['conn_1'], 'GET', '/mcp-connectors/conn_1/snapshots'],
  ['reviewMcpConnectorSnapshot', ['conn_1', 'snap_1', { decision: 'reject', expected_catalog_sha256: digest, reason: 'r' }, 'key'], 'POST', '/mcp-connectors/conn_1/snapshots/snap_1/review'],
  ['updateMcpConnectorToolPolicy', ['conn_1', { expected_revision: 1, tools: [{ upstream_name: 'search', effect_class: 'read_only', approval_rule: 'default' }] }, 'key'], 'PUT', '/mcp-connectors/conn_1/tool-policy'],
  ['listMcpConnections', [{ offset: 0, limit: 200 }], 'GET', '/mcp-connections?offset=0&limit=200'],
  ['createMcpConnection', [{ connector_id: 'conn_1', principal_kind: 'service_account', external_account_label: 'a' }, 'key'], 'POST', '/mcp-connections'],
  ['confirmMcpConnection', ['link_1', { expected_account_label: 'a' }, 'key'], 'POST', '/mcp-connections/link_1/confirm'],
  ['revokeMcpConnection', ['link_1', { reason: 'r' }, 'key'], 'POST', '/mcp-connections/link_1/revoke'],
  ['startMcpOAuth', ['conn_1', { principal_kind: 'user_delegated' }, 'key'], 'POST', '/mcp-connectors/conn_1/oauth/start'],
  ['confirmMcpOAuthFlow', ['flow_1', { expected_account_label: 'a' }, 'key'], 'POST', '/mcp-oauth-flows/flow_1/confirm'],
  ['listProjectMcpGrants', ['p1', { offset: 0, limit: 200 }], 'GET', '/projects/p1/mcp-grants?offset=0&limit=200'],
  ['createProjectMcpGrant', ['p1', { agent_principal_id: 'agent_1', connection_id: 'link_1', tool_names: ['search'], max_effect_class: 'read_only', allow_unattended: false, max_calls_per_day: 5, expires_at: '2027-01-01T00:00:00Z' }, 'key'], 'POST', '/projects/p1/mcp-grants'],
  ['revokeProjectMcpGrant', ['p1', 'grant_1', { reason: 'r' }, 'key'], 'POST', '/projects/p1/mcp-grants/grant_1/revoke'],
  ['listProjectAgentToolApprovals', ['p1', { offset: 0, limit: 200 }], 'GET', '/projects/p1/agent-tool-approvals?offset=0&limit=200&status=pending'],
  ['decideProjectAgentToolApproval', ['p1', 'appr_1', { decision: 'deny', expected_args_sha256: digest }, 'key'], 'POST', '/projects/p1/agent-tool-approvals/appr_1/decide'],
  ['listProjectMcpCalls', ['p1', { offset: 0, limit: 100 }], 'GET', '/projects/p1/mcp-calls?offset=0&limit=100'],
];
test('every MCP handler crosses the real dispatcher with its arguments in order and both fences', async () => {
  const f = await mcpFixture(() => json({ ok: true }), { role: 'human', kind: 'local_owner' });
  const listed = contract.rendererMethods.filter(method => /mcp|toolApproval/i.test(method) && method !== 'openMcpOAuthUrl');
  assert.deepEqual(mcpCalls.map(([method]) => method).sort(), [...listed].sort(), 'every MCP method is covered');
  for (const [method, args, verb, path] of mcpCalls) {
    assert.deepEqual(await f.bridge[method]('one', ...args), { ok: true }, method);
    const call = f.calls.at(-1);
    assert.equal(call.method, verb, method); assert.equal(call.url, `http://127.0.0.1:8765${path}`, method);
    if (verb !== 'GET') {
      assert.deepEqual(JSON.parse(call.body), args.at(-2), method);
      assert.equal(call.headers['Idempotency-Key'], 'key', method);
    }
    await assert.rejects(f.bridge[method]('stale', ...args), /another context/, method);
  }
  assert.equal(f.calls.length, mcpCalls.length);
  f.setEvent({ sender: {}, senderFrame: { url: 'tessera://app/index.html' } });
  for (const [method, args] of mcpCalls) await assert.rejects(f.bridge[method]('one', ...args), /Untrusted/, method);
  assert.equal(f.calls.length, mcpCalls.length);
});

test('an enrolled person is refused by the root-owner MCP handlers only, before transport', async () => {
  const f = await mcpFixture(() => json({ ok: true })); const rootOnly = ['createMcpConnection', 'confirmMcpConnection', 'listProjectMcpCalls'];
  for (const [method, args] of mcpCalls) {
    if (rootOnly.includes(method)) await assert.rejects(f.bridge[method]('one', ...args), /Only the root owner .*Nothing was sent/, method);
    else await f.bridge[method]('one', ...args);
  }
  assert.equal(f.calls.length, mcpCalls.length - rootOnly.length);
});

test('an agent credential is refused by every MCP handler before transport and stays connected', async () => {
  const f = await mcpFixture(() => new Response('{}', { status: 403 }), { role: 'agent', kind: 'agent' });
  for (const [method, args] of mcpCalls) await assert.rejects(f.bridge[method]('one', ...args), /Nothing was sent/, method);
  assert.equal(f.calls.length, 0);
  assert.equal(f.connection.status().id, 'one');
});

const state = 'state-1';
const nonce = 'n'.repeat(43);
const cookieName = `tessera_mcp_sign_in_${createHash('sha256').update(state).digest('hex').slice(0, 16)}`;
const setCookie = `${cookieName}=${nonce}; HttpOnly; Max-Age=600; Path=/mcp-oauth/callback; SameSite=lax; Secure`;
const pin = 'https://login.example.com/authorize';
const callback = 'https://tessera.example.com/mcp-oauth/callback';
const signInUrl = (redirect = callback, base = pin) => `${base}?${new URLSearchParams({ client_id: 'c', redirect_uri: redirect, state })}`;

async function startedSignIn({ url = signInUrl(), cookies = [setCookie], record = {} } = {}) {
  const f = await mcpFixture(address => {
    if (!address.endsWith('/oauth/start')) return json({ connector_id: 'conn_1', oauth_authorization_endpoint: pin, ...record });
    const headers = new Headers(); for (const cookie of cookies) headers.append('Set-Cookie', cookie);
    return new Response(JSON.stringify({ flow_id: 'flow_1', authorization_url: url }), { headers });
  });
  const flow = await f.bridge.startMcpOAuth('one', 'conn_1', { principal_kind: 'user_delegated' }, 'key');
  return { ...f, flow };
}

test('a sign-in opens in an isolated window that holds the cookie of its start reply', async () => {
  const f = await startedSignIn({ cookies: ['other=1; Path=/', setCookie] });
  assert.doesNotMatch(JSON.stringify(f.flow), new RegExp(nonce), 'the renderer never sees the cookie');
  assert.equal((await f.bridge.openMcpOAuthUrl('one', 'conn_1', signInUrl())).opened, true);
  assert.equal(f.calls.at(-1).url, 'http://127.0.0.1:8765/mcp-connectors/conn_1', 'the pin is read by the main process');
  const [window] = f.opened; const [isolated] = f.sessions;
  assert.equal(window.url, signInUrl()); assert.doesNotMatch(window.url, new RegExp(nonce));
  assert.equal(window.options.webPreferences.session, isolated); assert.doesNotMatch(isolated.partition, /^persist:/);
  const { sandbox, contextIsolation, nodeIntegration, preload } = window.options.webPreferences;
  assert.deepEqual([sandbox, contextIsolation, nodeIntegration, preload], [true, true, false, undefined]);
  const [{ expirationDate, ...cookie }, ...others] = isolated.cookies.stored;
  assert.deepEqual(cookie, { url: callback, name: cookieName, value: nonce, path: '/mcp-oauth/callback', secure: true, httpOnly: true, sameSite: 'lax' });
  assert.ok(expirationDate > Date.now() / 1000 && expirationDate <= Date.now() / 1000 + 600); assert.deepEqual(others, []);
  assert.equal(isolated.check(), false); isolated.request(null, 'media', allowed => assert.equal(allowed, false));
  window.events.closed(); assert.equal(isolated.cleared, 1);
  await assert.rejects(f.bridge.openMcpOAuthUrl('one', 'conn_1', signInUrl()), /not the sign-in that was just started/, 'it opens once');
});

test('the sign-in window follows HTTPS and its own loopback callback only', async () => {
  const visits = (window, name, url) => { let stopped = false; window.webContents.events[name]({ url, preventDefault() { stopped = true; } }, url); return !stopped; };
  const loopback = 'http://127.0.0.1:8765/mcp-oauth/callback';
  const local = await startedSignIn({ url: signInUrl(loopback) }); await local.bridge.openMcpOAuthUrl('one', 'conn_1', signInUrl(loopback));
  assert.equal(local.sessions[0].cookies.stored[0].secure, false);
  const remote = await startedSignIn(); await remote.bridge.openMcpOAuthUrl('one', 'conn_1', signInUrl());
  for (const name of ['will-navigate', 'will-redirect']) {
    assert.equal(visits(remote.opened[0], name, 'https://sso.example.org/'), true);
    assert.equal(visits(local.opened[0], name, `${loopback}?state=s&code=c`), true);
    assert.equal(visits(remote.opened[0], name, `${loopback}?state=s&code=c`), false);
    for (const url of ['http://127.0.0.1:9/', 'http://login.example.com/', 'file:///etc/passwd', 'tessera://app/index.html', 'javascript:alert(1)']) assert.equal(visits(local.opened[0], name, url), false, url);
  }
  const [window] = remote.opened;
  assert.deepEqual(window.webContents.open({ url: 'https://login.example.com/' }), { action: 'deny' });
  window.webContents.events['did-navigate']({}, 'https://sso.example.org/login'); assert.equal(window.title, 'Sign in: sso.example.org');
});

test('a sign-in off the pinned origin, unbound or never started opens nothing', async () => {
  const refused = async (options, expected) => {
    const f = await startedSignIn(options);
    await assert.rejects(f.bridge.openMcpOAuthUrl('one', 'conn_1', f.flow.authorization_url), expected, JSON.stringify(options));
    assert.deepEqual(f.opened, []); assert.deepEqual(f.sessions, []);
  };
  for (const base of ['https://evil.example/authorize', 'https://login.example.com.evil.example/authorize', 'https://login.example.com@evil.example/authorize',
    'https://login.example.com:8443/authorize', 'http://login.example.com/authorize']) await refused({ url: signInUrl(callback, base) }, /Refused/);
  for (const endpoint of [null, '', 'nonsense']) await refused({ record: { oauth_authorization_endpoint: endpoint } }, /Invalid MCP authorization URL/);
  await refused({ record: { connector_id: 'conn_2' } }, /Invalid MCP authorization URL/);
  for (const cookies of [[], ['tessera_mcp_sign_in_0000000000000000=' + nonce], [`${cookieName}=short`]]) await refused({ cookies }, /did not bind this sign-in/);
  for (const redirect of ['http://tessera.example.com/mcp-oauth/callback', 'https://tessera.example.com/other', 'nonsense']) await refused({ url: signInUrl(redirect) }, /did not bind this sign-in/);

  const f = await startedSignIn(); const before = f.calls.length;
  await assert.rejects(f.bridge.openMcpOAuthUrl('one', 'conn_1', `${signInUrl()}&x=1`), /not the sign-in/);
  await assert.rejects(f.bridge.openMcpOAuthUrl('one', 'conn_2', signInUrl()), /not the sign-in/);
  await assert.rejects(f.bridge.openMcpOAuthUrl('stale', 'conn_1', signInUrl()), /another context/);
  await f.connect('one'); await assert.rejects(f.bridge.openMcpOAuthUrl('one', 'conn_1', signInUrl()), /not the sign-in/, 'a new connection forgets it');
  f.setEvent({ sender: {}, senderFrame: { url: 'tessera://app/index.html' } });
  await assert.rejects(f.bridge.openMcpOAuthUrl('one', 'conn_1', signInUrl()), /Untrusted/);
  assert.equal(f.calls.length, before); assert.deepEqual(f.opened, []);
});

test('a refused module or recent campaign read crosses the bridge with its HTTP status, and any other failure is an error', async () => {
  const reads = [bridge => bridge.listModules('one'), bridge => bridge.listProjectModules('one', 'p1'), bridge => bridge.recentCampaigns('one', 'p1', { offset: 0, limit: 50 }), bridge => bridge.campaignModule('one', 'camp_1')];
  for (const read of reads) {
    for (const status of [401, 403, 404]) {
      const f = await fixture(() => new Response(JSON.stringify({ detail: 'PRIVATE_SENTINEL' }), { status }));
      const reply = await read(f.bridge);
      assert.equal(reply.ok, false); assert.equal(reply.status, status);
      assert.deepEqual(Object.keys(reply).sort(), ['message', 'ok', 'status']); assert.doesNotMatch(reply.message, /PRIVATE_SENTINEL/);
    }
    for (const status of [409, 500, 503]) {
      const f = await fixture(() => new Response('{}', { status }));
      await assert.rejects(read(f.bridge), error => error.message.includes(`(${status})`));
    }
    const f = await fixture(() => json({ modules: [], id: 'camp_1' })); const reply = await read(f.bridge); assert.ok(reply.modules?.length === 0 || reply.id === 'camp_1');
    await assert.rejects(f.bridge.listModules('stale'), /another context/);
  }
});

test('the card reads only the module of a campaign, and the full campaign does not cross the bridge for it', async () => {
  const detail = spec => ({ id: 'camp_1', project_id: 'p1', spec_digest: 'd'.repeat(64), status: 'running', attempts: [{ secret: 'PRIVATE_SENTINEL' }], spec });
  const read = async body => (await fixture(() => json(body))).bridge.campaignModule('one', 'camp_1');
  const reply = spec => ({ id: 'camp_1', project_id: 'p1', spec_digest: 'd'.repeat(64), spec });
  assert.deepEqual(await read(detail({ module_id: 'tessera.robotics', stages: [{ env: 'PRIVATE_SENTINEL' }] })), reply({ module_id: 'tessera.robotics' }));
  assert.deepEqual(await read(detail({ stages: [] })), reply({ module_id: null }));
  for (const spec of [undefined, null, [], 'x']) assert.deepEqual(await read(detail(spec)), reply(null), 'an unusable spec is not one without a module');
});

test('a refused campaigns read stays an error without a status, and both campaign reads end a refused session', async () => {
  const page = { offset: 0, limit: 50 };
  for (const status of [401, 403, 404]) {
    const refuse = () => new Response('{}', { status });
    const old = await fixture(refuse);
    await assert.rejects(old.bridge.campaigns('one', 'p1', page), error => error.message.includes(`(${status})`) && error.httpStatus === undefined);
    const card = await fixture(refuse); assert.equal((await card.bridge.recentCampaigns('one', 'p1', page)).status, status);
    for (const f of [old, card]) {
      assert.equal(f.calls[0].url, 'http://127.0.0.1:8765/projects/p1/campaigns?offset=0&limit=50');
      assert.equal(await f.bridge.status() === null, status !== 404);
    }
  }
});

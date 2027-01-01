import assert from 'node:assert/strict';
import { test } from 'node:test';
import { ConnectionError, ControlConnection, OWNER_AUTOMATION_LABEL, normalizeEndpoint, validateMcpOAuthUrl } from '../connection.mjs';

const tokenA = 'a'.repeat(43);
const tokenB = 'b'.repeat(43);
const config = (id = 'one', token = tokenA) => ({ id, token, name: id, endpoint: `http://127.0.0.1:${id === 'one' ? 8765 : 8766}` });
const json = (body, status = 200) => new Response(JSON.stringify(body), { status });

test('API maximum token authenticates and rejected lengths never reach transport', async () => {
  let calls = 0;
  const connection = new ControlConnection(async () => { calls++; return json({ principal_id: 'human', org_id: 'org' }); });
  await connection.connect(config('one', 'a'.repeat(4096)));
  assert.equal(calls, 1);
  for (const length of [32, 42, 4097]) await assert.rejects(connection.connect(config('one', 'a'.repeat(length))), /credentials/);
  assert.equal(calls, 1);
});

test('safe status errors explain next actions without exposing response bodies', async () => {
  for (const [status, hint] of [[401, /Reconnect/], [403, /scope/], [409, /revision and history/], [422, /form fields/], [503, /readiness and schema/]]) {
    const connection = new ControlConnection(async url => url.endsWith('/me') ? json({ principal_id: 'human', org_id: 'org' }) : json({ detail: 'PRIVATE_SERVER_SENTINEL' }, status));
    await connection.connect(config());
    await assert.rejects(connection.projects(), error => {
      assert.match(error.message, hint); assert.doesNotMatch(error.message, /PRIVATE_SERVER_SENTINEL/); return true;
    });
  }
});

test('connection metadata never returns bearer credentials', async () => {
  const connection = new ControlConnection(async () => json({ principal_id: 'human', org_id: 'org', role: 'human' }));
  const status = await connection.connect(config());
  assert.equal(status.organizationId, 'org');
  assert.equal(status.principalId, 'human');
  assert.equal(status.health, 'online');
  assert.ok(!JSON.stringify(status).includes(tokenA));
  connection.disconnect();
  assert.equal(connection.status(), null);
});

test('harness-context routes use only a server-derived binding and an explicit command key', async () => {
  const calls = [];
  const connection = new ControlConnection(async (url, options) => {
    calls.push({ url, options });
    return json(url.endsWith('/me') ? { principal_id: 'human', org_id: 'org' } : { id: 'binding_1' });
  });
  await connection.connect(config());
  const enqueue = { thread_id: 'thread_1', harness_session_binding_id: 'binding_1',
    context_revision: 4, intent: 'direction', body: 'Use this as context only.' };
  await connection.harnessSessionBinding('binding_1');
  await connection.enqueueHarnessDelivery(enqueue, 'context-command');
  await connection.cancelHarnessDelivery('delivery_1', { expected_revision: 2 }, 'cancel-command');
  assert.match(calls[1].url, /\/interaction\/harness-session-bindings\/binding_1$/);
  assert.match(calls[2].url, /\/interaction\/deliveries$/);
  assert.deepEqual(JSON.parse(calls[2].options.body), enqueue);
  assert.equal(calls[2].options.headers['Idempotency-Key'], 'context-command');
  assert.match(calls[3].url, /\/interaction\/deliveries\/delivery_1\/cancel$/);
  assert.deepEqual(JSON.parse(calls[3].options.body), { expected_revision: 2 });
  assert.equal(calls[3].options.headers['Idempotency-Key'], 'cancel-command');
  assert.throws(() => connection.harnessSessionBinding('../binding'));
  assert.throws(() => connection.cancelHarnessDelivery('../delivery', { expected_revision: 2 }, 'key'));
});

test('program-review context and proposal commands use only the typed interaction contract', async () => {
  const calls = [];
  const connection = new ControlConnection(async (url, options) => {
    calls.push({ url, options });
    return json(url.endsWith('/me') ? { principal_id: 'human', org_id: 'org' } : { study_id: 'study_1' });
  });
  await connection.connect(config());
  const body = { project_id: 'project_1', task_id: null, kind: 'direction', scope: { type: 'research_program' }, expires_at: '2030-01-01T00:00:00Z', priority: 50 };
  await connection.programContext('study_1');
  await connection.createDecision(body, 'program-review-command');
  assert.match(calls[1].url, /\/interaction\/studies\/study_1\/program-context$/);
  assert.equal(calls[1].options.method, 'GET');
  assert.equal(calls[1].options.headers['Idempotency-Key'], undefined);
  assert.match(calls[2].url, /\/interaction\/decisions$/);
  assert.deepEqual(JSON.parse(calls[2].options.body), body);
  assert.equal(calls[2].options.headers['Idempotency-Key'], 'program-review-command');
  assert.throws(() => connection.programContext('../study'));
});

test('worker discovery is a bounded project-scoped read with no command key', async () => {
  const calls = [];
  const connection = new ControlConnection(async (url, options) => {
    calls.push({ url, options });
    return json(url.endsWith('/me') ? { principal_id: 'human', org_id: 'org' } : { workers: [] });
  });
  await connection.connect(config());
  await connection.workers('project_1', { offset: 100, limit: 200 });
  assert.match(calls[1].url, /\/projects\/project_1\/workers\?offset=100&limit=200$/);
  assert.equal(calls[1].options.method, 'GET');
  assert.equal(calls[1].options.body, undefined);
  assert.equal(calls[1].options.headers['Idempotency-Key'], undefined);
  assert.throws(() => connection.workers('../project'));
  assert.throws(() => connection.workers('project_1', { limit: 201 }));
});

test('an unavailable request marks the connection offline without replaying a command', async () => {
  let commands = 0;
  const connection = new ControlConnection(async (url) => {
    if (url.endsWith('/me')) return json({ principal_id: 'human', org_id: 'org' });
    commands++;
    throw new Error('network lost');
  });
  await connection.connect(config());
  await assert.rejects(connection.enqueueHarnessDelivery({ thread_id: 'thread_1', harness_session_binding_id: 'binding_1',
    context_revision: 1, intent: 'question', body: 'Context' }, 'context-command'), /outcome is unknown/);
  assert.equal(connection.status().health, 'offline');
  assert.equal(commands, 1);
});

test('a readiness or backend-incompatibility 503 never remains online', async () => {
  const connection = new ControlConnection(async url =>
    url.endsWith('/me') ? json({ principal_id: 'human', org_id: 'org' }) : json({ detail: 'not ready' }, 503));
  await connection.connect(config());
  await assert.rejects(connection.projects(), /unavailable or not ready \(503\)/);
  assert.equal(connection.status().health, 'offline');
});

test('a timed-out command aborts once, reports an unknown outcome, and never retries itself', async () => {
  let aborts = 0; let commands = 0;
  const connection = new ControlConnection(async (url, options) => {
    if (url.endsWith('/me')) return json({ principal_id: 'human', org_id: 'org' });
    commands++;
    return new Promise((_resolve, reject) => options.signal.addEventListener('abort', () => {
      aborts++; reject(new Error('aborted by bounded timeout'));
    }, { once: true }));
  }, 5);
  await connection.connect(config());
  await assert.rejects(connection.createProject({ name: 'Timed out' }, 'timeout-command'), /outcome is unknown/);
  assert.equal(commands, 1);
  assert.equal(aborts, 1);
  assert.equal(connection.status().health, 'offline');
});

test('an unreachable read says what to check and marks the connection offline', async () => {
  const connection = new ControlConnection(async url => {
    if (url.endsWith('/me')) return json({ principal_id: 'human', org_id: 'org' });
    throw new Error('PRIVATE_TRANSPORT_SENTINEL');
  });
  await connection.connect(config());
  await assert.rejects(connection.projects(), error => {
    assert.match(error.message, /^Control plane unavailable\. Check/);
    assert.doesNotMatch(error.message, /PRIVATE_TRANSPORT_SENTINEL|no response within/); return true;
  });
  assert.equal(connection.status().health, 'offline');
});

test('a timed-out read is distinguished from an unreachable service', async () => {
  const connection = new ControlConnection(async (url, options) => {
    if (url.endsWith('/me')) return json({ principal_id: 'human', org_id: 'org' });
    return new Promise((_resolve, reject) => options.signal.addEventListener('abort',
      () => reject(new Error('aborted by bounded timeout')), { once: true }));
  }, 20);
  await connection.connect(config());
  await assert.rejects(connection.projects(), /^Error: Control plane unavailable: no response within 0\.02 seconds\. Check/);
  assert.equal(connection.status().health, 'offline');
});

test('artifact download errors give the same next action without the response body', async () => {
  for (const [status, hint] of [[403, /^Control request failed \(403\)\. .*authorized/], [404, /^Control request failed \(404\)\. Refresh/],
    [500, /^Control request failed \(500\)\. Inspect service status/]]) {
    const connection = new ControlConnection(async url => url.endsWith('/me') ?
      json({ principal_id: 'human', org_id: 'org' }) : json({ detail: 'PRIVATE_SERVER_SENTINEL' }, status));
    await connection.connect(config());
    await assert.rejects(connection.retrieveReleasedArtifact('manifest_1', 'artifact_1'), error => {
      assert.match(error.message, hint); assert.doesNotMatch(error.message, /PRIVATE_SERVER_SENTINEL/); return true;
    });
    assert.equal(connection.status()?.health, status === 403 ? undefined : 'online');
  }
});

test('only the freshest request in an active connection generation can change health', async () => {
  let resolveOlder;
  const connection = new ControlConnection(async url => {
    if (url.endsWith('/me')) return json({ principal_id: 'human', org_id: 'org' });
    if (url.includes('/projects?')) return new Promise(resolve => { resolveOlder = resolve; });
    throw new Error('newer request lost its network');
  });
  await connection.connect(config());
  const older = connection.projects();
  await assert.rejects(connection.tasks('project_1'), /Control plane unavailable/);
  resolveOlder(json({ projects: [] }));
  await older;
  assert.equal(connection.status().health, 'offline');
});

test('a late request failure cannot mark a newer successful request offline', async () => {
  let rejectOlder;
  const connection = new ControlConnection(async url => {
    if (url.endsWith('/me')) return json({ principal_id: 'human', org_id: 'org' });
    if (url.includes('/projects?')) return new Promise((_resolve, reject) => { rejectOlder = reject; });
    return json({ tasks: [] });
  });
  await connection.connect(config());
  const older = connection.projects();
  await connection.tasks('project_1');
  rejectOlder(new Error('older request lost its network'));
  await assert.rejects(older, /Control plane unavailable/);
  assert.equal(connection.status().health, 'online');
});

test('desktop reconnect reads the same durable remote-workflow timeline without replaying work', async () => {
  const calls = [];
  const connection = new ControlConnection(async (url, options) => {
    calls.push({ url, options });
    return url.endsWith('/me') ? json({ principal_id: 'human', org_id: 'org' }) : json({ remote_workflows: [{ operation_id: 'a'.repeat(32), state: 'unknown', reconciliation_required: true }] });
  });
  await connection.connect(config());
  await connection.remoteWorkflows('project_1', { offset: 0, limit: 100 });
  connection.disconnect(); // Desktop exit/disconnect only drops its client context.
  await connection.connect(config());
  const timeline = await connection.remoteWorkflows('project_1', { offset: 0, limit: 100 });
  assert.equal(timeline.remote_workflows[0].reconciliation_required, true);
  assert.equal(calls.filter(call => /remote-workflows/.test(call.url)).length, 2);
  assert.ok(calls.filter(call => /remote-workflows/.test(call.url)).every(call => call.options.method === 'GET'));
});

test('remote-workflow detail is an authenticated read fenced to an operation identity', async () => {
  const calls = [];
  const operationId = 'a'.repeat(32);
  const connection = new ControlConnection(async (url, options) => {
    calls.push({ url, options });
    return url.endsWith('/me') ? json({ principal_id: 'human', org_id: 'org' }) : json({ operation_id: operationId });
  });
  await connection.connect(config());
  await connection.remoteWorkflow(operationId);
  assert.match(calls[1].url, new RegExp(`/remote-workflows/${operationId}$`));
  assert.equal(calls[1].options.method, 'GET');
  assert.equal(calls[1].options.headers['Idempotency-Key'], undefined);
  assert.throws(() => connection.remoteWorkflow('../operation'));
  assert.throws(() => connection.remoteWorkflow('A'.repeat(32)));
});

test('remote workflow stop request reads the current grant revision and remains an explicit command', async () => {
  const calls = [];
  const connection = new ControlConnection(async (url, options) => {
    calls.push({ url, options });
    return url.endsWith('/me') ? json({ principal_id: 'human', org_id: 'org' }) : json({ id: 'grant_1' });
  });
  await connection.connect(config());
  await connection.executionGrant('grant_1');
  await connection.revokeExecutionGrant('grant_1', { expected_revision: 4 }, 'stop-command');
  assert.match(calls[1].url, /\/execution-grants\/grant_1$/);
  assert.equal(calls[1].options.method, 'GET');
  assert.match(calls[2].url, /\/execution-grants\/grant_1\/revoke$/);
  assert.equal(calls[2].options.headers['Idempotency-Key'], 'stop-command');
  assert.deepEqual(JSON.parse(calls[2].options.body), { expected_revision: 4 });
});

test('a late response from an old connection cannot become current data', async () => {
  let resolveOld;
  const calls = [];
  const connection = new ControlConnection(async (url, options) => {
    calls.push({ url, options });
    if (url.endsWith('/me')) return json({ principal_id: 'human', org_id: url.includes('8765') ? 'A' : 'B' });
    if (url.includes('8765')) return new Promise(resolve => { resolveOld = resolve; });
    return json({ projects: [{ id: 'project_B' }] });
  });
  await connection.connect(config());
  const stale = connection.projects();
  const rejected = assert.rejects(stale, /Connection changed/);
  await connection.connect(config('two', tokenB));
  resolveOld(json({ projects: [{ id: 'project_A' }] }));
  await rejected;
  assert.equal(connection.status().organizationId, 'B');
  assert.deepEqual(await connection.projects(), { projects: [{ id: 'project_B' }] });
  for (const call of calls) {
    assert.equal(call.options.headers.Authorization, `Bearer ${call.url.includes('8765') ? tokenA : tokenB}`);
    assert.equal(call.options.redirect, 'error');
  }
});

test('mutations are not automatically retried or replayed after a connection switch', async () => {
  const commands = [];
  const connection = new ControlConnection(async (url, options) => {
    if (url.endsWith('/me')) return json({ principal_id: 'human', org_id: 'org' });
    commands.push({ url, options });
    throw new Error('lost reply');
  });
  await connection.connect(config());
  await assert.rejects(connection.createProject({ name: 'Study' }, 'command-1'), /outcome is unknown/);
  await connection.connect(config('two', tokenB));
  assert.equal(commands.length, 1);
  assert.equal(commands[0].options.headers['Idempotency-Key'], 'command-1');
});

test('TLS, route scope, and authorization failures fail closed', async () => {
  for (const endpoint of ['http://remote.example', 'https://user:pass@remote.example', 'file:///tmp', 'https://host/path']) {
    assert.throws(() => normalizeEndpoint(endpoint));
  }
  assert.equal(normalizeEndpoint('https://trusted.example'), 'https://trusted.example');
  const connection = new ControlConnection(async url => url.endsWith('/me') ?
    json({ principal_id: 'human', org_id: 'org' }) : json({ detail: tokenA }, 401));
  await connection.connect(config());
  assert.throws(() => connection.tasks('../credentials'));
  assert.throws(() => connection.createProject({ name: 'Study' }));
  await assert.rejects(connection.projects(), error => !error.message.includes(tokenA) && /401/.test(error.message));
  assert.equal(connection.status(), null);
});

test('streaming response size is bounded even without content-length', async () => {
  const connection = new ControlConnection(async url => url.endsWith('/me') ?
    json({ principal_id: 'human', org_id: 'org' }) : new Response('x'.repeat(4 * 1024 * 1024 + 1)));
  await connection.connect(config());
  await assert.rejects(connection.projects(), /too large/);
});

test('interaction routes carry bounded pages, pending status, and explicit idempotency keys', async () => {
  const calls = [];
  const connection = new ControlConnection(async (url, options) => {
    calls.push({ url, options });
    return url.endsWith('/me') ? json({ principal_id: 'human', org_id: 'org' }) : json({ threads: [], messages: [], decisions: [] });
  });
  await connection.connect(config());
  await connection.threads('project_1', { offset: 12, limit: 100 });
  await connection.messages('thread_1', { offset: 2, limit: 50 });
  await connection.decisions('project_1', { offset: 0, limit: 100 });
  await connection.createThread({ project_id: 'project_1', title: 'Question' }, 'thread-command');
  await connection.sendMessage({ thread_id: 'thread_1', intent: 'question', body: 'Why?' }, 'message-command');
  const resolution = { decision_id: 'decision_1', expected_revision: 2, decision: 'reject', rationale: 'Revise the scope.' };
  await connection.resolveDecision(resolution, 'resolution-command');
  assert.match(calls[1].url, /\/interaction\/projects\/project_1\/threads\?offset=12&limit=100$/);
  assert.match(calls[2].url, /\/interaction\/threads\/thread_1\/messages\?offset=2&limit=50$/);
  assert.match(calls[3].url, /\/interaction\/projects\/project_1\/decisions\?offset=0&limit=100&status=pending$/);
  assert.equal(calls[4].options.headers['Idempotency-Key'], 'thread-command');
  assert.equal(calls[5].options.headers['Idempotency-Key'], 'message-command');
  assert.match(calls[6].url, /\/interaction\/decisions\/resolve$/);
  assert.equal(calls[6].options.method, 'POST');
  assert.equal(calls[6].options.headers['Idempotency-Key'], 'resolution-command');
  assert.deepEqual(JSON.parse(calls[6].options.body), resolution);
});

test('provider-disabled coordinator routes use bounded reads and an explicit human turn command', async () => {
  const calls = [];
  const connection = new ControlConnection(async (url, options) => {
    calls.push({ url, options });
    return url.endsWith('/me') ? json({ principal_id: 'human', org_id: 'org' }) : json({ messages: [], proposals: [] });
  });
  await connection.connect(config());
  const body = { expected_conversation_revision: 2, prompt: '[Discuss]\nReview the recorded context.',
    selected_context: [{ kind: 'task', record_id: 'task_1', expected_revision: 4 }] };
  await connection.astraConversation('project_1', { offset: 0, limit: 100 });
  await connection.astraProposals('project_1', { offset: 10, limit: 50 });
  await connection.explainStatusTurns('project_1', { offset: 0, limit: 100 });
  await connection.requestCoordinatorTurn('project_1', body, 'coordinator-command');
  assert.match(calls[1].url, /\/astra\/projects\/project_1\/conversation\?offset=0&limit=100$/);
  assert.match(calls[2].url, /\/astra\/projects\/project_1\/proposals\?offset=10&limit=50$/);
  assert.match(calls[3].url, /\/astra\/projects\/project_1\/explain-status-turns\?offset=0&limit=100$/);
  assert.match(calls[4].url, /\/astra\/projects\/project_1\/turns$/);
  assert.equal(calls[4].options.headers['Idempotency-Key'], 'coordinator-command');
  assert.deepEqual(JSON.parse(calls[4].options.body), body);
  assert.throws(() => connection.astraConversation('../project'));
  assert.throws(() => connection.requestCoordinatorTurn('../project', body, 'key'));
});

test('human disposition facade is a closed retain-quarantined command, never an endpoint proxy', async () => {
  const calls = [];
  const connection = new ControlConnection(async (url, options) => { calls.push({url,options}); return json(url.endsWith('/me') ? { principal_id: 'human', org_id: 'org', role: 'human' } : { dispositions: [] }); });
  await connection.connect(config());
  const body = { expected_manifest_digest: 'a'.repeat(64), expected_revision: 0, disposition: 'retain_quarantined', rationale: 'Human operational output review only.' };
  await connection.artifactDispositions('manifest_1', { offset: 0, limit: 100 });
  await connection.recordArtifactDisposition('manifest_1', body, 'human-review');
  assert.match(calls.at(-1).url, /\/artifact-manifests\/manifest_1\/dispositions$/);
  assert.deepEqual(JSON.parse(calls.at(-1).options.body), body);
  const count = calls.length;
  for (const patch of [{ disposition: 'reject' }, { disposition: 'accept' }, { action: 'release' }, { expected_revision: -1 }, { expected_manifest_digest: 'not-a-digest' }, { rationale: '' }, { rationale: 'x'.repeat(8001) }]) assert.throws(() => connection.recordArtifactDisposition('manifest_1', { ...body, ...patch }, 'key'));
  assert.throws(() => connection.recordArtifactDisposition('../other', body, 'key'));
  assert.equal(calls.length, count);
  assert.throws(() => connection.assertActive('wrong-connection'), /another context/);
  connection.disconnect();
  assert.throws(() => connection.recordArtifactDisposition('manifest_1', body, 'key'), /connection/i);
  const agent = new ControlConnection(async () => json({principal_id:'agent',org_id:'org',role:'agent'}));
  await agent.connect(config());
  assert.throws(() => agent.recordArtifactDisposition('manifest_1', body, 'key'), /Human artifact disposition/);
});

test('consumer status, custody, bundle, and recovery routes stay narrow and explicit', async () => {
  const calls = [];
  const connection = new ControlConnection(async (url, options) => {
    calls.push({ url, options });
    return json(url.endsWith('/me') ? { principal_id: 'human', org_id: 'org' } : { id: 'recorded' });
  });
  await connection.connect(config());
  const custody = { expected_manifest_digest: 'a'.repeat(64), expected_revision: 2, action: 'release', rationale: 'Review bounded output.' };
  const bundle = { max_bytes: 4096 };
  const recovery = { expected_grant_revision: 3, expected_recovery_revision: 2, operation_id: 'b'.repeat(32), request_cancellation: true };
  await connection.coordinatorConsumerStatus('project_1');
  await connection.recordArtifactCustodyRelease('manifest_1', custody, 'custody-command');
  await connection.exportReproductionBundle('manifest_1', bundle, 'bundle-command');
  await connection.reproductionBundle('bundle_1');
  await connection.recoveryReconciliations('grant_1');
  await connection.reconcileLostWorkerOperation('grant_1', recovery, 'recovery-command');
  assert.match(calls[1].url, /\/astra\/projects\/project_1\/consumer-status$/);
  assert.match(calls[2].url, /\/artifact-manifests\/manifest_1\/custody-releases$/);
  assert.deepEqual(JSON.parse(calls[2].options.body), custody);
  assert.match(calls[3].url, /\/artifact-manifests\/manifest_1\/reproduction-bundles$/);
  assert.match(calls[4].url, /\/reproduction-bundles\/bundle_1$/);
  assert.match(calls[5].url, /\/execution-grants\/grant_1\/recovery-reconciliations$/);
  assert.match(calls[6].url, /\/execution-grants\/grant_1\/recovery-reconciliations$/);
  for (const index of [2, 3, 6]) assert.ok(calls[index].options.headers['Idempotency-Key']);
  for (const index of [1, 4, 5]) assert.equal(calls[index].options.headers['Idempotency-Key'], undefined);
  assert.throws(() => connection.coordinatorConsumerStatus('../project'));
  assert.throws(() => connection.reconcileLostWorkerOperation('../grant', recovery, 'key'));
});

test('human design registration is a separate coordinator command, never an approval or run command', async () => {
  const calls = [];
  const connection = new ControlConnection(async (url, options) => {
    calls.push({ url, options });
    return url.endsWith('/me') ? json({ principal_id: 'human', org_id: 'org' }) : json({ execution_authorized: false });
  });
  await connection.connect(config());
  const body = { expected_context_digest: 'a'.repeat(64) };
  await connection.registerProposalDesign('proposal_1', body, 'register-design-command');
  assert.match(calls[1].url, /\/astra\/proposals\/proposal_1\/register-design$/);
  assert.equal(calls[1].options.method, 'POST');
  assert.equal(calls[1].options.headers['Idempotency-Key'], 'register-design-command');
  assert.deepEqual(JSON.parse(calls[1].options.body), body);
  assert.throws(() => connection.registerProposalDesign('../proposal', body, 'key'));
});

test('interaction identifiers and API page bounds fail closed', async () => {
  const connection = new ControlConnection(async () => json({ principal_id: 'human', org_id: 'org' }));
  await connection.connect(config());
  assert.throws(() => connection.threads('../project'));
  assert.throws(() => connection.messages('thread_1', { offset: 100001 }));
  assert.throws(() => connection.decisions('project_1', { limit: 101 }));
  assert.throws(() => connection.createThread({ project_id: 'project_1', title: 'x' }));
  assert.throws(() => connection.resolveDecision({ decision_id: 'decision_1', decision: 'approve' }));
});

test('research ledger routes use bounded read-only study requests', async () => {
  const calls = [];
  const connection = new ControlConnection(async (url, options) => {
    calls.push({ url, options });
    return url.endsWith('/me') ? json({ principal_id: 'human', org_id: 'org' }) : json({ studies: [] });
  });
  await connection.connect(config());
  await connection.studies('project_1', { offset: 100, limit: 200 });
  await connection.study('study_1');
  assert.match(calls[1].url, /\/projects\/project_1\/studies\?offset=100&limit=200$/);
  assert.match(calls[2].url, /\/studies\/study_1$/);
  assert.equal(calls[1].options.method, 'GET');
  assert.equal(calls[2].options.method, 'GET');
  assert.equal(calls[1].options.body, undefined);
  assert.equal(calls[2].options.headers['Idempotency-Key'], undefined);
  assert.throws(() => connection.studies('../project'));
  assert.throws(() => connection.studies('project_1', { limit: 201 }));
  assert.throws(() => connection.study('../study'));
});

test('goal-to-decision routes are scoped authenticated reads without command keys', async () => {
  const calls = [];
  const connection = new ControlConnection(async (url, options) => {
    calls.push({ url, options });
    return url.endsWith('/me') ? json({ principal_id: 'human', org_id: 'org' }) : json({ experiments: [] });
  });
  await connection.connect(config());
  await connection.experiments('project_1', { offset: 100, limit: 200 });
  await connection.experiment('experiment_1');
  assert.match(calls[1].url, /\/projects\/project_1\/experiments\?offset=100&limit=200$/);
  assert.match(calls[2].url, /\/experiments\/experiment_1$/);
  for (const call of calls.slice(1)) {
    assert.equal(call.options.method, 'GET');
    assert.equal(call.options.body, undefined);
    assert.equal(call.options.headers['Idempotency-Key'], undefined);
  }
  assert.throws(() => connection.experiments('../project'));
  assert.throws(() => connection.experiment('../experiment'));
  assert.throws(() => connection.experiments('project_1', { limit: 201 }));
});

test('researcher journey routes preserve separate design, admission, dispatch, evidence, and conclusion authority', async () => {
  const calls = [];
  const connection = new ControlConnection(async (url, options) => {
    calls.push({ url, options });
    return json(url.endsWith('/me') ? { principal_id: 'human', org_id: 'org' } : { id: 'recorded' });
  });
  await connection.connect(config());
  await connection.reviseTaskPlan('task_1', { expected_revision: 2, title: 'Revised proposal', purpose: 'Bounded', budget_cents: 0, max_duration_seconds: 60,
    execution_spec: { argv: ['python'], input_snapshot_digest: 'b'.repeat(64), pinned_skill_digests: [], output_paths: [], profile: 'local-cpu', network_enabled: false, max_output_bytes: 0 } }, 'proposal-revision-command');
  const design = { expected_revision: 2, goal: 'Goal', success_criterion: 'Criterion', protocol: 'Protocol', variants: [] };
  const admission = { expected_variant_revision: 1, expected_design_revision: 2, grant_id: 'grant_1' };
  const dispatch = { expected_revision: 3, target_digest: 'a'.repeat(64), profile_version: 'development-minikube-opencode-v1' };
  const evidence = { expected_revision: 4, artifact_ids: ['artifact_1'] };
  const conclusion = { statement: 'Human interpretation.', design_revision: 2, evidence: [{ attempt_id: 'attempt_1', artifact_ids: ['artifact_1'], measurement_ids: [] }] };
  await connection.reviseExperiment('experiment_1', design, 'design-command');
  await connection.admitExperimentAttempt('variant_1', admission, 'admit-command');
  await connection.dispatchAdmittedAttempt('attempt_1', dispatch, 'dispatch-command');
  await connection.linkAttemptArtifacts('attempt_1', evidence, 'evidence-command');
  await connection.createConclusion('experiment_1', conclusion, 'conclusion-command');
  await connection.updateConclusion('conclusion_1', { ...conclusion, expected_revision: 1 }, 'update-command');
  await connection.reviewConclusion('conclusion_1', { expected_revision: 2, design_revision: 2 }, 'review-command');
  await connection.amendConclusion('conclusion_1', { expected_revision: 3, expected_design_revision: 2, relation: 'retracts', reason: 'Corrected evidence.' }, 'amend-command');
  await connection.artifacts('project_1', { offset: 0, limit: 100 });
  await connection.artifactPreview('manifest_1', 'artifact_1');
  assert.match(calls[1].url, /\/tasks\/task_1\/plan$/); assert.equal(calls[1].options.method, 'PUT');
  assert.match(calls[2].url, /\/experiments\/experiment_1\/designs$/);
  assert.match(calls[3].url, /\/experiment-variants\/variant_1\/admitted-attempts$/);
  assert.match(calls[4].url, /\/experiment-admitted-attempts\/attempt_1\/dispatch$/);
  assert.match(calls[5].url, /\/experiment-attempts\/attempt_1\/artifacts$/);
  assert.match(calls[6].url, /\/experiments\/experiment_1\/conclusions$/);
  assert.equal(calls[7].options.method, 'PUT');
  assert.match(calls[8].url, /\/conclusions\/conclusion_1\/review$/);
  assert.match(calls[9].url, /\/conclusions\/conclusion_1\/amendments$/);
  assert.match(calls[10].url, /\/projects\/project_1\/artifacts\?offset=0&limit=100$/);
  assert.match(calls[11].url, /\/artifact-manifests\/manifest_1\/artifacts\/artifact_1\/preview\?max_bytes=4096$/);
  for (const call of calls.slice(1, 10)) assert.ok(call.options.headers['Idempotency-Key']);
  assert.equal(calls[10].options.headers['Idempotency-Key'], undefined);
  assert.throws(() => connection.artifactPreview('manifest_1', 'artifact_1', 0));
  assert.throws(() => connection.reviseExperiment('../experiment', design, 'key'));
});

test('immutable task-plan detail is a digest-addressed authenticated read', async () => {
  const calls = [];
  const digest = 'a'.repeat(64);
  const connection = new ControlConnection(async (url, options) => {
    calls.push({ url, options });
    return json(url.endsWith('/me') ? { principal_id: 'human', org_id: 'org' } : { task_id: 'task_1', plan_digest: digest });
  });
  await connection.connect(config());
  await connection.taskPlan('task_1', digest);
  assert.match(calls[1].url, new RegExp(`/tasks/task_1/plans/${digest}$`));
  assert.equal(calls[1].options.method, 'GET');
  assert.equal(calls[1].options.headers['Idempotency-Key'], undefined);
  assert.throws(() => connection.taskPlan('../task', digest));
  assert.throws(() => connection.taskPlan('task_1', 'not-a-digest'));
});

test('study authoring routes are scoped, typed POST commands', async () => {
  const calls = [];
  const connection = new ControlConnection(async (url, options) => {
    calls.push({ url, options });
    return url.endsWith('/me') ? json({ principal_id: 'human', org_id: 'org' }) : json({ id: 'recorded' });
  });
  await connection.connect(config());
  const study = { purpose: 'Purpose', protocol: 'Protocol', mode: 'exploratory' };
  const variant = { name: 'Variant', method_digest: 'a'.repeat(64), input_digest: 'b'.repeat(64), metadata: {}, replication_label: 'unavailable' };
  const outcome = { expected_revision: 1, status: 'completed', reason: null, provenance: 'manual', outcome: {} };
  const close = { expected_revision: 2 };
  await connection.createStudy('project_1', study, 'study-command');
  await connection.registerVariant('study_1', variant, 'variant-command');
  await connection.recordVariant('variant_1', outcome, 'outcome-command');
  await connection.closeStudy('study_1', close, 'close-command');
  assert.match(calls[1].url, /\/projects\/project_1\/studies$/);
  assert.match(calls[2].url, /\/studies\/study_1\/variants$/);
  assert.match(calls[3].url, /\/variants\/variant_1\/record$/);
  assert.match(calls[4].url, /\/studies\/study_1\/close$/);
  assert.equal(calls[1].options.method, 'POST');
  assert.equal(calls[1].options.headers['Idempotency-Key'], 'study-command');
  assert.deepEqual(JSON.parse(calls[2].options.body), variant);
  assert.deepEqual(JSON.parse(calls[3].options.body), outcome);
  assert.deepEqual(JSON.parse(calls[4].options.body), close);
  assert.throws(() => connection.createStudy('../project', study, 'key'));
  assert.throws(() => connection.registerVariant('study_1', variant));
  assert.throws(() => connection.recordVariant('../variant', outcome, 'key'));
  assert.throws(() => connection.closeStudy('study_1', close));
});

test('source and finding routes preserve typed POST bodies and reject unsafe IDs', async () => {
  const calls = [];
  const connection = new ControlConnection(async (url, options) => {
    calls.push({ url, options });
    return url.endsWith('/me') ? json({ principal_id: 'human', org_id: 'org' }) : json({ id: 'recorded' });
  });
  await connection.connect(config());
  const source = { uri: 'https://example.test/paper', quoted_passage: 'Quoted passage', content_digest: 'c'.repeat(64), locator: 'p. 2' };
  const assessment = { expected_revision: 1, verdict: 'supported', reason: 'The passage supports the claim.' };
  const correction = { expected_revision: 2, uri: 'https://example.test/correction', quoted_passage: 'Replacement passage', content_digest: 'd'.repeat(64), reason: 'The original passage was superseded.', locator: null };
  const finding = { statement: 'The result is associated with the cited source.', source_ids: ['source_1'], variant_ids: ['variant_1'] };
  const acceptance = { expected_revision: 1 };
  const reaffirmation = { expected_revision: 3, reason: 'Reviewed again' };
  const retraction = { expected_revision: 4, reason: 'The source was withdrawn.' };
  const revision = { expected_revision: 5, kind: 'narrow', reason: 'Narrowed scope.', statement: 'The narrower result holds.', source_ids: ['source_1'], variant_ids: ['variant_1'] };
  await connection.createSource('study_1', source, 'source-command');
  await connection.assessSource('source_1', assessment, 'assessment-command');
  await connection.correctSource('source_1', correction, 'correction-command');
  await connection.createFinding('study_1', finding, 'finding-command');
  await connection.acceptFinding('finding_1', acceptance, 'acceptance-command');
  await connection.reaffirmFinding('finding_1', reaffirmation, 'reaffirm-command');
  await connection.retractFinding('finding_1', retraction, 'retract-command');
  await connection.reviseFinding('finding_1', revision, 'revise-command');
  assert.match(calls[6].url, /\/findings\/finding_1\/reaffirm$/);
  assert.deepEqual(JSON.parse(calls[6].options.body), reaffirmation);
  assert.match(calls[7].url, /\/findings\/finding_1\/retract$/);
  assert.deepEqual(JSON.parse(calls[7].options.body), retraction);
  assert.match(calls[8].url, /\/findings\/finding_1\/revise$/);
  assert.deepEqual(JSON.parse(calls[8].options.body), revision);
  assert.throws(() => connection.reaffirmFinding('../finding', reaffirmation, 'key'));
  assert.throws(() => connection.retractFinding('../finding', retraction, 'key'));
  assert.throws(() => connection.reviseFinding('../finding', revision, 'key'));
  assert.match(calls[1].url, /\/studies\/study_1\/sources$/);
  assert.match(calls[2].url, /\/sources\/source_1\/assess$/);
  assert.match(calls[3].url, /\/sources\/source_1\/correct$/);
  assert.match(calls[4].url, /\/studies\/study_1\/findings$/);
  assert.match(calls[5].url, /\/findings\/finding_1\/accept$/);
  for (const [index, key] of [[1, 'source-command'], [2, 'assessment-command'], [3, 'correction-command'], [4, 'finding-command'], [5, 'acceptance-command'], [6, 'reaffirm-command'], [7, 'retract-command'], [8, 'revise-command']]) {
    assert.equal(calls[index].options.method, 'POST');
    assert.equal(calls[index].options.headers['Idempotency-Key'], key);
  }
  assert.deepEqual(JSON.parse(calls[1].options.body), source);
  assert.deepEqual(JSON.parse(calls[2].options.body), assessment);
  assert.deepEqual(JSON.parse(calls[3].options.body), correction);
  assert.deepEqual(JSON.parse(calls[4].options.body), finding);
  assert.deepEqual(JSON.parse(calls[5].options.body), acceptance);
  assert.deepEqual(JSON.parse(calls[7].options.body), retraction);
  assert.deepEqual(JSON.parse(calls[8].options.body), revision);
  assert.throws(() => connection.createSource('../study', source, 'key'));
  assert.throws(() => connection.assessSource('../source', assessment, 'key'));
  assert.throws(() => connection.correctSource('source_1', correction));
  assert.throws(() => connection.createFinding('../study', finding, 'key'));
  assert.throws(() => connection.acceptFinding('../finding', acceptance, 'key'));
});

test('an interaction read cannot cross a connection switch', async () => {
  let resolveOld;
  const connection = new ControlConnection(async url => {
    if (url.endsWith('/me')) return json({ principal_id: 'human', org_id: url.includes('8765') ? 'A' : 'B' });
    if (url.includes('8765')) return new Promise(resolve => { resolveOld = resolve; });
    return json({ threads: [{ id: 'thread_B' }] });
  });
  await connection.connect(config());
  const stale = connection.threads('project_1');
  const rejected = assert.rejects(stale, /Connection changed/);
  await connection.connect(config('two', tokenB));
  resolveOld(json({ threads: [{ id: 'thread_A' }] }));
  await rejected;
  assert.deepEqual(await connection.threads('project_1'), { threads: [{ id: 'thread_B' }] });
});

test('IPC callers must name the active connection before dispatch', async () => {
  const connection = new ControlConnection(async () => json({ principal_id: 'human', org_id: 'org' }));
  await connection.connect(config());
  connection.assertActive('one');
  await connection.connect(config('two', tokenB));
  assert.throws(() => connection.assertActive('one'), /another context/);
  assert.throws(() => connection.assertActive(undefined), /another context/);
  connection.assertActive('two');
});

test('recovery status is an authenticated read on the selected control connection', async () => {
  const calls = [];
  const connection = new ControlConnection(async (url, options) => {
    calls.push({ url, options });
    return json(url.endsWith('/me') ? { principal_id: 'human', org_id: 'org' } :
      { state: 'held_restore', recovery_hold: true });
  });
  await connection.connect(config());
  assert.deepEqual(await connection.recovery(), { state: 'held_restore', recovery_hold: true });
  assert.match(calls[1].url, /\/recovery$/);
  assert.equal(calls[1].options.method, 'GET');
  assert.equal(calls[1].options.body, undefined);
  assert.equal(calls[1].options.headers.Authorization, `Bearer ${tokenA}`);
});

test('owner-connected decisions carry the automation label; other identities never do', async () => {
  for (const [kind, labelled] of [['local_owner', true], ['human_session', false], [undefined, false]]) {
    const seen = [];
    const connection = new ControlConnection(async (url, init) => {
      seen.push({ url, method: init.method, label: init.headers['X-Tessera-Automation'] });
      return url.endsWith('/me')
        ? json({ principal_id: 'human', org_id: 'org', role: 'human', kind })
        : json({ id: 'task' });
    });
    await connection.connect(config());
    await connection.approve('task_1', { expected_revision: 1 }, 'key-1');
    await connection.projects();
    const post = seen.find(call => call.method === 'POST');
    const get = seen.find(call => call.method === 'GET' && !call.url.endsWith('/me'));
    assert.equal(post.label, labelled ? OWNER_AUTOMATION_LABEL : undefined);
    assert.equal(get.label, undefined);
  }
});

test('plan and gate experiment reads and owner decisions use typed routes (review 2, H-6)', async () => {
  const calls = [];
  const connection = new ControlConnection(async (url, options) => {
    calls.push({ url, body: options?.body ? JSON.parse(options.body) : null });
    return json(url.endsWith('/me') ? { principal_id: 'human', org_id: 'org', role: 'human' } : {});
  });
  await connection.connect(config());
  const experimentId = `rexp_${'a'.repeat(32)}`, versionId = `rexver_${'b'.repeat(32)}`, digest = 'c'.repeat(64);
  await connection.listExperimentDefinitions('plan');
  await connection.experimentDefinition(experimentId);
  await connection.lockExperimentVersion(versionId, { expected_content_digest: digest, accept_impact: true }, 'k1');
  await connection.rejectExperimentVersion(versionId, { expected_content_digest: digest, accept_impact: true }, 'k2');
  await connection.approveModuleProposal(`modprop_${'d'.repeat(32)}`, { expected_proposal_digest: digest, accept_impact: true }, 'k3');
  const routes = calls.slice(1).map(call => new URL(call.url).pathname + new URL(call.url).search);
  assert.deepEqual(routes, [
    '/experiment-definitions?kind=plan', `/experiment-definitions/${experimentId}`,
    `/experiment-definitions/versions/${versionId}/lock`, `/experiment-definitions/versions/${versionId}/reject`,
    `/modules/proposals/modprop_${'d'.repeat(32)}/approve`,
  ]);
  assert.deepEqual(calls[3].body, { expected_content_digest: digest, accept_impact: true });
  assert.deepEqual(calls[4].body, { expected_content_digest: digest });
  assert.equal(calls[5].body.accept_impact, true);
  assert.throws(() => connection.experimentDefinition('../x'), /Invalid experiment identifier/);
  assert.throws(() => connection.lockExperimentVersion(versionId, { expected_content_digest: 'x' }, 'k'), /digest/);
  assert.throws(() => connection.listExperimentDefinitions('run'), /kind/);
  assert.throws(() => connection.moduleStatus('trading'), /module identifier/);
});

test('project modules use their own routes and removal is a keyed command', async () => {
  const calls = []; let lost = false;
  const connection = new ControlConnection(async (url, options) => {
    calls.push({ method: options?.method, path: new URL(url).pathname, key: options?.headers['Idempotency-Key'], body: options?.body && JSON.parse(options.body) });
    if (lost) throw new Error('network');
    return json(url.endsWith('/me') ? { principal_id: 'human', org_id: 'org', role: 'human' } : {});
  });
  await connection.connect(config());
  const project = { name: 'Study', modules: ['tessera.trading'], involvement_level: 'hands_on' };
  await connection.createProject(project, 'k0');
  await connection.listProjectModules('p1');
  await connection.activateProjectModule('p1', 'tessera.trading', null, 'k1');
  await connection.activateProjectModule('p1', 'tessera.trading', { config: { mode: 'data_only' } }, 'k2');
  await connection.deactivateProjectModule('p1', 'tessera.trading', 'k3');
  const path = '/projects/p1/modules';
  assert.deepEqual(calls.slice(1), [
    { method: 'POST', path: '/projects', key: 'k0', body: project },
    { method: 'GET', path, key: undefined, body: undefined },
    { method: 'POST', path: `${path}/tessera.trading/activate`, key: 'k1', body: {} },
    { method: 'POST', path: `${path}/tessera.trading/activate`, key: 'k2', body: { config: { mode: 'data_only' } } },
    { method: 'DELETE', path: `${path}/tessera.trading`, key: 'k3', body: {} },
  ]);
  assert.throws(() => connection.listProjectModules('../x'), /resource identifier/);
  assert.throws(() => connection.activateProjectModule('p1', 'trading', {}, 'k'), /module identifier/);
  assert.throws(() => connection.activateProjectModule('p1', 'tessera.trading', { config: [] }, 'k'), /module config/);
  assert.throws(() => connection.deactivateProjectModule('p1', 'tessera.trading'), /command identifier/);
  lost = true;
  await assert.rejects(connection.deactivateProjectModule('p1', 'tessera.trading', 'k4'), /outcome is unknown/);
});

const operatorDigest = 'd'.repeat(64);
const operatorRoutes = [
  ['campaigns', ['p1', { offset: 50, limit: 50 }], '/projects/p1/campaigns?offset=50&limit=50'],
  ['recentCampaigns', ['p1', { offset: 0, limit: 50 }], '/projects/p1/campaigns?offset=0&limit=50'],
  ['campaign', ['camp_1'], '/campaigns/camp_1'],
  ['campaignModule', ['camp_1'], '/campaigns/camp_1'],
  ['campaignResultsDigest', ['camp_1'], '/campaigns/camp_1/results-digest'],
  ['campaignWaveDigest', ['p1', 'wave.1'], '/projects/p1/campaign-waves/wave.1/results-digest?offset=0&limit=64'],
  ['approvalDelegations', ['p1', { status: 'active', offset: 0, limit: 200 }], '/projects/p1/approval-delegations?offset=0&limit=200&status=active'],
  ['unattendedAuthority', ['p1'], '/projects/p1/unattended-authority'],
  ['pendingCampaigns', ['deleg_1', { offset: 0, limit: 50 }], '/approval-delegations/deleg_1/pending-campaigns?offset=0&limit=50'],
  ['hostedAgents', ['p1'], '/projects/p1/agents'], ['hostedAgent', ['p1', 'chem-1'], '/projects/p1/agents/chem-1'],
  ['agentQuestions', ['p1'], '/projects/p1/agent-questions'],
  ['agentLog', ['p1', 'chem', { after: 7, runId: 'run:1' }], '/projects/p1/agents/chem/log?after=7&limit=200&run_id=run%3A1'],
  ['operatorHealth', [], '/operator/health'],
  ['approveCampaign', ['camp_1', { expected_revision: 1, expected_spec_digest: operatorDigest, no_review_delegation: true }, 'key'], '/campaigns/camp_1/approve',
    { expected_revision: 1, expected_spec_digest: operatorDigest, no_review_delegation: true }],
  ['rejectCampaign', ['camp_1', { expected_revision: 1, reason: 'no' }, 'key'], '/campaigns/camp_1/cancel', { expected_revision: 1, reason: 'Rejected: no' }],
  ['cancelCampaign', ['camp_1', { expected_revision: 2, reason: 'stop' }, 'key'], '/campaigns/camp_1/cancel', { expected_revision: 2, reason: 'stop' }],
  ['createApprovalDelegation', ['p1', { terms: { budget_ceiling_cents: 10, per_run_cap_cents: 5, allowed_providers: ['salad'] }, expires_at: '2027-01-01T00:00:00.000Z' }, 'key'],
    '/projects/p1/approval-delegations', { terms: { budget_ceiling_cents: 10, per_run_cap_cents: 5, allowed_providers: ['salad'] }, expires_at: '2027-01-01T00:00:00.000Z' }],
  ['revokeApprovalDelegation', ['deleg_1', { expected_revision: 1 }, 'key'], '/approval-delegations/deleg_1/revoke', { expected_revision: 1 }],
  ['answerAgentQuestion', ['p1', 'run:1', 'q.1', { answer: ' yes ' }, 'key'], '/projects/p1/agent-runs/run%3A1/questions/q.1/answer', { answer: 'yes' }],
  ['sayToAgent', ['p1', 'chem', { text: 'hi' }, 'key'], '/projects/p1/agents/chem/messages', { text: 'hi' }],
  ...['pause', 'resume', 'stop'].map(verb => [`${verb}Agent`, ['p1', 'chem', { reason: 'why' }, 'key'], `/projects/p1/agents/chem/${verb}`, { reason: 'why' }]),
];
async function operatorConnection({ kind = 'human_session', reply = () => json({}) } = {}) {
  const calls = [];
  const connection = new ControlConnection(async (url, options) => {
    if (url.endsWith('/me')) return json({ principal_id: 'human', org_id: 'org', role: 'human', kind });
    calls.push({ url, ...options }); return reply();
  });
  await connection.connect(config()); return { calls, connection };
}

test('campaign, delegation, agent and health methods use the exact control-plane routes', async () => {
  const { calls, connection } = await operatorConnection();
  assert.equal(connection.status().kind, 'human_session');
  for (const [method, args, path, body] of operatorRoutes) {
    await connection[method](...args);
    const call = calls.at(-1);
    assert.equal(call.url, `http://127.0.0.1:8765${path}`, method); assert.equal(call.method, body ? 'POST' : 'GET', method);
    assert.deepEqual(call.body === undefined ? undefined : JSON.parse(call.body), body, method);
    assert.equal(call.headers['Idempotency-Key'], body ? 'key' : undefined, method);
    if (body) assert.throws(() => connection[method](...args.slice(0, -1)), /command identifier/, method);
  }
});

test('operator methods refuse traversal, unknown fields and unbounded values before transport', async () => {
  const { calls, connection } = await operatorConnection();
  const approve = { expected_revision: 1, expected_spec_digest: operatorDigest };
  const terms = { budget_ceiling_cents: 10, per_run_cap_cents: 5, allowed_providers: ['salad'] };
  const expires_at = '2027-01-01T00:00:00Z';
  const refused = [
    ['campaign', '../me'], ['campaignWaveDigest', 'p1', '..'], ['campaignWaveDigest', 'p1', 'w', { limit: 65 }], ['campaigns', 'p1', { limit: 201 }],
    ['approvalDelegations', 'p1', { status: 'active&x=1' }], ['hostedAgent', 'p1', '..'], ['hostedAgent', 'p1', 'Upper'],
    ['agentLog', 'p1', 'chem', { after: -1 }], ['agentLog', 'p1', 'chem', { runId: 'a&b' }], ['agentLog', 'p1', 'chem', { limit: 201 }],
    ['answerAgentQuestion', 'p1', '..', 'q', { answer: 'x' }, 'key'], ['answerAgentQuestion', 'p1', 'run', '.', { answer: 'x' }, 'key'],
    ['answerAgentQuestion', 'p1', 'run', 'q', { answer: ' ' }, 'key'], ['sayToAgent', 'p1', 'chem', { text: 'x'.repeat(8001) }, 'key'],
    ['pauseAgent', 'p1', 'chem', { reason: 'x'.repeat(201) }, 'key'], ['stopAgent', 'p1', 'chem', { reason: 'x', runs: [] }, 'key'],
    ['approveCampaign', 'camp_1', { ...approve, expected_spec_digest: 'short' }, 'key'], ['approveCampaign', 'camp_1', { ...approve, preapprovals: [] }, 'key'],
    ['approveCampaign', 'camp_1', { ...approve, review_delegation_id: 'deleg_1', no_review_delegation: true }, 'key'],
    ['rejectCampaign', 'camp_1', { expected_revision: 1, reason: '' }, 'key'], ['cancelCampaign', 'camp_1', { expected_revision: 0, reason: 'x' }, 'key'],
    ['createApprovalDelegation', 'p1', { terms: { ...terms, per_run_cap_cents: 11 }, expires_at }, 'key'],
    ['createApprovalDelegation', 'p1', { terms: { ...terms, module_rule: {} }, expires_at }, 'key'],
    ['createApprovalDelegation', 'p1', { terms, expires_at: '2027-01-01' }, 'key'], ['revokeApprovalDelegation', 'deleg_1', {}, 'key'],
  ];
  for (const [method, ...args] of refused) assert.throws(() => connection[method](...args), /Invalid|required/, `${method} ${JSON.stringify(args).slice(0, 80)}`);
  assert.equal(calls.length, 0);
});

const PROPOSAL = `smp_${'0'.repeat(32)}`;
const DECISION = { expected_digest: 'a'.repeat(64) };
async function trading(respond) {
  const calls = [];
  const connection = new ControlConnection(async (url, options) => {
    if (url.endsWith('/me')) return json({ principal_id: 'human', org_id: 'org', kind: 'local_owner' });
    calls.push({ url, ...options });
    return respond(url, options);
  });
  await connection.connect(config());
  return { connection, calls };
}

test('a Trading refusal returns its bounded code and never the response text', async () => {
  for (const [status, body, code] of [
    [409, { detail: 'PRIVATE_SENTINEL', code: 'trading_module_disabled' }, 'trading_module_disabled'],
    [409, { detail: 'PRIVATE_SENTINEL', code: 'restore_hold_active' }, 'restore_hold_active'],
    [404, { detail: 'PRIVATE_SENTINEL' }, null], [422, { detail: 'PRIVATE_SENTINEL', code: 'invalid_request' }, 'invalid_request'],
    [500, { code: 'PRIVATE_SENTINEL' }, null], [409, { code: 'a'.repeat(65) }, null], [409, { code: ['PRIVATE_SENTINEL'] }, null],
    [409, { code: 'ok\n' }, null], [409, null, null], [409, { detail: 'PRIVATE_SENTINEL'.repeat(5000), code: 'not_read' }, null]]) {
    const { connection } = await trading(() => json(body, status));
    for (const result of [await connection.tradingSummary(), await connection.tradingRejectProposal(PROPOSAL, DECISION, 'key')]) {
      assert.deepEqual(result, { ok: false, status, code, sent: true });
      assert.doesNotMatch(JSON.stringify(result), /PRIVATE_SENTINEL/);
    }
    assert.equal(connection.status().id, 'one');
  }
  for (const body of ['<h1>PRIVATE_SENTINEL</h1>', null]) {
    const { connection } = await trading(() => new Response(body, { status: 503 }));
    assert.deepEqual(await connection.tradingSummary(), { ok: false, status: 503, code: null, sent: true });
    assert.equal(connection.status().health, 'offline');
  }
});

test('a refused module list or plan definition is an error that keeps the connection; a 401 still ends it', async () => {
  const reads = [connection => connection.listModules(), connection => connection.listExperimentDefinitions(null), connection => connection.experimentDefinition(`rexp_${'a'.repeat(32)}`)];
  for (const read of reads) for (const [status, kept] of [[403, true], [404, true], [500, true], [401, false]]) {
    const { connection } = await trading(() => json({ detail: 'PRIVATE_SENTINEL' }, status));
    await assert.rejects(read(connection), error => error.message.includes(`(${status})`) && !error.message.includes('PRIVATE_SENTINEL'));
    assert.equal(connection.status() !== null, kept, `${read} ${status}`);
  }
  const { connection } = await trading(() => json({ modules: [] })); assert.deepEqual(await connection.listModules(), { modules: [] });
});

test('a refused module read carries its HTTP status beside the fixed words', async () => {
  for (const read of [connection => connection.listModules(), connection => connection.listProjectModules('p1')]) for (const status of [401, 403, 404, 500]) {
    const { connection } = await trading(() => json({ detail: 'PRIVATE_SENTINEL' }, status));
    await assert.rejects(read(connection), error => error.httpStatus === status && !error.message.includes('PRIVATE_SENTINEL'));
  }
});

test('a 503 on a module list or plan definition read keeps the specific not ready advice', async () => {
  for (const read of [connection => connection.listModules(), connection => connection.listExperimentDefinitions(null), connection => connection.experimentDefinition(`rexp_${'a'.repeat(32)}`)]) {
    const { connection } = await trading(() => json({ detail: 'PRIVATE_SENTINEL' }, 503));
    await assert.rejects(read(connection), { message: 'Control plane is unavailable or not ready (503). Check service readiness and schema compatibility, then reconnect.' });
    assert.equal(connection.status().health, 'offline');
  }
});

test('only the module-in-use conflict is explained as unfinished campaigns', async () => {
  for (const [body, expected] of [[{ code: 'module_in_use_by_active_campaigns', detail: 'PRIVATE_SENTINEL' }, /^Unfinished campaigns in this project/],
    [{ code: 'idempotency_conflict' }, /^Control request failed \(409\)/], [{ detail: 'PRIVATE_SENTINEL' }, /^Control request failed \(409\)/]]) {
    const { connection } = await trading(() => json(body, 409));
    await assert.rejects(connection.deactivateProjectModule('p1', 'tessera.trading', 'k1'), error => expected.test(error.message) && !error.message.includes('PRIVATE_SENTINEL'));
  }
});

test('a campaign refused for a module its project does not use, and a module that is not installed, say so', async () => {
  const approval = { expected_revision: 1, expected_spec_digest: 'a'.repeat(64) };
  const refused = await trading(() => json({ code: 'module_not_activated_on_project', detail: 'PRIVATE_SENTINEL' }, 409));
  await assert.rejects(refused.connection.approveCampaign('c1', approval, 'k1'), { message: 'This project does not use the domain module that the campaign names. The owner adds it under Domain modules in the project.' });
  const missing = await trading(() => json({ code: 'module_not_installed', detail: 'PRIVATE_SENTINEL' }, 400));
  await assert.rejects(missing.connection.activateProjectModule('p1', 'tessera.robotics', null, 'k1'), /^Error: This module is not installed on the server/);
  const other = await trading(() => json({ code: 'module_config_invalid', detail: 'PRIVATE_SENTINEL' }, 400));
  await assert.rejects(other.connection.activateProjectModule('p1', 'tessera.robotics', null, 'k1'), /^Error: Control request failed \(400\)/);
});

test('a campaign refused for a module that is disabled on the server says who can enable it', async () => {
  const approval = { expected_revision: 1, expected_spec_digest: 'a'.repeat(64) };
  const refused = await trading(() => json({ code: 'module_disabled_on_server', detail: 'PRIVATE_SENTINEL' }, 409));
  await assert.rejects(refused.connection.approveCampaign('c1', approval, 'k1'), { message: 'This campaign needs a domain module that is not enabled on this server. The owner can enable it on the Modules page, then try again.' });
  const other = await trading(() => json({ code: 'module_disabled_on_server' }, 400));
  await assert.rejects(other.connection.approveCampaign('c1', approval, 'k1'), /^Error: Control request failed \(400\)/);
});

test('a Trading 403 keeps the connection, a Trading 401 ends it, and other 403s still end it', async () => {
  const denied = await trading(() => json({ code: 'forbidden' }, 403));
  assert.deepEqual(await denied.connection.tradingSecmasterStatus(), { ok: false, status: 403, code: 'forbidden', sent: true });
  assert.equal(denied.connection.status().health, 'online');
  await assert.rejects(denied.connection.projects(), /403/);
  assert.equal(denied.connection.status(), null);
  const expired = await trading(() => json({ code: 'unauthorized' }, 401));
  assert.deepEqual(await expired.connection.tradingSummary(), { ok: false, status: 401, code: 'unauthorized', sent: true });
  assert.equal(expired.connection.status(), null);
  await assert.rejects(expired.connection.tradingSummary(), /Select an authenticated connection/);
});

test('an unanswered Trading request has no status, and a changed connection still throws', async () => {
  for (const respond of [() => { throw new Error('PRIVATE_SENTINEL'); }, () => new Response('not JSON')]) {
    const { connection, calls } = await trading(respond);
    assert.deepEqual(await connection.tradingRunBuild(PROPOSAL, DECISION, 'key'), { ok: false, status: null, code: null, sent: true });
    assert.equal(connection.status().health, 'offline');
    assert.equal(calls.length, 1, 'a decision is never repeated');
  }
  for (const status of [200, 401, 409]) {
    let finish;
    const { connection } = await trading(() => new Promise(resolve => { finish = resolve; }));
    const pending = connection.tradingSummary();
    await connection.connect(config('two', tokenB));
    finish(json({ code: 'old' }, status));
    await assert.rejects(pending, /Connection changed/);
    assert.equal(connection.status().id, 'two');
  }
});

test('only the archive status and the build run may take 120 seconds', async t => {
  const { connection } = await trading(() => json({}));
  const delays = [];
  const real = globalThis.setTimeout;
  t.mock.method(globalThis, 'setTimeout', (callback, delay, ...rest) => { delays.push(delay); return real(callback, delay, ...rest); });
  await connection.tradingArchiveStatus();
  await connection.tradingRunBuild(PROPOSAL, DECISION, 'key');
  await connection.tradingSummary();
  await connection.tradingRejectProposal(PROPOSAL, DECISION, 'key');
  await connection.projects();
  assert.deepEqual(delays, [120000, 120000, 15000, 15000, 15000]);
});

test('Trading requests are exact, owner-labelled and refuse bad input before transport', async () => {
  const { connection, calls } = await trading(() => json({ ok: 1 }));
  const at = '2026-01-02T03:04:05Z'; const security = `sm_${'0'.repeat(16)}`; const item = `rv_${'0'.repeat(16)}`; const digest = 'a'.repeat(64);
  const path = () => calls.at(-1).url.slice('http://127.0.0.1:8765'.length);
  for (const [line, method, ...args] of [
    ['/trading/preview?offset=0&limit=50', 'tradingPreview'], ['/trading/preview?scenario=high_cost&offset=5&limit=10', 'tradingPreview', { scenario: 'high_cost', limit: 10, offset: 5 }],
    ['/trading/inspect/diagnostics/timing-ic?offset=0&limit=50', 'tradingInspectDiagnosticsTimingIc'], ['/trading/inspect/tournament/seasons/s-1?offset=0&limit=100', 'tradingInspectTournamentRankings', 's-1', { limit: 100 }],
    ['/trading/data/secmaster/audit', 'tradingSecmasterAudit'], ['/trading/data/secmaster/resolve?ticker=BRK.B&on=2026-01-02&as_of=2026-01-02T03%3A04%3A05Z', 'tradingSecmasterResolve', 'BRK.B', '2026-01-02', at],
    [`/trading/data/secmaster/securities/${security}/final-return?policy_ref=base%40${digest}`, 'tradingSecmasterFinalReturn', security, { policyRef: `base@${digest}` }]]) {
    assert.deepEqual(await connection[method](...args), { ok: true, value: { ok: 1 } });
    assert.equal(path(), line);
    assert.equal(calls.at(-1).method, 'GET');
    assert.equal(calls.at(-1).headers['Idempotency-Key'], undefined);
  }
  const resolution = { values: { reason: 'acquired', cash_per_share: 12.5, final_price: null }, rationale: 'Read the filing.' };
  await connection.tradingResolveReviewItem(item, resolution, 'key-1');
  assert.equal(path(), `/trading/data/secmaster/review/${item}/resolve`);
  assert.deepEqual(JSON.parse(calls.at(-1).body), { values: { reason: 'acquired', cash_per_share: 12.5 }, rationale: 'Read the filing.' });
  assert.equal(calls.at(-1).headers['Idempotency-Key'], 'key-1');
  assert.equal(calls.at(-1).headers['X-Tessera-Automation'], OWNER_AUTOMATION_LABEL);
  const before = calls.length;
  assert.throws(() => connection.tradingInspectTournamentRankings('../summary'), /season/);
  assert.throws(() => connection.tradingInspectStress({ limit: 101 }), /page bounds/);
  assert.throws(() => connection.tradingApprovePolicy(PROPOSAL, { ...DECISION, extra: 1 }, 'key'), /decision/);
  await assert.rejects(connection.tradingApprovePolicy(PROPOSAL, DECISION), /explicit command identifier/);
  assert.equal(calls.length, before);
});

const INBOX_ITEM = 'agent_question:p1~run:1~q.1';
const INBOX_DECISION = { action: 'answer', subject_digest: 'd'.repeat(64), expected_revision: 1, message: 'yes' };
const LEVEL = { level: 'escalation', reason: 'why', scope_kind: 'agent', scope_id: 'chem', expected_revision: 0 };
const inboxCommands = [
  ['decideInboxItem', [INBOX_ITEM, INBOX_DECISION], '/inbox/agent_question%3Ap1~run%3A1~q.1/decide', INBOX_DECISION],
  ['acknowledgeInboxItem', [INBOX_ITEM], '/inbox/agent_question%3Ap1~run%3A1~q.1/acknowledge', {}],
  ['snoozeInboxItem', [INBOX_ITEM, { snoozed_until: '2027-01-01T00:00:00.000Z' }], '/inbox/agent_question%3Ap1~run%3A1~q.1/snooze', { snoozed_until: '2027-01-01T00:00:00.000Z' }],
  ['setInvolvement', ['p1', LEVEL], '/projects/p1/involvement', LEVEL],
];

test('inbox and involvement methods use the exact control-plane routes, bodies and command identifiers', async () => {
  const { connection, calls } = await trading(() => json({ value: 1 }));
  for (const [method, args, path] of [
    ['ownerInbox', [null], '/inbox?include_snoozed=false&limit=50'],
    ['ownerInbox', ['p1', { kind: 'agent_question', includeSnoozed: true, cursor: 'YQ==', limit: 200 }], '/projects/p1/inbox?kind=agent_question&include_snoozed=true&cursor=YQ%3D%3D&limit=200'],
    ['involvement', ['p1', { campaignId: null, agent: null }], '/projects/p1/involvement'],
    ['involvement', ['p1', { campaignId: 'camp_1' }], '/projects/p1/involvement?campaign_id=camp_1'],
    ['involvement', ['p1', { agent: 'chem' }], '/projects/p1/involvement?agent=chem']]) {
    assert.deepEqual(await connection[method](...args), { ok: true, value: { value: 1 } }, path);
    assert.equal(calls.at(-1).url, `http://127.0.0.1:8765${path}`); assert.equal(calls.at(-1).method, 'GET');
  }
  for (const [method, args, path, body] of inboxCommands) {
    await connection[method](...args, 'key'); const call = calls.at(-1);
    assert.equal(call.url, `http://127.0.0.1:8765${path}`); assert.equal(call.method, 'POST');
    assert.deepEqual(JSON.parse(call.body), body); assert.equal(call.headers['Idempotency-Key'], 'key');
    const before = calls.length;
    await assert.rejects(async () => connection[method](...args), /command identifier/, method); assert.equal(calls.length, before);
  }
});

test('a refused inbox command keeps the connection and returns only the status and code', async () => {
  for (const [status, body, code] of [[403, { detail: 'PRIVATE_SENTINEL' }, null], [409, { detail: 'PRIVATE_SENTINEL', code: 'item_changed' }, 'item_changed']]) {
    const { connection } = await trading(() => json(body, status));
    for (const [method, args] of inboxCommands) assert.deepEqual(await connection[method](...args, 'key'), { ok: false, status, code, sent: true });
    assert.notEqual(connection.status(), null);
  }
});

const privateRecord = { project_id: 'p1', memory_id: 'mem_PRIVATE', title: 'PRIVATE', body: 'PRIVATE', tags: ['PRIVATE'], author_agent: 'PRIVATE', updated_at: '2030-01-01T00:00:00.5Z' };
const memoryList = (changes = {}) => ({ records: [privateRecord], next_cursor: 'PRIVATE', total: 7, limit: 1, offset: 0, quota_warning: true, boundary: 'PRIVATE',
  quota: { active_records: 3, max_records: 2000, by_kind: { fact: { active_records: 2, max_records: 500 }, lesson: { active_records: 1 }, decision: { active_records: 0 }, PRIVATE: { active_records: 1 } } }, ...changes });

test('agent memory counts read at most one record and pass on no text or identifier', async () => {
  let reply = memoryList(); const { connection, calls } = await trading(() => json(reply));
  for (const [part, query, answer] of [['pinned', 'pinned=true&limit=1', memoryList()], ['unpinned', 'pinned=false&limit=1', memoryList()],
    ['archived', `status=archived&limit=1&offset=${Number.MAX_SAFE_INTEGER}`, memoryList({ records: [] })]]) {
    reply = answer;
    assert.deepEqual(await connection.agentMemoryCounts('p1', part), { ok: true, value: { total: 7, active: 3, max_active: 2000, near_limit: true, by_kind: { fact: 2, lesson: 1 },
      newest_at: part === 'archived' ? null : '2030-01-01T00:00:00.5Z' } });
    assert.equal(calls.at(-1).url, `http://127.0.0.1:8765/projects/p1/memory-records?${query}`); assert.equal(calls.at(-1).method, 'GET');
  }
  reply = memoryList({ records: [{ ...privateRecord, updated_at: 'PRIVATE' }] }); assert.equal((await connection.agentMemoryCounts('p1', 'pinned')).value.newest_at, null);
  for (const bad of [null, {}, memoryList({ total: '7' }), memoryList({ quota: null }), memoryList({ records: null }), memoryList({ records: [null] }), memoryList({ records: [{ ...privateRecord, project_id: 'p2' }] }), memoryList({ records: [privateRecord, privateRecord] })]) {
    reply = bad; await assert.rejects(connection.agentMemoryCounts('p1', 'pinned'), error => /usable agent memory counts/.test(error.message) && !/PRIVATE/.test(error.message));
  }
  const before = calls.length;
  for (const args of [['p1'], ['p1', 'all'], ['p1', 'constructor'], ['p1', { query: 'x' }], ['../p1', 'pinned']]) await assert.rejects(connection.agentMemoryCounts(...args), /Invalid/);
  assert.equal(calls.length, before);
});

test('shared contexts pass on only their form, classification and time', async () => {
  const shared = { id: 'PRIVATE', project_id: 'p1', credential_id: 'PRIVATE', destination: 'PRIVATE', title: 'PRIVATE', body: 'PRIVATE', classification: 'project', created_at: '2030-01-01T00:00:00Z' };
  let reply = { contexts: [shared, { ...shared, artifact_id: 'PRIVATE', content_base64: 'PRIVATE', classification: 'PRIVATE', created_at: 'PRIVATE' }, { project_id: 'p1', classification: 'public', created_at: '2030-01-01T00:00:00Z', artifact: true }, { ...shared, project_id: 'p2' }, null] };
  const { connection, calls } = await trading(() => json(reply));
  assert.deepEqual(await connection.agentContextFacts('p1', { offset: 40, limit: 40 }), { ok: true, value: { contexts: [
    { created_at: '2030-01-01T00:00:00Z', classification: 'project', artifact: false }, { created_at: null, classification: null, artifact: true },
    { created_at: '2030-01-01T00:00:00Z', classification: 'public', artifact: true }, null, null] } });
  assert.equal(calls.at(-1).url, 'http://127.0.0.1:8765/projects/p1/agent-contexts?offset=40&limit=40'); assert.equal(calls.at(-1).method, 'GET');
  for (const [next_offset, kept] of [[null, true], [41, true], [80, true], [40, false], [0, false], [-1, false], [80.5, false], ['80', false], ['PRIVATE', false], [true, false], [{ id: 'PRIVATE' }, false], [undefined, false]]) {
    reply = { contexts: [], next_offset }; assert.deepEqual(await connection.agentContextFacts('p1', { offset: 40 }), { ok: true, value: { contexts: [], ...(kept ? { next_offset } : {}) } });
  }
  reply = { contexts: 'PRIVATE' }; await assert.rejects(connection.agentContextFacts('p1'), /usable shared contexts/);
  const before = calls.length;
  for (const page of [{ limit: 41 }, { limit: 0 }, { offset: -1 }, { offset: 0, query: 'x' }]) await assert.rejects(connection.agentContextFacts('p1', page), /Invalid page bounds/);
  await assert.rejects(connection.agentContextFacts('../p1'), /identifier/); assert.equal(calls.length, before);
});

test('a refused or late memory read gives its status only, and ends the connection only for 401', async () => {
  for (const status of [401, 403, 404, 408, 503]) for (const args of [['agentMemoryCounts', 'p1', 'pinned'], ['agentContextFacts', 'p1']]) {
    const { connection } = await trading(() => json({ detail: 'PRIVATE' }, status)); const [method, ...rest] = args;
    assert.deepEqual(await connection[method](...rest), { ok: false, status, code: null, sent: true });
    assert.equal(connection.status() === null, status === 401, `${method} ${status}`);
  }
});

const mcpCustom = { kind: 'custom', slug: 'lab_tools', display_name: 'Lab tools', endpoint_url: 'https://mcp.example.com/v1', auth_mode: 'none',
  egress_destinations: [{ host: 'mcp.example.com', port: 443 }] };
const mcpAdmit = { expected_revision: 1, expected_admission_digest: operatorDigest, acknowledge_data_flow: true };
const mcpPolicy = { expected_revision: 2, tools: [{ upstream_name: 'Search Docs', effect_class: 'read_only', approval_rule: 'default' }] };
const mcpReview = { decision: 'approve', expected_catalog_sha256: operatorDigest, reason: 'reviewed' };
const mcpGrant = { agent_principal_id: 'agent_1', connection_id: 'link_1', tool_names: ['search'], max_effect_class: 'read_only',
  allow_unattended: true, max_calls_per_day: 5, expires_at: '2027-01-01T00:00:00Z' };
const { tool_names: _names, ...mcpClassGrant } = { ...mcpGrant, tool_class: 'read_only' };
const mcpSealed = { secret_version: 1, kek_id: 'kek-1', secret_blob_sha256: operatorDigest };
const mcpLink = { connector_id: 'conn_1', principal_kind: 'service_account', external_account_label: ' docs-bot ' };
const mcpDecision = { decision: 'approve', expected_args_sha256: operatorDigest };
const mcpRoutes = [
  // method, arguments, verb, path; a command sends its body argument unchanged.
  ['listMcpConnectors', [], 'GET', '/mcp-connectors'],
  ['getMcpConnector', ['conn_1'], 'GET', '/mcp-connectors/conn_1'],
  ['listMcpConnectorSnapshots', ['conn_1'], 'GET', '/mcp-connectors/conn_1/snapshots'],
  ['listMcpConnections', [{ offset: 0, limit: 50 }], 'GET', '/mcp-connections?offset=0&limit=50'],
  ['listMcpConnections', [{ connectorId: 'conn_1', offset: 50, limit: 50 }], 'GET', '/mcp-connections?offset=50&limit=50&connector_id=conn_1'],
  ['listProjectMcpGrants', ['p1', { connectionId: 'link_1', status: 'active', offset: 0, limit: 50 }], 'GET', '/projects/p1/mcp-grants?offset=0&limit=50&connection_id=link_1&status=active'],
  ['listProjectAgentToolApprovals', ['p1', { offset: 0, limit: 50 }], 'GET', '/projects/p1/agent-tool-approvals?offset=0&limit=50&status=pending'],
  ['listProjectMcpCalls', ['p1', { offset: 0, limit: 50 }], 'GET', '/projects/p1/mcp-calls?offset=0&limit=50'],
  ['listProjectMcpCalls', ['p1', { agentId: 'agent_1', personId: 'human_1', connectorId: 'conn_1', outcome: 'refused', offset: 0, limit: 50 }], 'GET',
    '/projects/p1/mcp-calls?offset=0&limit=50&agent_id=agent_1&person_id=human_1&connector_id=conn_1&outcome=refused'],
  ['createMcpConnector', [{ kind: 'catalog', catalog_key: 'linear' }, 'key'], 'POST', '/mcp-connectors'],
  ['createMcpConnector', [mcpCustom, 'key'], 'POST', '/mcp-connectors'],
  ['admitMcpConnector', ['conn_1', mcpAdmit, 'key'], 'POST', '/mcp-connectors/conn_1/admit'],
  ['revokeMcpConnector', ['conn_1', { expected_revision: 1, reason: 'done' }, 'key'], 'POST', '/mcp-connectors/conn_1/revoke'],
  ['testMcpConnector', ['conn_1', {}, 'key'], 'POST', '/mcp-connectors/conn_1/test'],
  ['testMcpConnector', ['conn_1', { connection_id: 'link_1' }, 'key'], 'POST', '/mcp-connectors/conn_1/test'],
  ['reviewMcpConnectorSnapshot', ['conn_1', 'snap_1', mcpReview, 'key'], 'POST', '/mcp-connectors/conn_1/snapshots/snap_1/review'],
  ['updateMcpConnectorToolPolicy', ['conn_1', mcpPolicy, 'key'], 'PUT', '/mcp-connectors/conn_1/tool-policy'],
  ['updateMcpConnectorToolPolicy', ['conn_1', { ...mcpPolicy, confirm_loosening: true }, 'key'], 'PUT', '/mcp-connectors/conn_1/tool-policy'],
  ['createMcpConnection', [mcpLink, 'key'], 'POST', '/mcp-connections'],
  ['createMcpConnection', [{ ...mcpLink, principal_kind: 'user_delegated', external_account_hash: operatorDigest, granted_scopes: ['docs:read'],
    secret: { ...mcpSealed, secret_expires_at: '2027-06-01T02:00:00+02:00' } }, 'key'], 'POST', '/mcp-connections'],
  ['confirmMcpConnection', ['link_1', { expected_account_label: ' Docs-Bot ' }, 'key'], 'POST', '/mcp-connections/link_1/confirm'],
  ['revokeMcpConnection', ['link_1', { reason: 'done' }, 'key'], 'POST', '/mcp-connections/link_1/revoke'],
  ['startMcpOAuth', ['conn_1', { principal_kind: 'service_account' }, 'key'], 'POST', '/mcp-connectors/conn_1/oauth/start'],
  ['startMcpOAuth', ['conn_1', { principal_kind: 'user_delegated', connection_id: 'link_1' }, 'key'], 'POST', '/mcp-connectors/conn_1/oauth/start'],
  ['confirmMcpOAuthFlow', ['flow_1', { expected_account_label: ' Ada <ada@example.com> ' }, 'key'], 'POST', '/mcp-oauth-flows/flow_1/confirm'],
  ['createProjectMcpGrant', ['p1', mcpGrant, 'key'], 'POST', '/projects/p1/mcp-grants'],
  ['createProjectMcpGrant', ['p1', mcpClassGrant, 'key'], 'POST', '/projects/p1/mcp-grants'],
  ['revokeProjectMcpGrant', ['p1', 'grant_1', { reason: 'done' }, 'key'], 'POST', '/projects/p1/mcp-grants/grant_1/revoke'],
  ['decideProjectAgentToolApproval', ['p1', 'appr_1', mcpDecision, 'key'], 'POST', '/projects/p1/agent-tool-approvals/appr_1/decide'],
  ['decideProjectAgentToolApproval', ['p1', 'appr_1', { ...mcpDecision, decision: 'deny', reason: 'no' }, 'key'], 'POST', '/projects/p1/agent-tool-approvals/appr_1/decide'],
];

test('MCP methods use the exact control-plane routes, verbs, bodies and command keys', async () => {
  const { calls, connection } = await operatorConnection({ kind: 'local_owner' });
  for (const [method, args, verb, path] of mcpRoutes) {
    await connection[method](...args);
    const call = calls.at(-1); const command = verb !== 'GET';
    assert.equal(call.url, `http://127.0.0.1:8765${path}`, method); assert.equal(call.method, verb, method);
    assert.deepEqual(call.body === undefined ? undefined : JSON.parse(call.body), command ? args.at(-2) : undefined, method);
    assert.equal(call.headers['Idempotency-Key'], command ? 'key' : undefined, method);
    if (command) assert.throws(() => connection[method](...args.slice(0, -1)), /command identifier/, method);
  }
  assert.equal(calls.length, mcpRoutes.length);
});

test('MCP methods refuse traversal, unknown or secret fields and unbounded values before transport', async () => {
  const { calls, connection } = await operatorConnection({ kind: 'local_owner' });
  const custom = changes => ['createMcpConnector', { ...mcpCustom, ...changes }, 'key'];
  const grant = changes => ['createProjectMcpGrant', 'p1', { ...mcpGrant, ...changes }, 'key'];
  const tool = mcpPolicy.tools[0];
  const link = changes => ['createMcpConnection', { ...mcpLink, ...changes }, 'key'];
  const sealed = changes => link({ secret: { ...mcpSealed, ...changes } });
  const refused = [
    ['getMcpConnector', '../me'], ['listMcpConnectorSnapshots', '..'], ['listMcpConnections', { limit: 201 }], ['listMcpConnections', { connectorId: 'a&b' }],
    ['listProjectMcpGrants', 'p1', { status: 'active&x=1' }], ['listProjectAgentToolApprovals', 'p1', { status: 'all' }],
    ['listProjectMcpCalls', 'p1', { outcome: 'ok' }], ['listProjectMcpCalls', 'p1', { agentId: '../x' }], ['listProjectMcpCalls', '../p', {}],
    ['createMcpConnector', { kind: 'catalog', catalog_key: 'Linear' }, 'key'], ['createMcpConnector', { kind: 'catalog', catalog_key: 'linear', endpoint_url: 'https://evil.example' }, 'key'],
    ['createMcpConnector', undefined, 'key'], custom({ kind: 'other' }), custom({ token: 'PRIVATE_SENTINEL' }), custom({ auth_mode: 'oauth_pkce' }),
    ...['http://mcp.example.com/', 'https://mcp.example.com:8443/', 'https://u:p@mcp.example.com/', 'https://mcp.example.com/?key=1', 'https://mcp.example.com/#x', 'https://127.0.0.1/', 'https://localhost/', 'nonsense']
      .map(endpoint_url => custom({ endpoint_url })),
    custom({ egress_destinations: [] }), custom({ egress_destinations: [{ host: 'other.example.com', port: 443 }] }),
    custom({ egress_destinations: [{ host: 'mcp.example.com', port: 80 }] }), custom({ egress_destinations: [{ host: '*.example.com', port: 443 }, ...mcpCustom.egress_destinations] }),
    custom({ egress_destinations: [...mcpCustom.egress_destinations, ...mcpCustom.egress_destinations] }),
    ['admitMcpConnector', 'conn_1', { ...mcpAdmit, acknowledge_data_flow: false }, 'key'], ['admitMcpConnector', 'conn_1', { ...mcpAdmit, expected_admission_digest: 'short' }, 'key'],
    ['admitMcpConnector', 'conn_1', { ...mcpAdmit, expected_revision: 0 }, 'key'],
    ['revokeMcpConnector', 'conn_1', { expected_revision: 1, reason: ' ' }, 'key'], ['revokeMcpConnector', 'conn_1', { reason: 'x' }, 'key'],
    ['testMcpConnector', 'conn_1', { token: 'PRIVATE_SENTINEL' }, 'key'],
    ['reviewMcpConnectorSnapshot', 'conn_1', '..', mcpReview, 'key'], ['reviewMcpConnectorSnapshot', 'conn_1', 'snap_1', { ...mcpReview, decision: 'accept' }, 'key'],
    ['reviewMcpConnectorSnapshot', 'conn_1', 'snap_1', { ...mcpReview, expected_catalog_sha256: 'x' }, 'key'], ['reviewMcpConnectorSnapshot', 'conn_1', 'snap_1', { ...mcpReview, reason: '' }, 'key'],
    ['updateMcpConnectorToolPolicy', 'conn_1', { ...mcpPolicy, tools: [] }, 'key'], ['updateMcpConnectorToolPolicy', 'conn_1', { ...mcpPolicy, tools: [tool, tool] }, 'key'],
    ['updateMcpConnectorToolPolicy', 'conn_1', { ...mcpPolicy, tools: [{ ...tool, effect_class: 'safe' }] }, 'key'], ['updateMcpConnectorToolPolicy', 'conn_1', { ...mcpPolicy, confirm_loosening: false }, 'key'],
    ['createMcpConnection', undefined, 'key'], link({ connector_id: '../x' }), link({ principal_kind: 'owner' }), link({ external_account_label: ' ' }), link({ external_account_label: 'x'.repeat(201) }),
    link({ external_account_hash: 'short' }), link({ granted_scopes: 'docs:read' }), link({ granted_scopes: [' '] }), link({ granted_scopes: Array(101).fill('a') }),
    ...['token', 'password', 'access_token', 'owner_principal_id', 'state'].map(field => link({ [field]: 'PRIVATE_SENTINEL' })),
    link({ secret: 'PRIVATE_SENTINEL' }), link({ secret: null }), link({ secret: { secret_version: 1 } }), sealed({ token: 'PRIVATE_SENTINEL' }), sealed({ value: 'PRIVATE_SENTINEL' }),
    sealed({ secret_version: 0 }), sealed({ secret_version: '1' }), sealed({ kek_id: 'KEK 1' }), sealed({ secret_blob_sha256: 'PRIVATE_SENTINEL' }), sealed({ secret_expires_at: 'tomorrow' }), sealed({ secret_expires_at: '2027-06-01T00:00:00' }),
    ['confirmMcpConnection', '../x', { expected_account_label: 'a' }, 'key'], ['confirmMcpConnection', 'link_1', { expected_account_label: ' ' }, 'key'],
    ['confirmMcpConnection', 'link_1', {}, 'key'], ['confirmMcpConnection', 'link_1', { expected_account_label: 'a', token: 'PRIVATE_SENTINEL' }, 'key'],
    ['revokeMcpConnection', 'link_1', { reason: 'x'.repeat(501) }, 'key'], ['startMcpOAuth', 'conn_1', { principal_kind: 'agent' }, 'key'],
    ['startMcpOAuth', 'conn_1', { principal_kind: 'service_account', redirect_uri: 'https://evil.example' }, 'key'],
    ['confirmMcpOAuthFlow', 'flow_1', { expected_account_label: '' }, 'key'], ['confirmMcpOAuthFlow', 'flow_1', { expected_account_label: 'a', code: 'x' }, 'key'],
    grant({ tool_class: 'read_only' }), grant({ tool_names: undefined }), grant({ tool_names: undefined, tool_class: 'reads' }), grant({ reason: 'note' }), grant({ tool_names: ['*'] }), grant({ tool_names: ['a', 'a'] }), grant({ max_effect_class: 'write_external' }),
    grant({ max_calls_per_day: 0 }), grant({ expires_at: '2027-01-01' }), grant({ allow_unattended: 'yes' }), grant({ extra: 1 }),
    ['revokeProjectMcpGrant', 'p1', '../x', { reason: 'r' }, 'key'],
    ['decideProjectAgentToolApproval', 'p1', 'appr_1', { ...mcpDecision, decision: 'always' }, 'key'], ['decideProjectAgentToolApproval', 'p1', 'appr_1', { decision: 'approve' }, 'key'],
  ];
  for (const [method, ...args] of refused) {
    assert.throws(() => connection[method](...args), error => error instanceof ConnectionError && !error.message.includes('PRIVATE_SENTINEL'),
      `${method} ${JSON.stringify(args).slice(0, 120)}`);
  }
  assert.equal(calls.length, 0);
});

test('identities the control plane would refuse never reach an MCP route, so the session survives', async () => {
  for (const identity of [{ role: 'agent', kind: 'agent' }, { role: 'member', kind: 'human_session' }, { role: 'human', kind: 'worker' }, { role: 'human' }, {}]) {
    let sent = 0;
    const connection = new ControlConnection(async url => {
      if (url.endsWith('/me')) return json({ principal_id: 'other', org_id: 'org', ...identity });
      sent++; return json({}, 403);
    });
    await connection.connect(config());
    for (const [method, args] of mcpRoutes) assert.throws(() => connection[method](...args), /Nothing was sent/, `${method} as ${JSON.stringify(identity)}`);
    assert.equal(sent, 0); assert.equal(connection.status().id, 'one');
  }
});

test('only the root owner can send the connection registration, confirmation and call audit routes', async () => {
  let sent = 0;
  const connection = new ControlConnection(async url => {
    if (url.endsWith('/me')) return json({ principal_id: 'ada', org_id: 'org', role: 'human', kind: 'human_session' });
    sent++; return json({});
  });
  assert.throws(() => connection.createMcpConnection(mcpLink, 'key'), /Select an authenticated connection/);
  await connection.connect(config());
  assert.throws(() => connection.createMcpConnection(mcpLink, 'key'), /Only the root owner .*Nothing was sent/);
  assert.throws(() => connection.confirmMcpConnection('link_1', { expected_account_label: 'a' }, 'key'), /Only the root owner .*Nothing was sent/);
  for (const page of [{ offset: 0, limit: 50 }, { personId: 'ada', offset: 0, limit: 50 }]) assert.throws(() => connection.listProjectMcpCalls('p1', page), /Only the root owner can read the call audit. Nothing was sent/);
  assert.equal(sent, 0); await connection.listMcpConnections(); assert.equal(sent, 1);
});

test('MCP connection refusals name their code in fixed words, never in the server\'s', async () => {
  for (const code of ['external_account_mismatch', 'invalid_record', 'owner_only', 'user_delegated_unavailable', 'mcp_state_conflict']) {
    const { connection } = await operatorConnection({ kind: 'local_owner', reply: () => json({ code, detail: 'PRIVATE_SENTINEL' }, 409) });
    await assert.rejects(connection.confirmMcpConnection('link_1', { expected_account_label: 'a' }, 'key'),
      error => error.message.startsWith(`Refused (${code})`) && !error.message.includes('PRIVATE_SENTINEL'));
    assert.notEqual(connection.status(), null);
  }
});

test('grant, approval and snapshot refusals are named in words that fit each of them', async () => {
  const requests = [
    ...['connection_not_active', 'delegator_mismatch', 'grant_invalid', 'tool_not_allowed', 'owner_only'].map(code => [code, 'createProjectMcpGrant', ['p1', mcpGrant, 'key']]),
    ['grant_revoked', 'revokeProjectMcpGrant', ['p1', 'grant_1', { reason: 'r' }, 'key']],
    ['mcp_state_conflict', 'decideProjectAgentToolApproval', ['p1', 'appr_1', mcpDecision, 'key']],
    ['mcp_state_conflict', 'reviewMcpConnectorSnapshot', ['conn_1', 'snap_1', mcpReview, 'key']],
  ];
  for (const [code, method, args] of requests) {
    const { connection } = await operatorConnection({ kind: 'local_owner', reply: () => json({ code, detail: 'PRIVATE_SENTINEL' }, 409) });
    await assert.rejects(connection[method](...args), error => error.message.startsWith(`Refused (${code})`) && !error.message.includes('PRIVATE_SENTINEL')
      && (code !== 'mcp_state_conflict' || /this record.*decided, reviewed or changed already/.test(error.message)));
  }
});

test('a lost reply to a grant says to refresh and stay connected; other commands keep their advice', async () => {
  const { connection } = await operatorConnection({ kind: 'local_owner', reply: () => { throw new Error('network lost'); } });
  await assert.rejects(connection.createProjectMcpGrant('p1', mcpGrant, 'key'), error => /^Command outcome is unknown\. .*Stay connected, choose Refresh.*Show grants/.test(error.message) && !/reconnect/i.test(error.message));
  await assert.rejects(connection.revokeProjectMcpGrant('p1', 'grant_1', { reason: 'r' }, 'key'), /outcome is unknown\. Reconnect/);
});

test('MCP commands carry the owner automation label and need a connection', async () => {
  const seen = [];
  const connection = new ControlConnection(async (url, options) => {
    seen.push(options); return json(url.endsWith('/me') ? { principal_id: 'human', org_id: 'org', role: 'human', kind: 'local_owner' } : {});
  });
  assert.throws(() => connection.listMcpConnectors(), /Select an authenticated connection/);
  await connection.connect(config());
  await connection.updateMcpConnectorToolPolicy('conn_1', mcpPolicy, 'key');
  assert.equal(seen.at(-1).headers['X-Tessera-Automation'], OWNER_AUTOMATION_LABEL);
});

test('an MCP authorization URL must be on the pinned origin, over HTTPS or a pinned loopback', () => {
  const pin = 'https://login.example.com/authorize';
  assert.equal(validateMcpOAuthUrl(`${pin}?state=s`, pin), `${pin}?state=s`);
  assert.equal(validateMcpOAuthUrl('http://127.0.0.1:9000/a?state=s', 'http://127.0.0.1:9000/a'), 'http://127.0.0.1:9000/a?state=s');
  for (const url of ['https://evil.example/authorize', 'https://login.example.com.evil.example/', 'https://login.example.com@evil.example/', 'https://u:p@login.example.com/authorize',
    'http://login.example.com/authorize', 'https://login.example.com:444/authorize', 'http://127.0.0.1:9000/a', 'javascript:alert(1)']) assert.throws(() => validateMcpOAuthUrl(url, pin), /Refused/, url);
  for (const [url, pinned] of [[pin, ''], [pin, undefined], ['/authorize', pin], [null, pin], [`${pin}?${'x'.repeat(8192)}`, pin]]) assert.throws(() => validateMcpOAuthUrl(url, pinned), /Invalid MCP authorization URL/);
});

test('administration metadata accepts the mcp_connection purpose and still refuses values and unknown purposes', async () => {
  const { calls, connection } = await operatorConnection();
  const body = { expected_revision: 0, spec: { kind: 'secret', backend: 'fake', purpose: 'mcp_connection', provider: 'none', audience: 'server_proxy', expires_at: '2030-01-01T00:00:00Z' } };
  await connection.adminCreate('p1', body, 'key');
  assert.deepEqual(JSON.parse(calls[0].body), body);
  for (const change of [{ purpose: 'mcp_anything' }, { value: 'PRIVATE_SENTINEL' }]) {
    await assert.rejects(async () => connection.adminCreate('p1', { ...body, spec: { ...body.spec, ...change } }, 'key'), /Invalid administration metadata/);
  }
  assert.equal(calls.length, 1);
});

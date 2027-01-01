import assert from 'node:assert/strict';
import { test } from 'node:test';
import { attentionConnections, attentionLabel, attentionText, connectionNeed, connectionStateText, connectionStatus, countText, grantGaps, HUB_AGENTS, HUB_LISTED, mergeOverview, refusedStatus, summarizeAgents, summarizeAttention, summarizeCalls, summarizeConnections, summarizeConnectors, summarizeGrants, summarizeTools, toolGaps } from '../mcp-hub-health.mjs';

const NOW = Date.parse('2026-06-01T00:00:00Z');
const link = (changes = {}) => ({ connection_id: 'link_1', connector_id: 'conn_1', state: 'active', external_account_label: 'bot', pending_flow: null, ...changes });
const grant = (changes = {}) => ({ grant_id: 'g', connection_id: 'link_1', status: 'active', expired: false, expires_at: '2026-07-01T00:00:00Z', ...changes });
const JUNK = [null, undefined, 7, 'text', [], {}, { connection_id: 'x' }];

test('nothing registered gives zero counts, and missing lists do not crash', () => {
  assert.deepEqual(summarizeConnections([]), { total: 0, active: 0, pending: 0, reauth: 0, revoked: 0, malformed: 0, toConfirm: 0, stopped: 0, partial: false });
  for (const summarize of [summarizeConnections, summarizeConnectors, summarizeTools, summarizeGrants, summarizeAgents, summarizeCalls]) for (const value of [undefined, null, {}, 'x', []]) assert.doesNotThrow(() => summarize(value));
  const empty = mergeOverview(null, { connectors: summarizeConnectors([]), connections: summarizeConnections([]) }, 'now');
  assert.deepEqual([empty.empty, empty.old, empty.missing], [true, false, false]);
});

test('every connection falls into the group of its state, finished sign-ins are noted apart, and a malformed record is counted', () => {
  const records = [link(), link({ state: 'pending' }), link({ pending_flow: { flow_id: 'f' } }), link({ state: 'reauth_required' }), link({ state: 'reauth_required', pending_flow: { flow_id: 'f' } }),
    link({ state: 'pending', pending_flow: { flow_id: 'f' } }), link({ state: 'revoked', pending_flow: { flow_id: 'f' } }), link({ state: 'new_state', pending_flow: { flow_id: 'f' } }),
    ...JUNK, link({ connector_id: null }), link({ connection_id: 4 }), link({ state: 'constructor' }), link({ state: ['active'] }), link({ state: 'new_state' })];
  const counts = summarizeConnections(records, true);
  assert.deepEqual(counts, { total: records.length, active: 2, pending: 2, reauth: 2, revoked: 1, malformed: JUNK.length + 6, toConfirm: 3, stopped: 1, partial: true });
  assert.equal(connectionStatus(link({ state: 'reauth_required', pending_flow: { flow_id: 'f' } })), 'reauth');
});

test('connectors are counted by state and by a failed last test, and only usable ones are read for tools', () => {
  const failed = { ok: false, at: 'then', error: 'timeout' };
  const records = [{ connector_id: 'a', state: 'active', last_handshake: failed }, { connector_id: 'b', state: 'revoked', last_handshake: failed }, { connector_id: 'c', state: 'draft', last_handshake: null },
    { connector_id: 'd', state: 'pending_admission' }, { connector_id: 'e', state: 'degraded', last_handshake: { ok: true } }, { connector_id: 'f', state: 'quarantined', last_handshake: failed }, { connector_id: 'g', state: 'constructor' }, null, { state: 'active' }];
  assert.deepEqual(summarizeConnectors(records),
    { total: 9, active: 1, draft: 2, degraded: 1, quarantined: 1, revoked: 1, other: 1, malformed: 2, failedTest: 2, readable: ['a', 'c', 'd', 'e', 'f', 'g'] });
});

test('a tool is reviewed only with a saved policy, and unread connectors make the counts partial', () => {
  const tools = [{ upstream_name: 'a', policy_set: true }, { upstream_name: 'b', policy_set: true, quarantined: true }, { upstream_name: 'c', policy_set: false }, { upstream_name: 'd', policy_set: 'true' }, null, {}];
  const whole = summarizeTools([{ tools }]);
  assert.deepEqual([whole.reviewed, whole.unreviewed, whole.quarantined, whole.malformed, whole.partial], [2, 2, 1, 2, false]);
  const some = summarizeTools([{ tools }, null, { tools: 'no' }], 3);
  assert.deepEqual([some.connectors, some.failed, some.notRead, some.partial], [1, 2, 3, true]);
  assert.match(toolGaps(some).join(' '), /2 connector\(s\) could not be read.*3 more connector\(s\) were not read.*2 tool record/);
});

test('grants are counted by connection; expired, unknown and malformed ones are kept apart', () => {
  const columns = [{ grants: [grant(), grant({ expired: true }), grant({ expires_at: '2026-05-01T00:00:00Z' }), grant({ connection_id: 'other' }), null, grant({ connection_id: null }), grant({ status: 'revoked' })], more: false }, { grants: [grant()], more: true }, null];
  const found = summarizeGrants(columns, [link(), link({ connection_id: 'link_2', state: 'pending' }), link({ connection_id: 'link_3', state: 'revoked' }), null], { moreProjects: true, now: NOW });
  assert.deepEqual([found.active, found.expired, found.unlisted, found.malformed, found.projects, found.failed, found.partial], [3, 2, 1, 3, 2, 1, true]);
  assert.deepEqual(found.connections.map(row => [row.connectionId, row.active, row.expired]), [['link_1', 2, 2], ['link_2', 0, 0]]);
  assert.equal(grantGaps(found).length, 5); assert.equal(countText(3, true), 'at least 3'); assert.equal(countText(3, false), '3');
  const states = summarizeGrants([], [link(), link({ connection_id: 'b', state: 'reauth_required' }), link({ connection_id: 'c', pending_flow: { flow_id: 'f' } }), link({ connection_id: 'd', state: 'pending' }),
    link({ connection_id: 'e', state: 'reauth_required', pending_flow: { flow_id: 'f' } })], { now: NOW });
  assert.deepEqual(states.connections.map(connectionStateText), ['active', 'needs sign-in again', 'active; a finished sign-in waits for your confirmation', 'not finished or not yet confirmed',
    'needs sign-in again; access has stopped until you confirm the account']);
  const whole = summarizeGrants([{ grants: [], more: false }], [], { now: NOW }); assert.equal(whole.partial, false); assert.deepEqual(grantGaps(whole), []);
});

test('agents waiting for an unknown outcome are named with their runs; an unexplained wait is not called one', () => {
  const at = new Date(NOW).toISOString();
  const found = summarizeAgents([
    { agent: 'one', reported_at: at, state: 'running', health: { state: 'ok' }, parked_runs: [{ run_id: 'r1', state: 'waiting_outcome', parked_since: 1 }, { run_id: 'r2', state: 'waiting_outcome' }, { run_id: 'r3', state: 'waiting_owner' }] },
    { agent: 'two', reported_at: at, state: 'idle', parked_runs: [{ run_id: null, state: null }, null] },
    { agent: 'three', reported_at: null, state: 'idle', parked_runs: [] }, { agent: 'four', reported_at: at, state: 'waiting_outcome' }, null, { state: 'idle' }], NOW);
  assert.deepEqual(found.waiting.map(item => [item.agent, item.count, item.runs]), [['one', 2, ['r1', 'r2']], ['four', 1, []]]);
  assert.deepEqual([found.agents, found.waitingRuns, found.unclear, found.stale, found.malformed], [4, 3, ['two'], 1, 2]);
});

test('a full page of agents makes the counts partial, because the server does not say that it left some out', () => {
  const agents = count => [...Array(count)].map((_, index) => ({ agent: `a${index}`, state: 'idle' }));
  assert.equal(summarizeAgents(agents(HUB_AGENTS), NOW).partial, true); assert.equal(summarizeAgents(agents(HUB_AGENTS - 1), NOW).partial, false);
});

test('only unknown outcomes are counted; a repeated row counts once and the list is short', () => {
  const calls = [...Array(8)].map((_, index) => ({ call_id: `c${index}`, outcome: 'outcome_unknown', tool_name: 't' }));
  const unknown = summarizeCalls([...calls, calls[7], { call_id: 'x', outcome: 'succeeded' }, { call_id: 'y', outcome: 'refused', refusal_code: 'no_grant' }, null, {}], true);
  assert.deepEqual([unknown.count, unknown.items.length, unknown.malformed, unknown.partial], [8, HUB_LISTED, 2, true]);
});

test('no secret, argument, result or free text of a record appears in a summary', () => {
  const secret = 'SECRET-VALUE'; const extra = { token: secret, secret_blob_sha256: secret, kek_id: secret, secret_version: secret, args_preview: { a: secret }, args_sha256: secret, result: secret, result_sha256: secret, egress_host: secret, description: secret, last_reply: secret, revoke_reason: secret, granted_scopes: [secret] };
  const output = JSON.stringify([
    attentionConnections([link({ ...extra, state: 'pending' })]), summarizeConnections([link({ ...extra, pending_flow: { flow_id: 'f', ...extra } })]), summarizeConnectors([{ connector_id: 'a', state: 'active', ...extra }]),
    summarizeTools([{ ...extra, tools: [{ upstream_name: 'a', ...extra }] }]), summarizeGrants([{ grants: [grant(extra)] }], [link(extra)], { now: NOW }),
    summarizeAgents([{ agent: 'one', state: 'waiting_outcome', ...extra, parked_runs: [{ run_id: 'r', state: 'waiting_outcome', ...extra }] }], NOW),
    summarizeCalls([{ call_id: 'c', outcome: 'outcome_unknown', ...extra }, { call_id: { token: secret }, tool_name: [secret], outcome: 'outcome_unknown' }])]);
  assert.ok(!output.includes(secret), output);
});

test('a failed part keeps its earlier value, marked old, and has no value when there was none', () => {
  const first = mergeOverview(null, { connectors: { total: 1 }, connections: { total: 1 }, tools: { reviewed: 1 }, grants: {}, agents: null, unknownCalls: {} }, 'first');
  assert.deepEqual([first.old, first.missing, first.agents], [false, true, null]);
  const second = mergeOverview(first, { connectors: { total: 2 }, connections: { total: 1 }, grants: {}, agents: {}, unknownCalls: {} }, 'second');
  assert.deepEqual([second.old, second.missing], [true, false]); assert.deepEqual(second.tools, { value: { reviewed: 1 }, readAt: 'first', old: true });
  const cached = mergeOverview(first, { connections: { total: 3 } }, 'third', { connections: { readAt: 'before', old: true } });
  assert.deepEqual(cached.connections, { value: { total: 3 }, readAt: 'before', old: true });
  const person = mergeOverview(second, { connectors: {}, connections: {}, tools: {}, grants: {}, agents: {} }, 'third', {}, true); assert.deepEqual([person.old, person.missing, person.unknownCalls], [false, false, null]);
  const emptied = mergeOverview(second, { connectors: { total: 0 }, connections: { total: 0 } }, 'third'); assert.deepEqual([emptied.empty, emptied.old, emptied.missing, emptied.tools], [true, false, false, null]);
});

test('a refusal is told from its status, or from the fixed words where the status is lost', () => {
  for (const status of [401, 403, 404]) { assert.equal(refusedStatus({ httpStatus: status }), status); assert.equal(refusedStatus(new Error(`Error invoking remote method: Control request failed (${status}). Reconnect.`)), status); }
  for (const error of [null, new Error('Control plane unavailable.'), new Error('Control request failed (500).'), { httpStatus: 503 }]) assert.equal(refusedStatus(error), null);
});

test('a pending connection, one that needs sign-in and a finished sign-in need a person; a revoked or malformed one is not flagged', () => {
  const flow = { flow_id: 'f' };
  for (const record of [link(), link({ state: 'revoked' }), link({ state: 'revoked', pending_flow: flow }), link({ state: 'new_state', pending_flow: flow }), ...JUNK]) assert.equal(connectionNeed(record), null);
  assert.deepEqual([link({ state: 'pending' }), link({ state: 'reauth_required' }), link({ pending_flow: flow }), link({ state: 'reauth_required', pending_flow: flow })].map(connectionNeed),
    ['not finished or not yet confirmed', 'needs sign-in again', 'active; a finished sign-in waits for your confirmation', 'needs sign-in again; access has stopped until you confirm the account']);
  const found = attentionConnections([link(), link({ state: 'pending' }), link({ state: 'revoked' }), null], true);
  assert.deepEqual([found.total, found.items.map(item => item.connectionId), found.malformed, found.partial], [4, ['link_1'], 1, true]);
  for (const value of [undefined, null, {}, 'x']) assert.deepEqual(attentionConnections(value).items, []);
});

test('nothing needs attention only when every part was read in full and is current', () => {
  const part = (value, old = false) => ({ value, old }); const links = (...args) => part(attentionConnections(...args));
  const whole = { connectors: part(summarizeConnectors([])), connections: links([link()]), agents: part(summarizeAgents([], NOW)), unknownCalls: part(summarizeCalls([])) };
  const say = changes => { const found = summarizeAttention({ ...whole, ...changes }); return [attentionLabel(found), attentionText(found)]; };
  assert.deepEqual(say({}), ['Needs attention (0)', 'Nothing needs attention.']);
  const at = new Date(NOW).toISOString(); const agents = (...list) => part(summarizeAgents(list, NOW));
  for (const [changes, gap] of [[{ connectors: null }, /connectors could not be read/], [{ connectors: { ...whole.connectors, old: true } }, /connectors could not be refreshed/], [{ connections: null }, /connections could not be read/], [{ agents: null }, /hosted agents could not be read/], [{ unknownCalls: null }, /call audit could not be read/],
    [{ connections: { ...whole.connections, old: true } }, /out of date/], [{ agents: part(whole.agents.value, true) }, /out of date/], [{ unknownCalls: part(whole.unknownCalls.value, true) }, /out of date/],
    [{ connections: links([link()], true) }, /more connections/], [{ connections: links([link(), null]) }, /not checked/], [{ unknownCalls: part(summarizeCalls([], true)) }, /newest records/], [{ unknownCalls: part(summarizeCalls([null])) }, /audit record/],
    [{ agents: agents({ agent: 'a', reported_at: at, state: 'idle', parked_runs: [{}] }) }, /not explained/], [{ agents: agents({ agent: 'a', reported_at: null, state: 'idle' }) }, /not reported lately/], [{ agents: agents(null) }, /agent record/],
    [{ changed: true }, /Something was changed/]]) {
    const [label, text] = say(changes); assert.equal(label, 'Needs attention (0 found, incomplete)', String(gap)); assert.match(text, gap); assert.doesNotMatch(text, /Nothing needs attention/);
  }
  assert.equal(say({ connectors: null, connections: null, agents: null, unknownCalls: null })[0], 'Needs attention (not known)');
  const some = { connections: links([link({ state: 'pending' })]), agents: agents({ agent: 'a', reported_at: at, state: 'waiting_outcome' }), unknownCalls: part(summarizeCalls([{ call_id: 'c', outcome: 'outcome_unknown' }])) };
  assert.deepEqual(say(some), ['Needs attention (3)', 'Needs attention: 1 connection(s), 1 waiting run(s) and 1 call(s) with an unknown outcome.']);
  const person = say({ ...some, ownerOnly: true }); assert.equal(person[0], 'Needs attention (2 found, incomplete)'); assert.match(person[1], /^Needs attention: 1 connection\(s\) and 1 waiting run\(s\)\. .*only the root owner sees it here/);
  assert.doesNotMatch(say({ ownerOnly: true })[1], /Nothing needs attention/);
  const none = say({ connections: links([]), agents: null, unknownCalls: null, empty: true }); assert.equal(none[0], 'Needs attention (0)'); assert.match(none[1], /runs and calls were not read/);
  const oldDirectory = say({ connectors: { ...whole.connectors, old: true }, connections: links([]), agents: null, unknownCalls: null, empty: true });
  assert.equal(oldDirectory[0], 'Needs attention (0 found, incomplete)'); assert.match(oldDirectory[1], /connectors could not be refreshed/); assert.doesNotMatch(oldDirectory[1], /No connectors or connections yet/);
  // Something was connected after the hub was read as empty.
  assert.match(say({ agents: null, unknownCalls: null, empty: true })[1], /hosted agents could not be read/);
});

import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { test } from 'node:test';
import { AUTONOMY_GRANTS, AUTONOMY_INBOX_PAGES, AUTONOMY_PARTS, AUTONOMY_TEXT as TEXT, autonomyRefusal, autonomyRows, autonomyState, autonomyStatus, mergeAutonomy, readInboxPages,
  summarizeEscalations, summarizeLevel, summarizePostures, summarizeProjectGrants } from '../agent-autonomy-overview.mjs';
import { createAgentsView } from '../agents.mjs';
import { inboxError } from '../inbox.mjs';
import { HUB_AGENTS } from '../mcp-hub-health.mjs';
import { allText, buttonIn, settle, viewFixture } from './view-fixture.mjs';

const NOW = Date.parse('2030-01-01T00:00:00Z');
const level = (changes = {}) => ({ project_id: 'p1', configured_level: 'escalation', effective_level: 'escalation', downgrades: [], scopes: [], ...changes });
const agent = (changes = {}) => ({ agent: 'chem', paused: false, killed: false, reported_at: '2030-01-01T00:00:00Z', state: 'idle', ...changes });
const item = (id, changes = {}) => ({ item_id: id, project_id: 'p1', state: 'open', overdue: false, ...changes });
const page = (items, changes = {}) => ({ items, next_cursor: null, sources_unavailable: [], ...changes });
const grant = (changes = {}) => ({ grant_id: 'g', connection_id: 'link_1', status: 'active', expired: false, expires_at: '2030-07-01T00:00:00Z', ...changes });
const inbox = (items, more = false) => summarizeEscalations({ pages: [page(items)], more }, 'p1');
const postures = agents => summarizePostures({ agents }, NOW);
const grants = (list, changes) => summarizeProjectGrants({ grants: list, next_offset: null, ...changes }, NOW);
const none = () => ({ level: summarizeLevel(level(), 'p1'), agents: postures([]), escalations: inbox([]), grants: grants([]) });
const some = () => ({ ...none(), agents: postures([agent()]) });
const rowOf = (fresh, name) => { const row = autonomyRows(mergeAutonomy(null, { ...some(), ...fresh })).find(entry => entry.name === name); return [row.value, ...row.details].join(' '); };
const levelText = changes => rowOf({ level: summarizeLevel(level(changes), 'p1') }, 'level');

test('the level is shown in the words of the inbox, with the level that is set and why it was lowered', () => {
  assert.match(levelText({ configured_level: 'autonomous', effective_level: 'autonomous' }), /^Autonomous Autonomous: like escalation/);
  assert.match(levelText(), /^Escalation Escalation: a signed delegation/); assert.doesNotMatch(levelText(), /lowered/);
  assert.match(levelText({ configured_level: 'autonomous', effective_level: 'hands_on', downgrades: ['no_valid_delegation'] }), /^Hands-on \(set to Autonomous, lowered because no delegation is usable/);
  assert.match(levelText({ configured_level: 'autonomous', effective_level: 'hands_on', downgrades: [] }), /higher level\. Autonomous.*not reported/);
  assert.match(levelText({ configured_level: null, effective_level: 'hands_on' }), /^Hands-on .*No level is set for this project/);
  assert.match(levelText({ configured_level: null, effective_level: 'hands_on', downgrades: ['involvement_unknown'] }), /lowered because the level or the delegation could not be read/);
  assert.doesNotMatch(levelText({ effective_level: 'x\u202ey\nz' }), /[\u202e\n]/);
});

test('a level of another project, or none, is a failed read', () => {
  for (const view of [null, [], {}, level({ project_id: 'p2' }), level({ project_id: undefined }), level({ effective_level: null })]) assert.throws(() => summarizeLevel(view, 'p1'), /involvement level/);
});

test('postures overlap, the kill takes precedence over the pause, and an unknown outcome is told from a possible one', () => {
  const found = postures([agent({ state: 'running' }), agent({ state: 'running', paused: true }), agent({ state: 'stopped' }), agent({ paused: true, killed: true, state: 'stopped' }), agent({ state: 'killed' }),
    agent({ paused: true, parked_runs: [{ run_id: 'r', state: 'waiting_outcome' }, { run_id: 's' }] }), agent({ status: { state: 'waiting_outcome' }, state: undefined }),
    agent({ parked_runs: [{ run_id: 'r', state: 'new_state' }] }), agent({ health: { code: 'tick_failed' } }), agent({ reported_at: null })]);
  assert.deepEqual(found, { total: 10, running: 2, paused: 2, stopped: 1, killed: 2, waiting: 2, mayWait: 2, stale: 1, malformed: 0, capped: false, partial: false });
  const text = rowOf({ agents: found }, 'agents');
  for (const part of [/^10 in this project/, /Running: 2\./, /Paused: 2\./, /Stopped: 1\./, /Killed: 2\./, /Waiting on an unknown outcome: 2\./, /May be waiting on an unknown outcome: 2 more/, /do not add up/, /1 agent\(s\) have not reported/]) assert.match(text, part);
});

test('malformed agents are counted apart and make the counts partial, and a reply without a list is a failed read', () => {
  const found = postures([agent({ state: 'running' }), null, 7, [], {}, agent({ agent: '' }), agent({ killed: 'no' }), agent({ paused: 1 }), agent({ state: {} })]);
  assert.deepEqual([found.total, found.running, found.killed, found.malformed, found.partial], [1, 1, 0, 8, true]);
  assert.match(rowOf({ agents: found }, 'agents'), /at least 1 in this project.*Running: at least 1.*8 agent record\(s\) could not be recognized/);
  for (const reply of [null, undefined, {}, { agents: null }, { agents: {} }]) assert.throws(() => summarizePostures(reply), /hosted agents/);
  assert.equal(postures(Array.from({ length: HUB_AGENTS }, () => agent())).partial, true, 'a full list may leave some out');
});

test('new and seen items of this project count once, and everything else is left out', () => {
  const found = inbox([item('a'), item('a'), item('b', { state: 'acknowledged', overdue: true }), item('c', { state: 'snoozed' }), item('d', { state: 'closed' }), item('e', { project_id: 'p2' }), item('f', { project_id: undefined })]);
  assert.deepEqual([found.open, found.overdue, found.foreign, found.malformed, found.partial], [3, 1, 1, 0, false]);
  assert.match(rowOf({ escalations: found }, 'escalations'), /^3 waiting for you Overdue: 1\..*Snoozed items are left out/);
  const broken = inbox([item('a'), null, 'x', item(''), item('b', { state: 'constructor' })]); assert.deepEqual([broken.open, broken.malformed, broken.partial], [1, 4, true]);
  const missing = summarizeEscalations({ pages: [page([], { sources_unavailable: [{ source: 'gates' }] })], more: false }, 'p1');
  assert.match(rowOf({ escalations: missing }, 'escalations'), /^at least 0 .*sources of the inbox could not be read/);
});

test('the inbox is read page by page up to a bound, and a longer one says "at least"', async () => {
  const asked = []; const next = { start: 'one', one: null };
  const all = await readInboxPages(async cursor => { asked.push(cursor); return page([item(cursor ?? 'start')], { next_cursor: next[cursor ?? 'start'] }); });
  assert.deepEqual(asked, [null, 'one']); assert.equal(all.more, false); assert.equal(summarizeEscalations(all, 'p1').open, 2);
  let reads = 0; const long = await readInboxPages(async () => { reads += 1; return page([item(`i${reads}`)], { next_cursor: `c${reads}` }); });
  assert.equal(reads, AUTONOMY_INBOX_PAGES); assert.equal(long.more, true);
  assert.match(rowOf({ escalations: summarizeEscalations(long, 'p1') }, 'escalations'), /^at least 5 waiting for you/);
  for (const reply of [null, {}, { items: [] }, { items: [], next_cursor: null }]) await assert.rejects(readInboxPages(async () => reply), /usable inbox/);
});

test('active grants are told from lapsed ones, and only counts are shown', () => {
  const secret = { agent_principal_id: 'agent-secret', external_account_label: 'account-secret', token: 'token-secret' };
  const found = grants([grant(secret), grant({ expired: true, ...secret }), grant({ expires_at: '2029-12-31T00:00:00Z' }), null, {}, grant({ status: 'revoked' })]);
  assert.deepEqual(found, { active: 1, expired: 2, malformed: 3, more: false, partial: true });
  const text = rowOf({ grants: found }, 'grants'); assert.match(text, /^at least 1 Expired but still listed: at least 2\./); assert.doesNotMatch(text, /secret/);
  assert.match(rowOf({ grants: grants([grant()], { next_offset: 200 }) }, 'grants'), /^at least 1 .*more grants than were read/);
  const full = Array.from({ length: AUTONOMY_GRANTS }, () => grant()); assert.equal(grants([grant()]).partial, false);
  assert.deepEqual([grants(full).more, grants(full).partial], [false, false], 'a full last page is complete');
  assert.equal(grants(full, { next_offset: AUTONOMY_GRANTS }).more, true);
  assert.equal(summarizeProjectGrants({ grants: full }, NOW).more, true, 'a full page that does not say whether more follow');
  assert.equal(summarizeProjectGrants({ grants: [grant()] }, NOW).more, false);
  for (const reply of [null, {}, { grants: {} }]) assert.throws(() => summarizeProjectGrants(reply), /MCP grants/);
});

test('a refusal is found in every shape of error, and other failures are not refusals', () => {
  for (const status of [401, 403, 404]) {
    for (const error of [Object.assign(new Error('x'), { httpStatus: status }), Object.assign(new Error('x'), { status }), inboxError({ ok: false, status }), new Error(`Error invoking remote method: Control request failed (${status}).`)]) assert.equal(autonomyRefusal(error), status);
  }
  for (const error of [null, undefined, new Error('down'), inboxError({ ok: false, status: 503 }), inboxError(null), Object.assign(new Error('x'), { httpStatus: 500 }), new Error('Control request failed (502).'), new Error('MCP connectors need the owner credential or an enrolled person. Nothing was sent.')]) assert.equal(autonomyRefusal(error), null);
});

test('a failed part keeps its earlier value marked old, and the status names what could not be read', () => {
  const first = mergeAutonomy(null, { ...some(), grants: null });
  assert.equal(autonomyState(first), 'partial'); assert.equal(autonomyStatus(first), 'Could not be read: Active external MCP grants. Refresh to retry.');
  assert.deepEqual(autonomyRows(first).map(row => row.name), AUTONOMY_PARTS); assert.deepEqual(autonomyRows(first).map(row => row.warning), [null, null, null, TEXT.missing]);
  const next = mergeAutonomy(first, { ...none(), agents: null, grants: null });
  assert.deepEqual([next.agents.old, next.agents.value.total, next.level.old, next.grants], [true, 1, false, null]);
  assert.match(autonomyStatus(next), /Could not be read again: Hosted agents\..*Could not be read: Active external MCP grants/); assert.equal(autonomyRows(next)[1].warning, TEXT.old);
  const old = mergeAutonomy(next, {}); assert.equal(autonomyState(old), 'partial'); assert.equal(autonomyRows(old)[0].warning, TEXT.old);
  const again = mergeAutonomy(old, some()); assert.equal(autonomyState(again), 'ready'); assert.ok(autonomyRows(again).every(row => row.warning === null));
  const failed = mergeAutonomy(null, {}); assert.equal(autonomyStatus(failed), TEXT.failed); assert.deepEqual(autonomyRows(failed), []);
});

test('an empty project says so, but only when everything was read in full', () => {
  const empty = mergeAutonomy(null, none()); assert.equal(autonomyStatus(empty), TEXT.empty); assert.deepEqual(autonomyRows(empty).map(row => row.name), ['level', 'grants']);
  assert.match(TEXT.empty, /no active external MCP grants that you can see\.$/);
  const shown = autonomyRows(empty)[1]; assert.equal(shown.value, '0'); assert.match(shown.details.join(' '), /An enrolled person sees only the grants they gave\./);
  assert.equal(autonomyState(mergeAutonomy(null, { ...none(), grants: grants([grant({ expired: true })]) })), 'ready');
  assert.equal(autonomyState(mergeAutonomy(empty, { ...none(), escalations: null })), 'partial');
});

test('the status does not say that everything was read when a count may be too low', () => {
  const unavailable = summarizeEscalations({ pages: [page([], { sources_unavailable: [{ source: 'gates' }] })], more: false }, 'p1');
  const cases = { 'malformed agent': { agents: postures([null]) }, 'capped agents': { agents: postures(Array.from({ length: HUB_AGENTS }, () => agent())) },
    'more inbox pages': { escalations: inbox([], true) }, 'inbox source unavailable': { escalations: unavailable }, 'malformed item': { escalations: inbox([null]) },
    'more grants': { grants: grants([grant()], { next_offset: 200 }) }, 'malformed grant': { grants: grants([null]) } };
  for (const [name, fresh] of Object.entries(cases)) for (const base of [none(), some()]) {
    const card = mergeAutonomy(null, { ...base, ...fresh });
    assert.equal(autonomyStatus(card), 'Every part answered, but some counts may be too low.', name); assert.equal(autonomyRows(card).length, AUTONOMY_PARTS.length, name);
  }
  assert.equal(autonomyStatus(mergeAutonomy(null, some())), TEXT.ready);
  assert.equal(autonomyState(mergeAutonomy(null, { ...some(), level: null, agents: postures([null]) })), 'partial', 'a missing part is named first');
});

const replies = (changes = {}) => ({ hostedAgents: async () => ({ agents: [agent({ state: 'running' })] }), agentQuestions: async () => ({ questions: [] }),
  involvement: async () => ({ ok: true, value: level() }), ownerInbox: async () => ({ ok: true, value: page([item('a')]) }), listProjectMcpGrants: async () => ({ grants: [grant({ expires_at: '2999-01-01T00:00:00Z' })], next_offset: null }), status: async () => ({ id: 'one' }), ...changes });
const shownIn = ui => [ui.$('autonomy-status').textContent, allText(ui.$('autonomy-rows'))].join(' ');

test('the card loads with the agents view from existing reads, and the agents are read once', async () => {
  const ui = viewFixture(createAgentsView, replies()); const loading = ui.view.load();
  assert.equal(ui.$('autonomy-status').textContent, TEXT.reading); await loading;
  assert.equal(ui.$('autonomy-status').textContent, TEXT.ready); assert.match(shownIn(ui), /Escalation .*Running: 1\..*1 waiting for you/);
  assert.equal(ui.named('hostedAgents').length, 1);
  assert.deepEqual(ui.named('involvement')[0], ['involvement', 'one', 'p1', { campaignId: null, agent: null }]);
  assert.deepEqual(ui.named('ownerInbox'), [['ownerInbox', 'one', 'p1', { kind: null, includeSnoozed: false, cursor: null, limit: 200 }]]);
  assert.deepEqual(ui.named('listProjectMcpGrants'), [['listProjectMcpGrants', 'one', 'p1', { status: 'active', offset: 0, limit: 200 }]]);
  ui.view.clear(); assert.equal(shownIn(ui).trim(), '');
});

test('nothing is read for an agent credential', async () => {
  const ui = viewFixture(createAgentsView, replies(), { role: 'agent' }); await ui.view.load();
  assert.equal(ui.calls.length, 0); assert.equal(shownIn(ui).trim(), '');
});

test('an enrolled person sees the card, and an empty one says whose grants it counts', async () => {
  const person = { role: 'human', kind: 'human_session', principalId: 'person' };
  const ui = viewFixture(createAgentsView, replies(), person); await ui.view.load();
  assert.equal(ui.$('agents-content').hidden, false); assert.equal(ui.$('autonomy-status').textContent, TEXT.ready); assert.match(shownIn(ui), /Running: 1\..*1 waiting for you/);
  const bare = viewFixture(createAgentsView, replies({ hostedAgents: async () => ({ agents: [] }), ownerInbox: async () => ({ ok: true, value: page([]) }), listProjectMcpGrants: async () => ({ grants: [], next_offset: null }) }), person);
  await bare.view.load(); assert.equal(bare.$('autonomy-status').textContent, TEXT.empty); assert.match(shownIn(bare), /Active external MCP grants.*An enrolled person sees only the grants they gave\./);
});

test('a recorded pause, resume or stop reads the card again, with one read of the agents for card and list', async () => {
  const cases = [['Pause agent', 'pauseAgent', { paused: false }, { paused: true }, /Paused: 0\./, /Paused: 1\./],
    ['Resume agent', 'resumeAgent', { paused: true }, { paused: false }, /Paused: 1\./, /Paused: 0\./],
    ['Stop open runs', 'stopAgent', { state: 'running' }, { state: 'stopped' }, /Stopped: 0\./, /Stopped: 1\./]];
  for (const [label, method, before, after, first, second] of cases) {
    let now = agent({ waiting_questions: [], actions: [], messages_not_yet_read: 0, ...before });
    const ui = viewFixture(createAgentsView, replies({ hostedAgents: async () => ({ agents: [now] }), hostedAgent: async () => ({ ...now, status: null, boundary: 'Reported.' }),
      [method]: async () => { now = { ...now, ...after }; return method === 'stopAgent' ? { runs_stop_requested: ['run-1'] } : {}; } }));
    await ui.view.load(); await ui.click(buttonIn(ui.$('agent-list'), 'Open agent')); assert.match(shownIn(ui), first, label);
    await ui.click(buttonIn(ui.$('agent-detail'), label)); assert.equal(ui.named('hostedAgents').length, 1, 'nothing is recorded yet');
    ui.$('agent-control-reason').value = 'rest'; await ui.submit('agent-control-form');
    assert.equal(ui.named(method).length, 1, label); assert.match(shownIn(ui), second, label); assert.equal(ui.$('autonomy-status').textContent, TEXT.ready, label);
    for (const name of ['hostedAgents', 'ownerInbox', 'listProjectMcpGrants']) assert.equal(ui.named(name).length, 2, `${label}: ${name}`);
  }
});

test('the marker of a failed Refresh marks every shown part as old and reads nothing', async () => {
  const ui = viewFixture(createAgentsView, replies()); await ui.view.load(); const calls = ui.calls.length;
  ui.view.overviewMarker()(); assert.equal(ui.calls.length, calls);
  assert.match(ui.$('autonomy-status').textContent, /^Could not be read again: Involvement level, Hosted agents, Open escalations, Active external MCP grants\./);
  assert.equal(shownIn(ui).split(TEXT.old).length - 1, AUTONOMY_PARTS.length); assert.match(shownIn(ui), /Running: 1\./);
  await ui.view.load(); assert.equal(ui.$('autonomy-status').textContent, TEXT.ready); assert.doesNotMatch(shownIn(ui), /out of date/);
});

test('the marker leaves a card alone that is empty, was refused, or changed meanwhile', async () => {
  let refuse = false; const ui = viewFixture(createAgentsView, replies({ listProjectMcpGrants: async () => { if (refuse) throw new Error('Control request failed (403).'); return { grants: [], next_offset: null }; } }));
  ui.view.overviewMarker()(); assert.equal(shownIn(ui).trim(), '', 'never read');
  await ui.view.load(); let mark = ui.view.overviewMarker(); await ui.view.load(); mark(); assert.equal(ui.$('autonomy-status').textContent, TEXT.ready, 'read again meanwhile');
  for (const change of [{ epoch: 2 }, { connectionId: 'two' }, { project: { id: 'p2' } }]) {
    const before = { ...ui.state }; mark = ui.view.overviewMarker(); Object.assign(ui.state, change); mark();
    assert.equal(ui.$('autonomy-status').textContent, TEXT.ready, Object.keys(change)[0]); Object.assign(ui.state, before);
  }
  mark = ui.view.overviewMarker(); ui.view.clear(); mark(); assert.equal(shownIn(ui).trim(), '', 'cleared meanwhile');
  refuse = true; await ui.view.load(); ui.view.overviewMarker()(); assert.equal(shownIn(ui).trim(), TEXT.refused);
  const other = viewFixture(createAgentsView, replies(), { role: 'agent' }); await other.view.load(); other.view.overviewMarker()();
  assert.equal(other.calls.length, 0); assert.equal(shownIn(other).trim(), '');
});

test('a read that is still open when a Refresh fails ends with its own answer', async () => {
  let release = null; let slow = false; const ui = viewFixture(createAgentsView, replies({ ownerInbox: async () => { if (slow) await new Promise(resolve => { release = resolve; }); return { ok: true, value: page([item('a')]) }; } }));
  await ui.view.load(); slow = true; const loading = ui.view.load(); await settle(); ui.view.overviewMarker()();
  assert.equal(ui.$('autonomy-status').textContent, TEXT.refreshing); assert.match(shownIn(ui), /may be out of date/);
  release(); await loading; assert.equal(ui.$('autonomy-status').textContent, TEXT.ready); assert.doesNotMatch(shownIn(ui), /out of date/);
});

test('a part that fails alone keeps its earlier value, and any refusal clears the whole card', async () => {
  let fail = null; const ui = viewFixture(createAgentsView, replies({ ownerInbox: async () => (fail ? { ok: false, status: fail } : { ok: true, value: page([item('a')]) }) })); await ui.view.load();
  fail = 503; await ui.view.load(); assert.match(shownIn(ui), /Could not be read again: Open escalations\..*may be out of date.*1 waiting for you/);
  for (const status of [401, 403, 404]) {
    fail = null; await ui.view.load(); assert.match(shownIn(ui), /Running: 1/);
    fail = status; await ui.view.load(); assert.equal(shownIn(ui).trim(), TEXT.refused);
  }
  fail = 503; await ui.view.load(); assert.match(shownIn(ui), /Could not be read: Open escalations/); assert.doesNotMatch(shownIn(ui), /waiting for you/, 'a refusal leaves nothing to keep');
});

test('a refusal clears the card at once, although another part has not answered', async () => {
  let refuse = false; let release; const ui = viewFixture(createAgentsView, replies({
    listProjectMcpGrants: async () => { if (refuse) throw new Error('Control request failed (403).'); return { grants: [] }; },
    ownerInbox: async () => { if (refuse) await new Promise(resolve => { release = resolve; }); return { ok: true, value: page([item('a')]) }; } }));
  await ui.view.load(); refuse = true; const loading = ui.view.load(); await settle();
  assert.equal(shownIn(ui).trim(), TEXT.refused); release(); await loading; assert.equal(shownIn(ui).trim(), TEXT.refused);
});

test('a late answer of an earlier project or an earlier read is dropped', async () => {
  const waiting = []; const ui = viewFixture(createAgentsView, replies({ involvement: (_id, project, { agent: name }) => (name ? { ok: false, status: 503 } : new Promise(resolve => { waiting.push(value => resolve({ ok: true, value: level({ project_id: project, effective_level: value }) })); })) }));
  const first = ui.view.load(); await settle(); const second = ui.view.load(); await settle();
  waiting[1]('autonomous'); await second; waiting[0]('hands_on'); await first; assert.match(shownIn(ui), /Autonomous/); assert.doesNotMatch(shownIn(ui), /Hands-on/);
  const third = ui.view.load(); await settle(); ui.state.project = { id: 'p2' }; ui.view.clear(); waiting[2]('hands_on'); await third; assert.equal(shownIn(ui).trim(), '');
});

test('a lost connection still reaches the shell', async () => {
  const ui = viewFixture(createAgentsView, replies({ involvement: async () => ({ ok: false, status: 401 }), status: async () => null }));
  await assert.rejects(ui.view.load(), /session expired/); assert.equal(shownIn(ui).trim(), TEXT.refused);
});

test('the module and the card write text only', () => {
  for (const name of ['agent-autonomy-overview', 'agents']) assert.doesNotMatch(readFileSync(new URL(`../${name}.mjs`, import.meta.url), 'utf8'), /innerHTML|outerHTML|insertAdjacentHTML/);
  const html = readFileSync(new URL('../index.html', import.meta.url), 'utf8'); const content = html.slice(html.indexOf('id="agents-content"'));
  assert.ok(content.indexOf('id="autonomy-heading"') > 0 && content.indexOf('id="autonomy-heading"') < content.indexOf('id="mcp-approvals-heading"'));
  assert.match(content, /<p id="autonomy-status" role="status"><\/p><div id="autonomy-rows" class="cards"><\/div>/);
});

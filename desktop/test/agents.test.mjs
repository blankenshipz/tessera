import assert from 'node:assert/strict';
import { test } from 'node:test';
import { agentHarnessCode, agentRows, agentTag, agentWaits, createAgentsView, createControlKeys, harnessText, lastRunText, logLine, logNotes, readTail, reportWarning, runStateText, waitingCampaignRows, waitText } from '../agents.mjs';
import { allText, all, buttonIn, viewFixture } from './view-fixture.mjs';

const old = { agent: 'chem', paused: false, killed: false, reported_at: 'now', state: 'idle', waiting_questions: [], actions: [], messages_not_yet_read: 0 };
const outcome = { run_id: 'run-1', state: 'failed', code: 'stuck', harness_code: 'harness_stuck' };
const api = (changes = {}) => ({ hostedAgents: async () => ({ agents: [old] }), hostedAgent: async () => ({ ...old, status: null, boundary: 'Reported.' }),
  agentQuestions: async () => ({ questions: [{ run_id: 'run.1', question_id: 'q:1', question: '<b>Which?</b>', options: ['A'], recorded_at: 'now' }] }),
  answerAgentQuestion: async () => ({}), sayToAgent: async () => ({ message_id: 'msg-1' }), pauseAgent: async () => ({}), stopAgent: async () => ({ runs_stop_requested: ['run-1'] }), ...changes });
async function opened(changes, options) {
  const ui = viewFixture(createAgentsView, api(changes), undefined, options); await ui.view.load();
  await ui.click(buttonIn(ui.$('agent-list'), 'Open agent')); return ui;
}

test('newer owner-status fields are read from the summary, the raw report, or reported absent', () => {
  const fields = { last_run_outcome: outcome, waiting_campaigns: [{ campaign_id: 'camp_1', run_id: 'run-1', until: 'terminal', deadline_at: 0 }] };
  for (const agent of [{ ...old, ...fields }, { ...old, status: fields }]) {
    assert.equal(lastRunText(agent), 'Failed: several steps in a row brought nothing new (run run-1)'); assert.equal(agentHarnessCode(agent), 'harness_stuck');
    assert.deepEqual(waitingCampaignRows(agent), [['camp_1', 'run-1', 'terminal', '1970-01-01T00:00:00.000Z']]);
  }
  assert.equal(agentHarnessCode({ ...old, harness_code: 'harness_budget' }), 'harness_budget');
  for (const agent of [old, { ...old, status: null, last_run_outcome: null, harness_code: null, waiting_campaigns: null }]) {
    const rows = Object.fromEntries(agentRows(agent));
    assert.equal(rows['Last run outcome'], 'none reported'); assert.equal(rows['Last run cut short because'], 'none reported'); assert.equal(rows['Waiting campaigns'], 0);
    assert.equal(rows['Model spend today'], 'unknown', 'a missing spend is never shown as zero');
  }
  assert.match(harnessText('control_unreachable'), /control plane/); assert.equal(harnessText('new_code'), 'new code');
});

test('the log tail walks forward to the newest page, stays bounded and reports an unfinished walk', async () => {
  const pages = { 0: { entries: [{ line: 'a' }, { line: 'b' }], next_after: 5 }, 5: { entries: [{ line: 'c' }], next_after: 9 }, 9: { entries: [], next_after: 9 } };
  const fetchPage = async after => pages[after];
  assert.deepEqual(await readTail(fetchPage, 0, { keep: 2 }), { entries: [{ line: 'b' }, { line: 'c' }], cursor: 9, complete: true });
  assert.deepEqual(await readTail(fetchPage, 0, { pages: 1 }), { entries: pages[0].entries, cursor: 5, complete: false });
  assert.equal(await readTail(async () => null), null);
  await assert.rejects(readTail(async () => ({ entries: [], next_after: -1 })), /usable/);
  assert.equal(logLine({ at: 0, run_id: 'r', kind: 'state', harness_code: 'harness_stuck', line: 'ended' }), '1970-01-01T00:00:00.000Z r state [harness_stuck] ended');
});

test('non-owners never call an owner route, which would end their connection', async () => {
  const ui = viewFixture(createAgentsView, api(), { role: 'agent' }); await ui.view.load();
  assert.equal(ui.calls.length, 0); assert.equal(ui.$('agents-owner-only').hidden, false); assert.equal(ui.$('agents-content').hidden, true);
});

test('questions render as text and the answer addresses its exact run and question', async () => {
  const ui = viewFixture(createAgentsView, api()); await ui.view.load();
  const box = ui.$('agent-questions'); assert.match(allText(box), /<b>Which\?<\/b>/);
  await ui.click(buttonIn(box, 'Record answer')); assert.match(ui.state.errors[0], /Write an answer/);
  await ui.click(buttonIn(box, 'Use: A')); assert.equal(all(box, node => node.tagName === 'textarea')[0].value, 'A');
  await ui.click(buttonIn(box, 'Record answer'));
  assert.deepEqual(ui.named('answerAgentQuestion')[0], ['answerAgentQuestion', 'one', 'p1', 'run.1', 'q:1', { answer: 'A' }, 'key']);
});

test('say, pause and stop send bounded bodies to the opened agent', async () => {
  const ui = await opened();
  ui.$('agent-say-text').value = ' hello '; await ui.submit('agent-say-form');
  assert.deepEqual(ui.named('sayToAgent')[0].slice(2, 5), ['p1', 'chem', { text: 'hello' }]); assert.equal(ui.$('agent-say-text').value, '');
  await ui.click(buttonIn(ui.$('agent-detail'), 'Pause agent')); assert.equal(ui.$('agent-control-dialog').open, true);
  await ui.submit('agent-control-form'); assert.match(ui.state.errors.at(-1), /reason/);
  ui.$('agent-control-reason').value = 'rest'; await ui.submit('agent-control-form');
  assert.deepEqual(ui.named('pauseAgent')[0].slice(2, 5), ['p1', 'chem', { reason: 'rest' }]);
  await ui.click(buttonIn(ui.$('agent-detail'), 'Stop open runs')); ui.$('agent-control-reason').value = 'halt'; await ui.submit('agent-control-form');
  assert.match(ui.state.notices.at(-1), /Stop requested for 1 open run/);
  const paused = await opened({ hostedAgent: async () => ({ ...old, paused: true }) });
  assert.ok(buttonIn(paused.$('agent-detail'), 'Resume agent')); assert.equal(buttonIn(paused.$('agent-detail'), 'Pause agent'), undefined);
});

test('newer log entries continue from the cursor and the original run filter', async () => {
  let head = 4;
  const ui = await opened({ agentLog: async (_id, _project, _agent, { after }) => ({ entries: after < head ? [{ line: `entry-${head}` }] : [], next_after: head }) });
  ui.$('agent-log-run').value = 'run-1'; await ui.submit('agent-log-form');
  ui.$('agent-log-run').value = 'other'; head = 8; await ui.click(ui.$('agent-log-newer'));
  assert.deepEqual(ui.named('agentLog').map(call => [call[4].after, call[4].runId]), [[0, 'run-1'], [4, 'run-1'], [4, 'run-1'], [8, 'run-1']]);
  assert.match(allText(ui.$('agent-log')), /entry-4.*entry-8/s); assert.match(ui.$('agent-log-status').textContent, /end of the reported log/);
});

const RAW = /waiting_|tainted_run|submission_outcome_unknown|harness_|agent_unhealthy|tick_failed|_refused/;
test('every reported state and wait is put in words, with a next step', () => {
  for (const state of ['waiting_owner', 'waiting_campaign', 'waiting_outcome', 'waiting_signals', 'waiting_provider', 'waiting_ledger', 'tick_failed', 'profile_refused', 'toolset_refused']) {
    const [wait, ...more] = agentWaits({ ...old, state }); assert.equal(more.length, 0); assert.ok(wait.why && wait.next, state);
    assert.doesNotMatch([runStateText(state), wait.title, wait.why, wait.next].join(' '), RAW, state);
  }
  assert.deepEqual(agentWaits(old), []); assert.deepEqual(agentWaits({ ...old, state: 'toString', health: null }), []);
  assert.equal(runStateText('brand_new_state'), 'brand new state'); assert.equal(runStateText(null), 'Not reported');
  assert.equal(agentTag({ ...old, paused: true, killed: true }), 'Project kill active'); assert.deepEqual(agentWaits({ ...old, paused: true, killed: true }).map(wait => wait.key), ['killed', 'paused']);
  for (const [code, wanted] of [['step_limit', 'Reached its step limit'], [null, 'Reached its step limit'], ['odd_code', 'Reached its step limit: odd code']]) assert.equal(lastRunText({ last_run_outcome: { state: 'step_limit', code } }), wanted);
});

test('a run with an unknown outcome is shown although another run works, and nothing offers to repeat or approve it', async () => {
  const agent = { ...old, state: 'running', health: { state: 'running', code: 'waiting_outcome', run_id: 'run-1', parked_since: '2030-01-01T00:00:00Z' } };
  const ui = await opened({ hostedAgents: async () => ({ agents: [agent] }), hostedAgent: async () => ({ ...agent, status: null }) });
  for (const id of ['agent-list', 'agent-detail']) {
    const text = allText(ui.$(id)); assert.match(text, /outcome is unknown.*may or may not have taken effect.*Waiting since 2030.*nothing to approve or repeat/s); assert.match(text, /Working/);
    assert.deepEqual(all(ui.$(id), node => node.tagName === 'button' && /retry|again|approve|repeat/i.test(node.textContent)), []);
  }
  assert.doesNotMatch(allText(ui.$('agent-list')), RAW);
});

test('each agent shows its own effective level, and an unread level is never guessed', async () => {
  const views = { chem: { ok: true, value: { project_id: 'p1', configured_level: 'autonomous', effective_level: 'hands_on', downgrades: ['no_valid_delegation'], scopes: [] } }, bio: { ok: false, status: 503 }, geo: { ok: true, value: { project_id: 'other', effective_level: 'autonomous' } } };
  const names = ['chem', 'bio', 'geo', ...Array.from({ length: 11 }, (_, index) => `more${index}`)];
  const ui = await opened({ hostedAgents: async () => ({ agents: names.map(agent => ({ ...old, agent })) }), involvement: async (_id, _project, { agent }) => views[agent] ?? views.bio });
  const cards = ui.$('agent-list').children.map(allText);
  assert.match(cards[0], /Involvement: Hands-on \(set to Autonomous, lowered because no delegation is usable/);
  for (const card of [cards[1], cards[2]]) assert.match(card, /Involvement: could not be read/);
  assert.match(cards[13], /open the agent to read it/); assert.equal(ui.named('involvement').filter(call => call[3].agent?.startsWith('more')).length, 9);
  assert.match(allText(ui.$('agent-detail')), /Involvement: Hands-on/); assert.deepEqual(ui.state.errors, []);
});

test('a failed read is told apart from an empty list, and an older list is marked', async () => {
  let fail = true; const down = value => async () => { if (fail) throw new Error('down'); return value; };
  const ui = viewFixture(createAgentsView, api({ hostedAgents: down({ agents: [old] }), agentQuestions: down({ questions: [] }) }));
  await assert.rejects(ui.view.load()); assert.match(allText(ui.$('agent-list')), /Could not load the agents/); assert.doesNotMatch(allText(ui.$('agent-questions')), /No open questions/);
  fail = false; await ui.view.load(); assert.doesNotMatch(allText(ui.$('agent-list')), /Could not/); assert.match(allText(ui.$('agent-questions')), /No open questions/);
  fail = true; await assert.rejects(ui.view.load()); await assert.rejects(ui.view.load());
  assert.equal(all(ui.$('agent-list'), node => /may be out of date/.test(node.textContent)).length, 1); assert.ok(buttonIn(ui.$('agent-list'), 'Open agent'));
  const at = Date.parse('2030-01-01T00:00:00Z'); const report = { reported_at: '2030-01-01T00:00:00Z' };
  assert.equal(reportWarning(report, at + 60_000), null); assert.match(reportWarning(report, at + 181_000), /may be out of date/); assert.match(reportWarning({}), /not reported yet/);
});

test('a guardrail refusal in the log is explained once, without a way around it', async () => {
  const entries = [{ code: 'tainted_run', line: '<b>x</b>' }, { code: 'tainted_run' }, { code: 'submission_outcome_unknown' }, { code: 'toString' }, {}];
  assert.equal(logNotes(entries).length, 2);
  const ui = await opened({ agentLog: async (_id, _project, _agent, { after }) => ({ entries: after ? [] : entries, next_after: 5 }) }); await ui.submit('agent-log-form');
  const text = allText(ui.$('agent-log-notes')); assert.match(text, /guardrail refused a step/); assert.match(text, /already sent and may have created/); assert.doesNotMatch(text, RAW);
  assert.equal(all(ui.$('agent-log-notes'), node => node.tagName === 'button').length, 0);
});

test('a lost control request is repeated under its key, and a later one of the same words is new', async () => {
  let lost = true; let paused = false; const ui = await opened({ pauseAgent: async () => { if (lost) throw new Error('lost'); return {}; }, resumeAgent: async () => ({}), hostedAgent: async () => ({ ...old, paused }) });
  const ask = async label => { await ui.click(buttonIn(ui.$('agent-detail'), label)); ui.$('agent-control-reason').value = 'rest'; await ui.submit('agent-control-form'); };
  await ask('Pause agent'); lost = false; paused = true; await ui.submit('agent-control-form');
  paused = false; await ask('Resume agent'); await ask('Pause agent');
  const scopes = ui.state.commands.map(([name]) => name); assert.equal(scopes.length, 4); assert.equal(scopes[0], scopes[1]); assert.notEqual(scopes[3], scopes[0]);
});

const keysOf = agent => agentWaits({ ...old, ...agent }).map(wait => wait.key);
test('an unknown outcome is shown behind a failure, a host error and a second parked run, and nothing says to send work again', () => {
  const at = '2030-01-01T00:00:00Z'; const parked = { run_id: 'a', state: 'waiting_outcome', parked_since: at };
  for (const code of ['agent_unhealthy', 'tick_failed', 'waiting_signals']) {
    const health = { state: 'running', code, parked_since: null };
    const waits = agentWaits({ ...old, state: 'running', health, parked_runs: [{ run_id: 'b', state: 'waiting_signals', parked_since: '2031-01-01T00:00:00Z' }, parked, { ...parked, run_id: 'c', parked_since: '2029-01-01T00:00:00Z' }] });
    assert.equal(waits[0].key, 'waiting_outcome'); assert.deepEqual([waits[0].runs, waits[0].since], [2, '2029-01-01T00:00:00Z']); assert.ok(waits.some(wait => wait.key === code));
    assert.doesNotMatch(waits.map(wait => wait.next).join(' '), /send your message again/); assert.match(waitText(waits[0]), /2 runs wait like this, the first since 2029/);
  }
  // The same from the raw report, which an older control plane passes on unread.
  assert.deepEqual(keysOf({ state: 'running', status: { parked_runs: [{ state: 'waiting_outcome', parked_since: 0 }] } }), ['waiting_outcome']);
  assert.match(agentWaits({ ...old, health: { code: 'agent_unhealthy' }, parked_runs: [] })[0].next, /check the campaign list or the outside service before you ask/);
});

test('a parked run whose reason is not known is never passed over', () => {
  const at = '2030-01-01T00:00:00Z';
  for (const code of ['agent_unhealthy', 'tick_failed']) { // An older host: the time belongs to a run that `code` hides.
    const waits = agentWaits({ ...old, health: { code, parked_since: at } }); assert.deepEqual(waits.map(wait => [wait.key, wait.since]), [['parked_unknown', at], [code, null]]);
  }
  for (const code of ['tick_failed', 'waiting_signals', 'profile_refused']) assert.ok(keysOf({ health: { code }, parked_runs: null }).includes('parked_unreported'), code);
  for (const run of [{ run_id: null, state: null }, { state: 'brand_new_state' }, 7, null]) assert.deepEqual(keysOf({ parked_runs: [run] }), ['parked_unknown']);
  assert.deepEqual(keysOf({ health: { code: 'waiting_outcome', parked_since: at } }), ['waiting_outcome']); assert.deepEqual(keysOf({ health: { code: null }, parked_runs: [{ state: 'paused' }] }), []);
});

test('an uncertain call is explained in the log until a later entry settles it', () => {
  const notes = logNotes(['outcome_unknown', 'commit_outcome_unknown', 'subtask_outcome_unknown'].map(code => ({ code })));
  assert.equal(notes.length, 1); assert.match(notes[0], /At this point it was uncertain.*later entry may settle it.*do not repeat the work/);
});

/** A control plane that records and replays controls by key, as the real one does. */
function controlled({ legacy = false } = {}) {
  const server = { paused: false, last: null, cursor: 0, seen: new Map(), keys: [], lose: false };
  const ask = (kind, key) => {
    if (!server.seen.has(key)) { server.last = { cursor: ++server.cursor, kind }; if (kind !== 'stop_requested') server.paused = kind === 'paused'; server.seen.set(key, { cursor: server.cursor }); }
    return server.seen.get(key);
  };
  const agent = () => ({ ...old, paused: server.paused, ...(legacy ? {} : { last_control: server.last }) });
  const send = kind => async (_id, _project, _name, _body, key) => { server.keys.push(key); const reply = ask(kind, key); if (server.lose) throw new Error('lost'); return reply; };
  return { server, ask, api: { hostedAgents: async () => ({ agents: [agent()] }), hostedAgent: async () => agent(), pauseAgent: send('paused'), resumeAgent: send('resumed') } };
}
async function controlUi(made) {
  const ui = await opened(made.api, { realKeys: true }); const press = async label => { await ui.click(buttonIn(ui.$('agent-detail'), label)); ui.$('agent-control-reason').value = 'rest'; await ui.submit('agent-control-form'); };
  return { ui, press };
}
test('after a lost pause and a resume elsewhere, the next pause is a new request and takes effect', async () => {
  const made = controlled(); const { server } = made; const { ui, press } = await controlUi(made);
  server.lose = true; await press('Pause agent'); assert.equal(server.paused, true); server.lose = false;
  made.ask('resumed', 'mobile'); await press('Pause agent');
  assert.equal(server.paused, true); assert.notEqual(server.keys[1], server.keys[0]); assert.match(ui.state.notices.at(-1), /pause request for chem is recorded\. The host/);
});
test('an identical pause whose reply was lost keeps its key while no other control came after it', async () => {
  const made = controlled(); const { server } = made; const { ui, press } = await controlUi(made);
  server.lose = true; await press('Pause agent'); server.lose = false; await ui.submit('agent-control-form');
  assert.equal(server.keys[1], server.keys[0]); assert.equal(server.cursor, 1); assert.equal(server.paused, true);
});
test('a replayed pause without effect is never reported as a success, also by an older control plane', async () => {
  const made = controlled({ legacy: true }); const { server } = made; const { ui, press } = await controlUi(made);
  server.lose = true; await press('Pause agent'); server.lose = false; made.ask('resumed', 'mobile'); await press('Pause agent');
  assert.equal(server.keys[1], server.keys[0]); assert.equal(server.paused, false); assert.match(ui.state.notices.at(-1), /not paused: another request came after it/);
  await press('Pause agent'); assert.equal(server.paused, true); assert.match(ui.state.notices.at(-1), /is recorded\. The host/);
});
/** Like the real control plane: a stop covers the runs open when it is recorded, and a replay repeats its answer. */
function stoppable({ legacy = false } = {}) {
  const server = { open: ['r1'], stopped: [], keys: [], answers: new Map(), last: null, lose: false, unreadable: false, hold: null };
  const read = () => { if (server.unreadable) throw new Error('down'); return { ...old, ...(legacy ? {} : { last_control: server.last }) }; };
  const stopAgent = async (_id, _project, _name, _body, key) => {
    server.keys.push(key);
    if (!server.answers.has(key)) { server.answers.set(key, { runs_stop_requested: [...server.open] }); server.stopped.push(...server.open); server.last = { cursor: server.answers.size, kind: 'stop_requested' }; }
    await server.hold; if (server.lose) throw new Error('lost'); return server.answers.get(key);
  };
  return { server, api: { hostedAgents: async () => ({ agents: [read()] }), hostedAgent: async () => read(), stopAgent } };
}
for (const mode of ['readable', 'unreadable', 'legacy']) {
  test(`after a lost stop, stopping again also stops a run that started since (${mode} status)`, async () => {
    const made = stoppable({ legacy: mode === 'legacy' }); const { server } = made; const { ui, press } = await controlUi(made);
    server.lose = true; await press('Stop open runs'); assert.deepEqual(server.stopped, ['r1']);
    server.lose = false; server.open = ['r2']; server.unreadable = mode === 'unreadable'; await ui.submit('agent-control-form');
    assert.deepEqual(server.stopped, ['r1', 'r2']); assert.notEqual(server.keys[1], server.keys[0]); assert.match(ui.state.notices.at(-1), /Stop requested for 1 open run/);
  });
}
test('a stop submitted twice before its answer is sent once', async () => {
  const made = stoppable(); const { server } = made; const { ui, press } = await controlUi(made); let release; server.hold = new Promise(resolve => { release = resolve; });
  await press('Stop open runs'); await ui.submit('agent-control-form'); assert.equal(server.keys.length, 1);
  release(); await ui.submit('agent-control-form'); assert.equal(server.keys.length, 1);
});
test('a lost stop does not change the key of an unanswered pause', () => {
  const keys = createControlKeys(); keys.sent('a', 'pause', { paused: false }); const pause = keys.attempt('a', 'pause'); const stop = keys.attempt('a', 'stop');
  keys.failed('a', 'stop'); assert.notEqual(keys.attempt('a', 'stop'), stop); assert.equal(keys.attempt('a', 'pause'), pause); assert.equal(keys.unanswered('a', 'pause'), true);
  keys.failed('a', 'pause'); assert.equal(keys.attempt('a', 'pause'), pause);
});
test('a control key never moves back, and an older control plane retires it by the paused flag', () => {
  const keys = createControlKeys(); keys.answered('a', 0); keys.answered('a', 1); keys.answered('a', 0); assert.equal(keys.count('a'), 2);
  keys.sent('a', 'pause', { paused: false }); keys.seen('a', { paused: false }); keys.seen('a', { paused: true }); assert.equal(keys.count('a'), 2); assert.equal(keys.unanswered('a', 'pause'), true);
  keys.seen('a', { paused: false }); assert.equal(keys.count('a'), 3); assert.equal(keys.unanswered('a', 'pause'), false);
});

test('what a failed refresh keeps cannot be answered and does not stay unread', async () => {
  let fail = false; let answer; const down = value => async () => { if (fail) throw new Error('down'); return value; };
  const ui = viewFixture(createAgentsView, api({ hostedAgents: down({ agents: [old] }), agentQuestions: down({ questions: [{ run_id: 'r', question_id: 'q', question: 'Which?' }] }), involvement: async (_id, _project, { agent }) => (agent ? new Promise(resolve => { answer = resolve; }) : { ok: false, status: 503 }) }));
  await ui.view.load(); const record = () => buttonIn(ui.$('agent-questions'), 'Record answer'); assert.equal(record().disabled, false);
  fail = true; await assert.rejects(ui.view.load()); answer({ project_id: 'p1', effective_level: 'autonomous' });
  assert.equal(record().disabled, true); assert.match(allText(ui.$('agent-list')), /Involvement: could not be read; refresh/);
  ui.view.availability(); assert.equal(record().disabled, true); await ui.click(record()); assert.match(ui.state.errors.at(-1), /Refresh, then answer/); assert.equal(ui.named('answerAgentQuestion').length, 0);
  fail = false; await ui.view.load(); assert.equal(record().disabled, false);
});

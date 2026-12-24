import assert from 'node:assert/strict';
import { test } from 'node:test';
import { agentHarnessCode, agentRows, createAgentsView, harnessText, lastRunText, logLine, readTail, waitingCampaignRows } from '../agents.mjs';
import { allText, all, buttonIn, viewFixture } from './view-fixture.mjs';

const old = { agent: 'chem', paused: false, killed: false, reported_at: 'now', state: 'idle', waiting_questions: [], actions: [], messages_not_yet_read: 0 };
const outcome = { run_id: 'run-1', state: 'failed', code: 'stuck', harness_code: 'harness_stuck' };
const api = (changes = {}) => ({ hostedAgents: async () => ({ agents: [old] }), hostedAgent: async () => ({ ...old, status: null, boundary: 'Reported.' }),
  agentQuestions: async () => ({ questions: [{ run_id: 'run.1', question_id: 'q:1', question: '<b>Which?</b>', options: ['A'], recorded_at: 'now' }] }),
  answerAgentQuestion: async () => ({}), sayToAgent: async () => ({ message_id: 'msg-1' }), pauseAgent: async () => ({}), stopAgent: async () => ({ runs_stop_requested: ['run-1'] }), ...changes });
async function opened(changes) {
  const ui = viewFixture(createAgentsView, api(changes)); await ui.view.load();
  await ui.click(buttonIn(ui.$('agent-list'), 'Open agent')); return ui;
}

test('newer owner-status fields are read from the summary, the raw report, or reported absent', () => {
  const fields = { last_run_outcome: outcome, waiting_campaigns: [{ campaign_id: 'camp_1', run_id: 'run-1', until: 'terminal', deadline_at: 0 }] };
  for (const agent of [{ ...old, ...fields }, { ...old, status: fields }]) {
    assert.equal(lastRunText(agent), 'run-1 · failed · stuck'); assert.equal(agentHarnessCode(agent), 'harness_stuck');
    assert.deepEqual(waitingCampaignRows(agent), [['camp_1', 'run-1', 'terminal', '1970-01-01T00:00:00.000Z']]);
  }
  assert.equal(agentHarnessCode({ ...old, harness_code: 'harness_budget' }), 'harness_budget');
  for (const agent of [old, { ...old, status: null, last_run_outcome: null, harness_code: null, waiting_campaigns: null }]) {
    const rows = Object.fromEntries(agentRows(agent));
    assert.equal(rows['Last run outcome'], 'none reported'); assert.equal(rows['Harness code'], 'none reported'); assert.equal(rows['Waiting campaigns'], 0);
    assert.equal(rows['Model spend today'], 'unknown', 'a missing spend is never shown as zero');
  }
  assert.match(harnessText('control_unreachable'), /control plane/); assert.equal(harnessText('new_code'), 'new_code');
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

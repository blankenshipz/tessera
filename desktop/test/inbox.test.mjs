import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { test } from 'node:test';
import { costText, createInboxPanel, createInboxView, decisionBody, findItem, inboxError, involvementBody, involvementRows, isRefusal, itemActions, needsConfirmation, raisesLevel, STALE_MS } from '../inbox.mjs';
import { all, allText, buttonIn, settle, viewFixture } from './view-fixture.mjs';

const item = (changes = {}) => ({ item_id: 'campaign_approval:c1', kind: 'campaign_approval', project_id: 'p1', subject: { kind: 'campaign', id: 'c1' },
  subject_digest: 'd'.repeat(64), revision: 3, title: 'Approve campaign', reasons: ['submitted'], recommended_action: null, recommended_by: null, risk: 'high',
  cost_cents: 500, deadline: null, on_timeout: null, state: 'open', overdue: false, allowed_actions: ['approve', 'cancel'], agent: null, agent_text: null, created_at: 'now', ...changes });
const question = (changes = {}) => item({ item_id: 'agent_question:q1', kind: 'agent_question', cost_cents: null, allowed_actions: ['answer', 'steer'], agent: 'chem', ...changes });
const page = (items, changes = {}) => ({ items, next_cursor: null, counts: { total: items.length, overdue: 0 }, sources_unavailable: [], ...changes });
const level = (changes = {}) => ({ project_id: 'p1', configured_level: null, effective_level: 'hands_on', set_by_scope: null, downgrades: [], scopes: [], delegation: { usable: false }, ...changes });
const reply = async (_id, itemId, body) => ({ item_id: itemId, action: body.action, settled: body.action !== 'steer', result: {} });
const LOST = 'Command outcome is unknown. Reconnect to this connection and inspect its history before retrying.';

/** `ui.items` is what the server lists; `ui.time.now` is the client's clock. */
async function opened(items, methods = {}, identity) {
  const server = { items }; const time = { now: 1_000_000, timers: [] }; let root;
  const api = { loadInbox: async () => page(server.items), decideItem: reply, acknowledgeItem: async () => ({}), snoozeItem: async () => ({}),
    loadInvolvement: async () => level(), setInvolvement: async () => ({}), ...methods };
  const ui = viewFixture(({ api: data, $: _unused, ...tools }) => {
    root = tools.element('section');
    return createInboxView({ ...tools, data, root, now: () => time.now, schedule: (work, ms) => { const timer = { work, ms }; time.timers.push(timer); return () => { timer.off = true; }; } });
  }, api, identity);
  await ui.view.load();
  const button = label => buttonIn(root, label);
  const inputs = tag => all(root, node => node.tagName === tag);
  const labelled = text => all(root, node => node.tagName === 'label' && node.textContent.startsWith(text))[0]?.children[0];
  return { ...ui, root, server, time, button, inputs, labelled, press: label => { const node = button(label); assert.ok(node, `no button ${label}`); assert.equal(node.disabled, false, `${label} is disabled`); return ui.click(node); } };
}
async function approve(ui, { confirm = true } = {}) {
  await ui.press('Approve'); ui.labelled('I reviewed').checked = confirm; await ui.press('Submit: Approve');
}

test('only the actions the server allows are offered', async () => {
  const LABELS = ['Approve', 'Reject', 'Cancel campaign', 'Go', 'No go', 'Lock', 'Answer', 'Mark reviewed', 'Close', 'Steer'];
  for (const [allowed, wanted] of [[['approve', 'cancel'], ['Approve', 'Cancel campaign']], [['lock', 'reject', 'steer'], ['Reject', 'Lock', 'Steer']], [[], []], [undefined, []], ['approve', []]]) {
    const ui = await opened([item({ allowed_actions: allowed, recommended_action: 'approve' })]);
    assert.deepEqual(LABELS.filter(label => ui.button(label)), wanted);
  }
  const extra = await opened([item({ allowed_actions: ['extend'] })]); assert.ok(extra.button('Decide: extend'), 'a custom action the server lists is offered by name');
  assert.deepEqual(itemActions(item({ state: 'closed' })), []); assert.deepEqual(itemActions(item({ subject_digest: '' })), []); assert.deepEqual(itemActions(item({ revision: null })), []);
  assert.throws(() => decisionBody(item(), 'reject', { confirmed: true }), /does not allow/);
});

test('a paid or irreversible decision is sent only after an explicit confirmation', async () => {
  const ui = await opened([item()]); await approve(ui, { confirm: false });
  assert.equal(ui.named('decideItem').length, 0); assert.match(ui.state.errors.at(-1), /Confirm the displayed cost/);
  assert.match(allText(ui.root), /500 cents/);
  ui.labelled('I reviewed').checked = true; await ui.press('Submit: Approve');
  assert.deepEqual(ui.named('decideItem')[0], ['decideItem', 'one', 'campaign_approval:c1', { action: 'approve', subject_digest: 'd'.repeat(64), expected_revision: 3 }, 'key']);
  for (const [entry, action, wanted] of [[item(), 'approve', true], [item({ cost_cents: null }), 'approve', true], [item({ cost_cents: 0 }), 'reject', true], [question(), 'answer', false],
    [question({ cost_cents: 1 }), 'answer', true], [question({ agent_text: { claimed_cost_cents: 9 } }), 'answer', true], [question({ cost_cents: 'x' }), 'answer', true], [item(), 'steer', false]]) assert.equal(needsConfirmation(entry, action), wanted);
  assert.equal(costText(question()), 'not known to the platform'); assert.match(costText(question({ agent_text: { claimed_cost_cents: 9 } })), /requester claims 9/);
});

test('answering and steering need text, and steering an unnamed agent needs a name', async () => {
  const ui = await opened([question()]);
  await ui.press('Answer'); await ui.press('Submit: Answer'); assert.match(ui.state.errors.at(-1), /Write a message/); assert.equal(ui.named('decideItem').length, 0);
  ui.labelled('Message').value = ' yes '; await ui.press('Submit: Answer'); assert.equal(ui.named('decideItem')[0][3].message, 'yes');
  assert.throws(() => decisionBody(item({ allowed_actions: ['steer'] }), 'steer', { message: 'x' }), /Name the agent/);
  assert.equal(decisionBody(item({ allowed_actions: ['steer'] }), 'steer', { message: 'x', agent: 'chem' }).agent, 'chem');
});

test('an offline or read-only client can decide nothing and says so', async () => {
  const ui = await opened([item()]); await ui.press('Approve'); ui.labelled('I reviewed').checked = true;
  const submit = ui.button('Submit: Approve'); ui.state.mutable = false; ui.view.availability();
  for (const label of ['Approve', 'Cancel campaign', 'Submit: Approve', 'Mark as seen', 'Set this level']) assert.equal(ui.button(label).disabled, true, label);
  assert.match(allText(ui.root), /Changes are unavailable/);
  await ui.click(submit); assert.equal(ui.named('decideItem').length, 0, 'a click that still arrives is refused'); assert.match(ui.state.errors.at(-1), /unavailable/);
});

test('a list that is too old, or whose refresh failed, cannot be decided until it is read again', async () => {
  let fail = false; const ui = await opened([item()], { loadInbox: async () => { if (fail) throw new Error('down'); return page([item()]); } });
  ui.time.now += STALE_MS; ui.time.timers.filter(timer => !timer.off).at(-1).work();
  assert.equal(ui.button('Approve').disabled, true); assert.match(allText(ui.root), /read too long ago/);
  await ui.press('Refresh inbox'); assert.equal(ui.button('Approve').disabled, false);
  fail = true; await ui.press('Refresh inbox'); assert.equal(ui.button('Approve').disabled, true); assert.match(allText(ui.root), /last refresh failed/);
  fail = false; await ui.press('Refresh inbox'); await ui.press('Approve'); ui.labelled('I reviewed').checked = true;
  const submit = ui.button('Submit: Approve'); ui.time.now += STALE_MS; await ui.click(submit);
  assert.equal(ui.named('decideItem').length, 0, 'the age is checked again when the decision is sent');
});

test('an item that changed under an open review is not decided', async () => {
  const ui = await opened([item()]); await ui.press('Approve'); ui.labelled('I reviewed').checked = true;
  const submit = ui.button('Submit: Approve'); await ui.press('Refresh inbox'); assert.equal(ui.button('Submit: Approve'), submit, 'an unchanged item keeps its draft');
  ui.server.items = [item({ revision: 4 })]; await ui.press('Refresh inbox'); assert.equal(ui.button('Submit: Approve'), undefined);
  await ui.click(submit); assert.equal(ui.named('decideItem').length, 0); assert.match(ui.state.errors.at(-1), /changed/);
});

test('a lost answer shows an unknown outcome and offers nothing until the item was read again', async () => {
  let release; let readable = false; let lost = true;
  const ui = await opened([item()], { decideItem: async (...args) => { if (lost) throw new Error(LOST); return reply(...args); },
    loadInbox: async (_id, _project, query) => { if (query.kind) { await new Promise(resolve => { release = resolve; }); if (!readable) throw new Error('down'); } return page([item({ revision: 3 })]); } });
  await approve(ui);
  assert.match(allText(ui.root), /Outcome unknown/); for (const label of ['Approve', 'Cancel campaign', 'Submit: Approve']) assert.equal(ui.button(label), undefined, label);
  release(); await settle(); assert.match(ui.state.errors.at(-1), /Outcome unknown.*could not be read again/); assert.equal(ui.button('Approve'), undefined);
  await ui.press('Refresh inbox'); assert.equal(ui.button('Approve'), undefined, 'a list refresh alone does not settle it');
  readable = true; await ui.press('Read this item again'); release(); await settle();
  assert.match(ui.state.notices.at(-1), /Outcome unknown.*still waits.*same request/);
  lost = false; await approve(ui); const sent = ui.named('decideItem'); assert.equal(sent.length, 2); assert.deepEqual(sent[0], sent[1]);
  assert.equal(ui.state.commands[0][0], ui.state.commands[1][0], 'the retry runs under the same command scope, so it reuses the key');
  assert.deepEqual(ui.named('loadInbox').find(call => call[3].kind).slice(1, 3), ['one', null]);
});

test('an unknown outcome outlives a project change, and a settled item is reported as such', async () => {
  let reject; const ui = await opened([item()], { decideItem: () => new Promise((_resolve, no) => { reject = no; }) });
  await approve(ui); assert.match(allText(ui.root), /Sending/);
  ui.view.clear(); await ui.view.load(); assert.equal(ui.button('Approve'), undefined, 'a decision under way still blocks its item');
  ui.server.items = []; reject(new Error(LOST)); await settle(); assert.match(ui.state.errors.at(-1), /Outcome unknown.*no longer waits/); assert.match(allText(ui.root), /Nothing waits/);
});

test('a decision lost with its connection is still reported', async () => {
  let ui; ui = await opened([item()], { decideItem: async () => { ui.state.connectionId = 'two'; throw new Error('Connection changed.'); } });
  await approve(ui); assert.match(ui.state.errors.at(-1), /Outcome unknown/); assert.equal(ui.named('loadInbox').length, 1, 'the other connection is not asked about it');
});

test('an answer that names another item is not taken as recorded', async () => {
  const ui = await opened([item()], { decideItem: async () => ({}) }); await approve(ui); assert.match(ui.state.errors.at(-1), /Outcome unknown/);
});

test('a refusal is shown as one, and the item is read again', async () => {
  const ui = await opened([item()], { decideItem: async () => { ui.server.items = [item({ revision: 4 })]; throw new Error('Control request failed (409). Refresh.'); } });
  await approve(ui); assert.match(ui.state.errors.at(-1), /refused; nothing was decided.*409/); assert.doesNotMatch(ui.state.errors.at(-1), /Outcome unknown/);
  await approve(ui); assert.equal(ui.named('decideItem')[1][3].expected_revision, 4);
  for (const [error, wanted] of [[{ status: 409 }, true], [{ status: 408 }, false], [{ status: 503 }, false], [new Error('Control request failed (500). x'), false], [new Error(LOST), false], [undefined, false]]) assert.equal(isRefusal(error), wanted);
});

test('a missing item proves nothing while a source or a page is unread', async () => {
  const pages = { null: page([], { next_cursor: 'b' }), b: page([item()]) };
  assert.equal((await findItem(async cursor => pages[cursor], item().item_id)).revision, 3); assert.equal(await findItem(async () => page([]), 'x:1'), null);
  await assert.rejects(findItem(async () => page([], { sources_unavailable: [{ source: 'campaigns' }] }), 'x:1'), /may still wait/);
  await assert.rejects(findItem(async () => page([], { next_cursor: 'again' }), 'x:1'), /may still wait/); await assert.rejects(findItem(async () => ({ items: [] }), 'x:1'), /usable inbox/);
});

test('an empty list never hides a source that could not be read', async () => {
  const ui = await opened([], { loadInbox: async () => page([], { sources_unavailable: [{ source: 'gates' }] }) });
  assert.match(allText(ui.root), /Incomplete: gates/); assert.doesNotMatch(allText(ui.root), /Nothing waits/);
});

test('agent text is written as text, apart from the platform’s values', async () => {
  const hostile = '<img src=x onerror=alert(1)>'; // the fixture throws on any use of innerHTML
  const ui = await opened([item({ title: hostile, agent_text: { author_agent: 'chem', campaign_name: hostile, claimed_risk: 'low' } })]);
  const box = all(ui.root, node => node.className === 'agent-text')[0]; assert.ok(box.textContent.includes(hostile)); assert.equal(all(ui.root, node => node.tagName === 'img').length, 0);
  assert.match(allText(ui.root), /By chem\. Not verified/);
  assert.doesNotMatch(readFileSync(new URL('../inbox.mjs', import.meta.url), 'utf8'), /innerHTML|insertAdjacentHTML|window\.|fetch\(|ipcRenderer/);
});

test('seen and snoozed change the view only, and paging adds items once', async () => {
  const ui = await opened([], { loadInbox: async (_id, _project, query) => (query.cursor ? page([item(), question()]) : page([item()], { next_cursor: 'n' })) });
  await ui.press('More items'); assert.equal(all(ui.root, node => node.tagName === 'article').length, 2);
  await ui.press('Mark as seen'); assert.deepEqual(ui.named('acknowledgeItem')[0].slice(1), ['one', 'campaign_approval:c1', 'key']); assert.match(ui.state.notices.at(-1), /Nothing was decided/);
  await ui.press('Snooze 4 hours'); assert.deepEqual(ui.named('snoozeItem')[0][3], { snoozed_until: new Date(ui.time.now + 4 * 3600000).toISOString() }); assert.equal(ui.named('decideItem').length, 0);
});

test('a non-owner reads nothing, which would end the connection', async () => {
  const ui = await opened([item()], {}, { role: 'agent' }); assert.equal(ui.calls.length, 0); assert.match(allText(ui.root), /Only a person/);
});

test('the level view says what is configured, what applies and why it was lowered', () => {
  const rows = Object.fromEntries(involvementRows(level({ configured_level: 'autonomous', set_by_scope: { scope_kind: 'project', scope_id: 'p1' }, downgrades: ['no_valid_delegation', 'new_code'] })));
  assert.match(rows['Configured level'], /^Autonomous/); assert.match(rows['Effective level'], /^Hands-on/); assert.match(rows['Lowered because'], /no_valid_delegation: no delegation is usable.*new_code/);
  assert.equal(raisesLevel(null, 'escalation'), true); assert.equal(raisesLevel(null, 'hands_on'), false); assert.equal(raisesLevel({ level: 'autonomous' }, 'escalation'), false); assert.equal(raisesLevel({ level: null }, 'hands_on'), false); assert.equal(raisesLevel({ level: null }, 'escalation'), true);
  assert.throws(() => involvementBody(level(), { kind: 'project' }, { level: 'other', reason: 'x' }), /Choose/);
});

test('a level is set on the scope that was read, at its revision, and raising it is confirmed', async () => {
  const view = level({ scopes: [{ scope_kind: 'project', scope_id: 'p1', level: 'escalation', revision: 7 }, { scope_kind: 'agent', scope_id: 'chem', level: 'hands_on', revision: 2 }] });
  const ui = await opened([], { loadInvolvement: async () => view });
  ui.labelled('Level of').value = 'agent'; ui.labelled('Campaign ID').value = 'chem'; await ui.press('Show level'); assert.deepEqual(ui.named('loadInvolvement')[1][3], { campaignId: null, agent: 'chem' });
  ui.labelled('Level of').value = 'project'; // not shown yet, so it is not what gets set
  ui.labelled('New level').value = 'autonomous'; await ui.press('Set this level'); assert.match(ui.state.errors.at(-1), /Give a reason/);
  ui.labelled('Reason').value = 'trusted'; await ui.press('Set this level'); assert.match(ui.state.errors.at(-1), /without you/); assert.equal(ui.named('setInvolvement').length, 0);
  ui.labelled('I understand').checked = true; await ui.press('Set this level');
  assert.deepEqual(ui.named('setInvolvement')[0].slice(1), ['one', 'p1', { level: 'autonomous', reason: 'trusted', scope_kind: 'agent', scope_id: 'chem', expected_revision: 2 }, 'key']);
});

test('a confirmation does not carry over to another level', async () => {
  const ui = await opened([], { loadInvolvement: async () => level() });
  const choose = name => { const node = ui.labelled('New level'); node.value = name; node.listeners.change(); };
  ui.labelled('Reason').value = 'trusted'; choose('escalation'); ui.labelled('I understand').checked = true;
  choose('autonomous'); assert.equal(ui.labelled('I understand').checked, false);
  await ui.press('Set this level'); assert.match(ui.state.errors.at(-1), /without you/); assert.equal(ui.named('setInvolvement').length, 0);
});

test('a lost level change is unknown until the level was read again', async () => {
  let fail = false; const ui = await opened([], { loadInvolvement: async () => { if (fail) throw new Error('down'); return level(); }, setInvolvement: async () => { fail = true; throw new Error(LOST); } });
  ui.labelled('Reason').value = 'x'; await ui.press('Set this level'); assert.match(ui.state.errors.at(-1), /Outcome unknown.*could not be read again/); assert.equal(ui.button('Set this level').disabled, true);
  fail = false; await ui.press('Show level'); assert.equal(ui.button('Set this level').disabled, false);
});

// -- the mounted panel, over bridge result envelopes
const ok = value => ({ ok: true, value });
function mounted(replies = {}, identity) {
  const server = { items: [item()] };
  const ui = viewFixture(createInboxPanel, { ownerInbox: async () => ok(page(server.items)), involvement: async (_id, project) => ok(level({ project_id: project, effective_level: 'escalation' })),
    decideInboxItem: async (_id, itemId, body) => { server.items = []; return ok({ item_id: itemId, action: body.action, settled: true }); }, ...replies }, identity);
  const root = ui.$('inbox-root'); const labelled = text => all(root, node => node.tagName === 'label' && node.textContent.startsWith(text))[0].children[0];
  return { ...ui, server, root, labelled, badge: ui.$('inbox-badge'), summary: ui.$('project-oversight'), press: label => ui.click(buttonIn(root, label)) };
}

test('the badge and summary show what waits, from one small read, and only to a person', async () => {
  const ui = mounted(); assert.equal(ui.badge.hidden, true); assert.equal(ui.summary.hidden, true);
  await ui.view.refresh();
  assert.deepEqual(ui.calls, [['ownerInbox', 'one', 'p1', { limit: 1 }], ['involvement', 'one', 'p1', {}]]);
  assert.equal(ui.badge.hidden, false); assert.equal(ui.badge.textContent, '1 waiting'); assert.equal(ui.summary.textContent, 'Involvement: Escalation · 1 waiting');
  await ui.view.refresh(); assert.equal(ui.calls.length, 2, 'nothing is read twice');
  ui.server.items = []; ui.view.clear(); assert.equal(ui.badge.hidden, true); await ui.view.refresh();
  assert.equal(ui.badge.hidden, true); assert.match(ui.summary.textContent, /nothing waiting/);
  const agent = mounted({}, { role: 'agent' }); await agent.view.refresh(); await agent.view.load();
  assert.equal(agent.calls.length, 0); assert.equal(agent.badge.hidden, true); assert.equal(agent.summary.hidden, true);
  const down = mounted({ ownerInbox: async () => ({ ok: false, status: 403, code: null, sent: true }) }); await down.view.refresh();
  assert.equal(down.badge.hidden, true); assert.match(down.summary.textContent, /Escalation · inbox not read/);
});

test('the open view feeds the badge itself, and a confirmed decision updates it', async () => {
  const ui = mounted(); await ui.view.load();
  assert.equal(ui.named('ownerInbox').length, 1); assert.equal(ui.named('involvement').length, 1); assert.equal(ui.badge.textContent, '1 waiting');
  await ui.press('Approve'); await ui.press('Submit: Approve');
  assert.equal(ui.named('decideInboxItem').length, 0); assert.match(ui.state.errors.at(-1), /Confirm the displayed cost/);
  ui.labelled('I reviewed').checked = true; await ui.press('Submit: Approve');
  assert.deepEqual(ui.named('decideInboxItem')[0].slice(1, 3), ['one', 'campaign_approval:c1']);
  assert.equal(ui.badge.hidden, true); assert.equal(ui.named('ownerInbox').length, 2, 'the list was read again, and nothing else');
  const wide = mounted(); await wide.view.load(); wide.labelled('Include snoozed').checked = true;
  await wide.press('Approve'); wide.labelled('I reviewed').checked = true; await wide.press('Submit: Approve');
  assert.equal(wide.badge.hidden, true, 'a filtered list cannot give the count, so it is read once'); assert.equal(wide.named('ownerInbox').length, 3);
});

test('without a project the inbox lists everything and the level needs one', async () => {
  const ui = mounted(); ui.state.project = null; await ui.view.load();
  assert.deepEqual(ui.calls.map(call => call.slice(0, 3)), [['ownerInbox', 'one', null]]); assert.match(allText(ui.root), /Select a project/);
  assert.equal(ui.badge.textContent, '1 waiting'); assert.equal(ui.summary.hidden, true);
});

test('refusals and lost answers are told apart and explained without server text', async () => {
  for (const [result, wanted] of [[{ status: 403, code: null, sent: true }, /was refused; nothing was decided.*Only the owner.*on hold.*\(403\)/],
    [{ status: 409, code: 'item_changed', sent: true }, /refused.*changed since you read it.*\(409, item_changed\)/], [{ status: null, code: null, sent: true }, /Outcome unknown/],
    [{ status: 503, code: null, sent: false }, /refused.*was not sent/], [{ status: 500, code: null, sent: true }, /Outcome unknown/]]) {
    const ui = mounted({ decideInboxItem: async () => ({ ok: false, ...result }) }); await ui.view.load();
    await ui.press('Approve'); ui.labelled('I reviewed').checked = true; await ui.press('Submit: Approve');
    assert.match(ui.state.errors.at(-1), wanted);
  }
  assert.match(inboxError({ status: 409, code: 'NOT A CODE', sent: true }).message, /changed since you read it.*\(409\)$/);
  const stale = mounted({ setInvolvement: async () => ({ ok: false, status: 409, code: null, sent: true }) }); await stale.view.load();
  stale.labelled('New level').value = 'autonomous'; stale.labelled('Reason').value = 'why'; await stale.press('Set this level');
  assert.equal(stale.named('setInvolvement').length, 0); assert.match(stale.state.errors.at(-1), /Confirm that decisions/);
  stale.labelled('I understand').checked = true; await stale.press('Set this level');
  assert.equal(stale.named('setInvolvement').length, 1); assert.match(stale.state.errors.at(-1), /level was not changed.*\(409\).*read again/);
});

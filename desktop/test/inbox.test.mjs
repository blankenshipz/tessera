import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { test } from 'node:test';
import { agentTextShown, costText, countsText, filterItems, inboxCounts, truncationText, createInboxPanel, createInboxView, decisionBody, findItem, inboxError, replaceItem, involvementBody, involvementRows, isRefusal, itemActions, itemNote, itemRows, reasonText, needsConfirmation, raisesLevel, STALE_MS } from '../inbox.mjs';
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

test('a withheld module config is named as visible to the owner only', async () => {
  const text = { author_agent: 'chem', config: {}, config_withheld: true };
  assert.deepEqual(agentTextShown(text), { author_agent: 'chem', config: 'visible to the owner only' });
  assert.deepEqual(agentTextShown({ ...text, config: { mode: 'data_only' } }).config, { mode: 'data_only', 'other settings': 'visible to the owner only' });
  const full = { config: { experiment_ref: 'x' } }; assert.equal(agentTextShown(full), full);
  const ui = await opened([item({ agent_text: text })]);
  const box = all(ui.root, node => node.className === 'agent-text')[0]; assert.match(box.textContent, /"config": "visible to the owner only"/); assert.doesNotMatch(box.textContent, /\{\}/);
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
  assert.match(rows['Configured level'], /^Autonomous/); assert.match(rows['Effective level'], /^Hands-on/); assert.match(rows['Lowered because'], /^no delegation is usable.*new code/);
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

// -- the summary and the filters over what is loaded
const seenItem = (changes = {}) => item({ item_id: 'campaign_approval:seen', title: 'Seen campaign', state: 'acknowledged', ...changes });
const snoozedItem = (changes = {}) => item({ item_id: 'campaign_approval:later', title: 'Snoozed campaign', state: 'snoozed', ...changes });
const titles = ui => all(ui.root, node => node.tagName === 'h3' && / campaign$/.test(node.textContent)).map(node => node.textContent);
const chip = (ui, label) => { const node = ui.button(label); return [node.children[0].textContent, node.attributes['aria-pressed'], node.attributes['aria-label']]; };
const strip = ui => all(ui.root, node => node.className === 'inbox-summary')[0];
const warnings = ui => all(ui.root, node => node.className === 'warning').map(node => node.textContent).join(' ');
/** A server that leaves snoozed items out unless it is asked for them. */
const marked = (items, changes = {}) => ({ loadInbox: async (_id, _project, query) => page(items.filter(entry => query.includeSnoozed || entry.state !== 'snoozed'), changes) });

test('the counts follow the state of each loaded item, in singular and plural', () => {
  const items = [item(), item({ overdue: true }), seenItem(), snoozedItem(), item({ state: 'brand_new' })];
  assert.deepEqual(inboxCounts(items), { total: 5, open: 2, acknowledged: 1, snoozed: 1, other: 1, overdue: 1 });
  assert.equal(countsText(inboxCounts(items), { includesSnoozed: true }), '5 open items loaded · 2 new · 1 seen · 1 snoozed · 1 in another state · 1 overdue');
  assert.equal(countsText(inboxCounts([item()])), '1 open item loaded · 1 new · 0 seen · snoozed items not included · 0 overdue');
  assert.deepEqual(['all', 'open', 'snoozed'].map(name => filterItems(items, name).length), [5, 2, 1]);
  assert.equal(truncationText({ loaded: 3, more: false, total: 3 }), null);
  assert.match(truncationText({ loaded: 1, more: true, total: 1, overdue: 0 }), /only the 1 item loaded so far\. The server lists 1 item, 0 overdue\./);
  assert.doesNotMatch(truncationText({ loaded: 1, more: true }), /server lists/, 'a total that was not reported is not made up');
});

test('each filter shows its items only, without a request or a change', async () => {
  const ui = await opened([], marked([item(), seenItem(), snoozedItem()]));
  assert.match(allText(strip(ui)), /2 open items loaded · 1 new · 1 seen · snoozed items not included/);
  assert.deepEqual(chip(ui, 'Snoozed'), ['not included', 'false', 'Snoozed, not included']);
  ui.labelled('Include snoozed').checked = true; await ui.press('Refresh inbox');
  assert.match(allText(strip(ui)), /3 open items loaded · 1 new · 1 seen · 1 snoozed/); assert.equal(warnings(ui), '');
  const before = ui.calls.length;
  assert.deepEqual(chip(ui, 'All open'), ['3', 'true', 'All open, 3 loaded']); assert.equal(titles(ui).length, 3);
  const node = ui.button('New / unseen'); await ui.press('New / unseen');
  assert.deepEqual(titles(ui), ['Approve campaign']); assert.deepEqual(chip(ui, 'New / unseen'), ['1', 'true', 'New / unseen, 1 loaded']); assert.equal(chip(ui, 'All open')[1], 'false');
  assert.equal(ui.button('New / unseen'), node, 'the button is not replaced, so it keeps the focus');
  await ui.press('Snoozed'); assert.deepEqual(titles(ui), ['Snoozed campaign']);
  await ui.press('All open'); assert.equal(titles(ui).length, 3);
  assert.equal(ui.calls.length, before); assert.deepEqual(ui.state.commands, []);
});

test('filters still work on a list that may no longer be decided, and do not make it decidable', async () => {
  const ui = await opened([item(), seenItem()]); ui.time.now += STALE_MS; ui.state.mutable = false; ui.view.availability();
  await ui.press('New / unseen'); assert.deepEqual(titles(ui), ['Approve campaign']); assert.equal(ui.button('Approve').disabled, true);
});

test('an empty filter says so and is reset with one click', async () => {
  const ui = await opened([seenItem()]); assert.equal(ui.button('Show all open'), undefined);
  await ui.press('New / unseen'); assert.deepEqual(titles(ui), []); assert.match(allText(strip(ui)), /None of the loaded items is new\./); assert.doesNotMatch(allText(ui.root), /Nothing waits/);
  const before = ui.calls.length; await ui.press('Show all open');
  assert.deepEqual(titles(ui), ['Seen campaign']); assert.equal(chip(ui, 'All open')[1], 'true'); assert.equal(ui.button('All open').wasFocused, true);
  assert.equal(ui.button('Show all open'), undefined); assert.doesNotMatch(allText(strip(ui)), /None of/); assert.equal(ui.calls.length, before);
});

test('snoozed items that were not read are not reported as none, and can be loaded', async () => {
  const items = [item(), snoozedItem()]; const ui = await opened([], marked(items));
  await ui.press('Snoozed'); assert.match(allText(strip(ui)), /cannot say whether there are any/); assert.doesNotMatch(allText(strip(ui)), /None of/);
  await ui.press('Load snoozed items'); assert.equal(ui.named('loadInbox').at(-1)[3].includeSnoozed, true); assert.equal(ui.labelled('Include snoozed').checked, true);
  assert.deepEqual(titles(ui), ['Snoozed campaign']); assert.equal(ui.button('Load snoozed items'), undefined);
  items.pop(); await ui.press('Refresh inbox'); assert.match(allText(strip(ui)), /None of the loaded items is snoozed/); assert.deepEqual(chip(ui, 'Snoozed').slice(0, 2), ['0', 'true']);
  assert.deepEqual(ui.state.commands, []);
});

test('counts of a partly loaded list say what they leave out', async () => {
  const counts = { total: 2, overdue: 1 };
  const ui = await opened([], { loadInbox: async (_id, _project, query) => (query.cursor ? page([seenItem()], { counts }) : page([item()], { next_cursor: 'n', counts })) });
  assert.match(warnings(ui), /cover only the 1 item loaded so far\. The server lists 2 items, 1 overdue\. Use “More items”/); assert.match(allText(strip(ui)), /1 open item loaded/);
  await ui.press('New / unseen'); await ui.press('More items');
  assert.equal(warnings(ui), ''); assert.match(allText(strip(ui)), /2 open items loaded · 1 new · 1 seen/); assert.deepEqual(titles(ui), ['Approve campaign'], 'the filter also covers the added page');
  const moved = await opened([], { loadInbox: async () => page([item()], { counts }) }); assert.match(warnings(moved), /changed while it was read; refresh it/);
});

test('another project starts unfiltered, and a refresh of the same one keeps the filter', async () => {
  const ui = await opened([], { ...marked([item(), seenItem(), snoozedItem()]), loadInvolvement: async (_id, project) => level({ project_id: project }) });
  await ui.press('Snoozed'); await ui.press('Load snoozed items');
  ui.view.clear({ keepSelection: true }); await ui.view.load(); assert.deepEqual(titles(ui), ['Snoozed campaign']);
  ui.view.clear({ keepSelection: false }); assert.equal(strip(ui).hidden, true); assert.doesNotMatch(allText(strip(ui)), /loaded ·/);
  ui.state.project = { id: 'p2' }; ui.state.epoch++;
  await ui.view.load(); assert.equal(chip(ui, 'All open')[1], 'true'); assert.equal(ui.named('loadInbox').at(-1)[2], 'p2'); assert.equal(ui.named('loadInbox').at(-1)[3].includeSnoozed, false);
  assert.deepEqual(titles(ui), ['Approve campaign', 'Seen campaign']);
});

test('a refused read clears the items and their counts; a failed or timed-out one keeps them undecidable', async () => {
  for (const status of [401, 403, 404, 408, 503, null]) {
    let fail = false; const ui = await opened([], { loadInbox: async () => { if (fail) throw Object.assign(new Error('no'), { status }); return page([item(), seenItem()]); } });
    await ui.press('New / unseen'); await ui.press('Approve'); fail = true; await ui.press('Refresh inbox');
    const refused = [401, 403, 404].includes(status);
    assert.equal(strip(ui).hidden, refused, String(status)); assert.deepEqual(titles(ui), refused ? [] : ['Approve campaign'], String(status));
    assert.equal(/was refused, so what was shown is cleared/.test(allText(ui.root)), refused); assert.equal(/last refresh failed/.test(allText(ui.root)), !refused);
    if (refused) { assert.equal(ui.button('Submit: Approve'), undefined); assert.doesNotMatch(allText(ui.root), /loaded ·/); } else assert.equal(ui.button('Submit: Approve').disabled, true);
    fail = false; await ui.press('Refresh inbox'); assert.equal(strip(ui).hidden, false); assert.equal(ui.button('Approve').disabled, false);
  }
});

test('a filter hides no open review and no unknown outcome, and an item is decided as before', async () => {
  let lost = true; let readable = false;
  const ui = await opened([], { decideItem: async (...args) => { if (lost) throw Object.assign(new Error('timeout'), { status: 408 }); return reply(...args); },
    loadInbox: async (_id, _project, query) => { if (query.kind && !readable) throw new Error('down'); return page([item(), seenItem()]); } });
  await ui.press('Approve'); ui.labelled('I reviewed').checked = true; const submit = ui.button('Submit: Approve');
  await ui.press('Snoozed'); assert.deepEqual(titles(ui), ['Approve campaign']); assert.match(allText(strip(ui)), /stays listed under every filter/);
  assert.equal(ui.button('Submit: Approve'), submit); assert.equal(ui.labelled('I reviewed').checked, true);
  await ui.press('Submit: Approve'); assert.match(ui.state.errors.at(-1), /Outcome unknown/); assert.match(allText(ui.root), /Outcome unknown/); assert.equal(ui.button('Approve'), undefined);
  readable = true; await ui.press('Read this item again'); assert.deepEqual(titles(ui), [], 'once it was read again the filter applies to it');
  lost = false; await ui.press('New / unseen'); await approve(ui);
  const sent = ui.named('decideItem'); assert.equal(sent.length, 2); assert.deepEqual(sent[0], sent[1]); assert.match(ui.state.notices.at(-1), /Approve: recorded/);
});

test('a refusal while an item is read back clears the list, and the decision stays unresolved', async () => {
  for (const status of [401, 403, 404, 408, 503, null]) {
    const refused = [401, 403, 404].includes(status); let denied = false; const fail = () => { throw Object.assign(new Error('no'), { status }); };
    const ui = await opened([], { decideItem: async () => { denied = true; return fail(); }, loadInbox: async () => (denied ? fail() : page([item(), seenItem()])) });
    await approve(ui); assert.match(ui.state.errors.at(-1), /could not be read again/);
    assert.equal(strip(ui).hidden, refused, String(status)); assert.deepEqual(titles(ui), refused ? ['Approve campaign'] : ['Approve campaign', 'Seen campaign'], String(status));
    assert.equal(ui.button('Approve') === undefined, refused, 'the other item can no longer be decided'); assert.ok(ui.button('Read this item again'), 'the unresolved decision is still shown');
    assert.equal(/was refused, so what was shown is cleared/.test(allText(ui.root)), refused);
    denied = false; await ui.press('Read this item again'); await ui.press('Refresh inbox'); assert.deepEqual(titles(ui), ['Approve campaign', 'Seen campaign']); assert.equal(ui.button('Read this item again'), undefined);
  }
});

test('a list read that started before a refused read-back does not bring the items back', async () => {
  let release; let hold = false; let denied = false;
  const ui = await opened([], { decideItem: async () => { throw new Error(LOST); }, loadInbox: async (_id, _project, query) => {
    if (query.kind) throw Object.assign(new Error('no'), { status: denied ? 403 : 503 });
    if (hold) await new Promise(resolve => { release = resolve; }); return page([item(), seenItem()]); } });
  await approve(ui); hold = true; const refresh = ui.press('Refresh inbox'); await settle(); denied = true; await ui.press('Read this item again');
  release(); await refresh; await settle(); assert.equal(strip(ui).hidden, true); assert.deepEqual(titles(ui), ['Approve campaign']);
});

test('an item read back as snoozed is reported as snoozed, not as still waiting', async () => {
  for (const [decideItem, included] of [[async () => { throw new Error(LOST); }, false], [async () => { throw new Error(LOST); }, true],
    [async () => { throw Object.assign(new Error('Control request failed (409).'), { status: 409 }); }, false]]) {
    const ui = await opened([], { decideItem, loadInbox: async (_id, _project, query) => page([item(query.kind ? { state: 'snoozed' } : {})]) });
    if (included) { ui.labelled('Include snoozed items').checked = true; await ui.press('Refresh inbox'); }
    await approve(ui); await settle(); const text = ui.state.notices.at(-1);
    assert.match(text, /snoozed and still undecided/); assert.doesNotMatch(text, /still waits/);
    assert.equal(/Turn on “Include snoozed items”/.test(text), !included, 'the hint is given only when the list leaves the item out');
  }
});

test('the counts and totals follow an item that was read back', async () => {
  const totals = { total: 3, overdue: 1 }; const items = [item({ overdue: true }), seenItem()];
  assert.deepEqual(replaceItem(items, totals, item().item_id, null), { items: [items[1]], total: 2, overdue: 0 });
  assert.deepEqual(replaceItem(items, totals, item().item_id, item({ state: 'snoozed', overdue: true })), { items: [items[1]], total: 2, overdue: 0 });
  assert.deepEqual(replaceItem(items, totals, item().item_id, item({ state: 'snoozed' }), { includesSnoozed: true }), { items: [item({ state: 'snoozed' }), items[1]], total: 3, overdue: 0 });
  assert.deepEqual(replaceItem(items, totals, 'x:1', null), { items, ...totals }); assert.equal(replaceItem(items, undefined, item().item_id, null).total, undefined, 'no total is made up');
  for (const back of [[], [item({ state: 'snoozed' })]]) {
    const ui = await opened([], { decideItem: async () => { throw new Error(LOST); }, loadInbox: async (_id, _project, query) => (query.kind ? page(back) : page([item(), seenItem()], { next_cursor: 'n', counts: { total: 3, overdue: 0 } })) });
    assert.match(warnings(ui), /The server lists 3 items/); await approve(ui);
    assert.deepEqual(titles(ui), ['Seen campaign']); assert.match(warnings(ui), /only the 1 item loaded so far\. The server lists 2 items/);
    assert.match(allText(strip(ui)), /1 open item loaded · 0 new · 1 seen · snoozed items not included/); assert.equal(chip(ui, 'Snoozed')[0], 'not included');
    await ui.press('Snoozed'); assert.ok(ui.button('Load snoozed items'));
  }
});

test('more items continue the list on screen after snoozed items could not be loaded', async () => {
  let fail = false; const ui = await opened([], { loadInbox: async (_id, _project, query) => { if (fail) throw new Error('down'); return query.cursor ? page([seenItem()]) : page([item()], { next_cursor: 'n' }); } });
  await ui.press('Snoozed'); fail = true; await ui.press('Load snoozed items'); fail = false; await ui.press('More items');
  assert.equal(ui.named('loadInbox').at(-1)[3].includeSnoozed, false); assert.match(allText(strip(ui)), /2 open items loaded .* snoozed items not included/);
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

test('the badge drops its count whichever list read is refused, and counts again once one works', async () => {
  const narrow = ui => { ui.labelled('Show').value = 'all'; return ui.press('Refresh inbox'); };
  const withSnoozed = ui => { ui.labelled('Include snoozed').checked = true; return ui.press('Refresh inbox'); };
  const readBack = async ui => { await ui.press('Approve'); ui.labelled('I reviewed').checked = true; await ui.press('Submit: Approve'); };
  for (const [name, read] of Object.entries({ default: ui => ui.press('Refresh inbox'), more: ui => ui.press('More items'), narrow, withSnoozed, readBack })) {
    for (const status of [403, 503]) {
      let failing = false; const failed = { ok: false, status, code: null, sent: true };
      const ui = mounted({ ownerInbox: async () => (failing ? failed : ok(page([item()], { next_cursor: 'n' }))), decideInboxItem: async () => { failing = true; return failed; } });
      await ui.view.load(); assert.equal(ui.badge.textContent, '1 waiting');
      failing = name !== 'readBack'; await read(ui);
      // A failed read says nothing about access, so only the default list, which is the count, drops it then.
      const dropped = status === 403 || name === 'default';
      assert.equal(ui.badge.hidden, dropped, `${name} ${status}`); assert.match(ui.summary.textContent, dropped ? /inbox not read/ : /1 waiting/);
      failing = false; await ui.press('Refresh inbox'); await settle(); assert.equal(ui.badge.textContent, '1 waiting', `${name} ${status}`);
    }
  }
});

test('without a project the inbox lists everything and the level needs one', async () => {
  const ui = mounted(); ui.state.project = null; await ui.view.load();
  assert.deepEqual(ui.calls.map(call => call.slice(0, 3)), [['ownerInbox', 'one', null]]); assert.match(allText(ui.root), /Select a project/);
  assert.equal(ui.badge.textContent, '1 waiting'); assert.equal(ui.summary.hidden, true);
});

test('refusals and lost answers are told apart and explained without server text', async () => {
  for (const [result, wanted] of [[{ status: 403, code: null, sent: true }, /was refused; nothing was decided.*Only the owner.*on hold.*\(403\)/],
    [{ status: 409, code: 'item_changed', sent: true }, /refused.*changed since you read it.*\(409, item_changed\)/], [{ status: null, code: null, sent: true }, /Outcome unknown/],
    [{ status: 409, code: 'module_disabled_on_server', sent: true }, /refused; nothing was decided.*The owner can enable it on the Modules page, then try again\. \(409, module_disabled_on_server\)/],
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

test('an item says in words what it is, why it waits and what happens without a decision', () => {
  const rows = Object.fromEntries(itemRows(question({ reasons: ['awaiting_answer', 'brand_new_code'], on_timeout: 'continue_without', recommended_action: 'no_go', recommended_by: 'chem' })));
  assert.equal(rows['What it is'], 'Question from an agent'); assert.equal(rows['Why it waits'], 'an agent run waits for your answer; brand new code'); assert.match(rows['If you do not decide'], /without an answer.*Nothing is approved/); assert.equal(rows.Recommended, 'No go, by chem');
  assert.equal(reasonText('attempt_outcome_unknown: resolve_unknown_attempt'), 'nobody knows yet whether an attempt ran or finished (suggested: resolve unknown attempt)'); assert.equal(reasonText('rule:max_cost'), 'the rule “max_cost” applies');
  for (const kind of ['campaign_approval', 'gate_decision', 'agent_question', 'decision_request', 'experiment_or_module_change', 'research_review', 'trading_data_decision', 'stuck_campaign']) assert.notEqual(Object.fromEntries(itemRows(item({ kind })))['If you do not decide'], 'not reported', kind);
  assert.equal(Object.fromEntries(itemRows(item({ kind: 'toString' })))['If you do not decide'], 'not reported');
  for (const code of ['salad_slot_mismatch', 'heavy_stage_on_local', 'heavy_stage_refused_local']) assert.doesNotMatch(reasonText(code), /salad|slot|heavy|_/);
  assert.equal(reasonText('toString'), 'toString'); assert.equal(reasonText('Free <b>text</b>: kept'), 'Free <b>text</b>: kept');
});

test('an unknown outcome is explained and offers only what the server allows', async () => {
  const unknown = item({ kind: 'trading_data_decision', decision_state: 'outcome_unknown', reasons: ['outcome_unknown'], allowed_actions: ['close'] });
  const ui = await opened([unknown]); assert.match(allText(ui.root), /may or may not have taken effect/); assert.ok(ui.button('Close')); assert.equal(ui.button('Approve'), undefined);
  assert.match(itemNote(item({ kind: 'stuck_campaign', reasons: ['attempt_outcome_unknown: resolve_unknown_attempt'], allowed_actions: ['cancel'] })), /before you submit the same work again/);
  assert.match(itemNote(item({ kind: 'gate_decision', allowed_actions: [] })), /not finished/); assert.match(itemNote(item({ allowed_actions: [] })), /no action/);
  // The control plane adds `steer` to every open item of a project; it settles nothing.
  assert.match(itemNote(item({ kind: 'gate_decision', allowed_actions: ['steer'] })), /Nothing can be decided yet/); assert.match(itemNote(item({ allowed_actions: ['steer'] })), /no action that settles/); assert.equal(itemNote(item({ kind: 'gate_decision', allowed_actions: ['go', 'no_go', 'steer'] })), null);
  const gate = await opened([item({ kind: 'gate_decision', allowed_actions: ['steer'] })]); assert.match(allText(gate.root), /Nothing can be decided yet/); assert.ok(gate.button('Steer'));
  assert.match(itemNote(question()), /can go on once you answer and nothing else holds it/); assert.equal(itemNote(item()), null);
  assert.match(allText((await opened([])).root), /Nothing waits for you here/); assert.match(allText(ui.root), /not listed here/);
});

test('an item whose earlier decision has an unknown outcome is drawn with its note and no way to approve or repeat it', async () => {
  // As the control plane sends it: only `close`, or nothing once it is closed.
  for (const changes of [{}, { decision_state: undefined }, { recommended_action: 'approve' }, { state: 'closed', allowed_actions: [] }]) {
    const ui = await opened([item({ item_id: 'trading_data_decision:t1', kind: 'trading_data_decision', project_id: null, decision_state: 'outcome_unknown', reasons: ['outcome_unknown'], allowed_actions: ['close'], ...changes })]);
    assert.match(allText(ui.root), /cannot be approved or repeated here/);
    for (const label of ['Approve', 'Reject', 'Go', 'Lock', 'Submit: Approve']) assert.equal(ui.button(label), undefined, label);
    assert.equal(Boolean(ui.button('Close')), changes.state !== 'closed'); assert.equal(ui.named('decideItem').length, 0);
  }
});

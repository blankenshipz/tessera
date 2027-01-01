import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { test } from 'node:test';
import { MEMORY_CONTEXT_PAGE, MEMORY_CONTEXT_PAGES, MEMORY_PARTS, MEMORY_TEXT as TEXT, memoryRows, memoryState, memoryStatus, mergeMemory, readContextPages,
  summarizeContexts, summarizeMemory } from '../agent-memory-overview.mjs';
import { createAgentsView } from '../agents.mjs';
import { allText, settle, viewFixture } from './view-fixture.mjs';

const SECRET = 'PRIVATE_SENTINEL';
const T1 = '2030-01-01T00:00:00Z'; const T2 = '2030-02-01T00:00:00.123456Z';
const counts = (changes = {}) => ({ total: 0, active: 3, max_active: 2000, near_limit: false, by_kind: { fact: 2, lesson: 1 }, newest_at: null, ...changes });
const reads = (changes = {}) => ({ pinned: counts({ total: 1, newest_at: T1 }), unpinned: counts({ total: 6, newest_at: T2 }), archived: counts({ total: 3 }), ...changes });
const zero = counts({ active: 0, by_kind: {} }); const noMemory = { pinned: zero, unpinned: zero, archived: zero };
const context = (changes = {}) => ({ created_at: T1, classification: 'project', artifact: false, ...changes });
const contexts = (list, more = false) => summarizeContexts({ contexts: list, more });
const some = () => ({ memory: summarizeMemory(reads()), contexts: contexts([context()]) });
const none = () => ({ memory: summarizeMemory(noMemory), contexts: contexts([]) });
const rowOf = (fresh, name) => { const row = memoryRows(mergeMemory(null, { ...some(), ...fresh })).find(entry => entry.name === name); return [row.value, ...row.details].join(' '); };

test('memory is counted by status and kind, with the newest change of either half', () => {
  const found = summarizeMemory(reads());
  assert.deepEqual([found.total, found.active, found.pinned, found.archived, found.closed, found.latest, found.partial], [7, 3, 1, 3, 1, T2, false]);
  const text = rowOf({ memory: found }, 'memory');
  for (const part of [/^3 active/, /at most 2000 active/, /Active by kind: facts 2, lessons 1\./, /Archived or expired: 3\. Superseded or refuted: 1\. Pinned by the owner: 1\./, /Latest change to a record: 2030-02-01/, /not verified results/]) assert.match(text, part);
  assert.doesNotMatch(text, /near one of its limits|may not add up/);
  assert.equal(summarizeMemory(reads({ pinned: counts({ total: 1, newest_at: '2031-01-01T00:00:00Z' }) })).latest, '2031-01-01T00:00:00Z');
  assert.match(rowOf({ memory: summarizeMemory(reads({ unpinned: counts({ total: 6, newest_at: T2, near_limit: true }) })) }, 'memory'), /near one of its limits/);
});

test('memory counts that do not fit together or have no time are marked, and others are a failed read', () => {
  for (const changes of [{ archived: counts({ total: 3, active: 4 }) }, { archived: counts({ total: 9 }) }]) {
    const found = summarizeMemory(reads(changes)); assert.deepEqual([found.changed, found.partial], [true, true]); assert.ok(found.closed >= 0); assert.match(rowOf({ memory: found }, 'memory'), /may not add up/);
  }
  for (const newest_at of [null, 'soon', SECRET, 7]) {
    const found = summarizeMemory(reads({ pinned: counts({ total: 1, newest_at }) })); assert.deepEqual([found.latest, found.partial], [null, true]);
    assert.match(rowOf({ memory: found }, 'memory'), /latest change was not reported/);
  }
  assert.match(rowOf({ memory: summarizeMemory(reads({ unpinned: counts({ total: 6, newest_at: T2, by_kind: { fact: 1, [SECRET]: 2, lesson: 'x' } }) })) }, 'memory'), /by kind: facts 1, other 2\./);
  for (const reply of [null, {}, reads({ pinned: null }), reads({ archived: counts({ total: -1 }) }), reads({ unpinned: counts({ active: '3' }) }), reads({ pinned: counts({ by_kind: null }) })]) assert.throws(() => summarizeMemory(reply), /memory counts/);
});

test('contexts are counted by form and classification, and malformed ones apart', () => {
  const found = contexts([context(), context({ artifact: true, classification: 'public', created_at: T2 })]);
  assert.match(rowOf({ contexts: found }, 'contexts'), /^2 shared Texts: 1\. Files: 1\. Classified public: 1\. Classified project: 1\. Latest shared: 2030-02-01.*withdrawn is not listed/);
  const broken = contexts([context(), null, 7, [], context({ artifact: 'yes' }), context({ classification: SECRET })]);
  assert.deepEqual([broken.total, broken.malformed, broken.partial, broken.latest], [1, 5, true, null]);
  const text = rowOf({ contexts: broken }, 'contexts'); assert.match(text, /^at least 1 shared.*latest one is not known.*5 context record\(s\)/); assert.doesNotMatch(text, new RegExp(SECRET));
  assert.equal(contexts([context({ created_at: null })]).partial, true);
});

/** As the control plane pages: by all records, of which a withdrawn one (null here) is left out. */
const paged = (records, asked = []) => async ({ offset, limit }) => {
  asked.push(offset); const end = offset + limit;
  return { contexts: records.slice(offset, end).filter(Boolean), next_offset: end < records.length ? end : null };
};
const many = (length, item = context()) => Array.from({ length }, () => item);

test('only the control plane says where the contexts end, whatever a page holds', async () => {
  for (const [records, offsets, total] of [[[], [0], 0], [many(3), [0], 3], [many(40), [0], 40], [many(41), [0, 40], 41], [many(200), [0, 40, 80, 120, 160], 200],
    [[...many(40, null), context({ created_at: T2 })], [0, 40], 1], [[context(), ...many(119, null), context({ created_at: T2 })], [0, 40, 80, 120], 2], [many(40, null), [0], 0]]) {
    const asked = []; const read = await readContextPages(paged(records, asked)); assert.deepEqual(asked, offsets); assert.deepEqual([read.contexts.length, read.more], [total, false]);
    assert.equal(summarizeContexts(read).latest, records.at(-1)?.created_at ?? null);
  }
  const asked = []; const long = await readContextPages(paged(many(201), asked)); assert.deepEqual([asked.length, long.contexts.length, long.more], [MEMORY_CONTEXT_PAGES, 200, true]);
  const text = rowOf({ contexts: summarizeContexts(long) }, 'contexts'); assert.match(text, /^at least 200 shared.*may be more contexts.*latest time is not known/); assert.doesNotMatch(text, /Latest shared/);
  for (const reply of [null, {}, { contexts: {} }]) await assert.rejects(readContextPages(async () => reply), /shared contexts/);
});

test('an older control plane that does not say where the list ends never gives a complete count', async () => {
  for (const [sizes, offsets] of [[[0], [0]], [[1, MEMORY_CONTEXT_PAGE, 0], [0, 40, 80]], [[1, 1, 1, 1, 1], [0, 40, 80, 120, 160]]]) {
    const asked = []; const read = await readContextPages(async ({ offset }) => { asked.push(offset); return { contexts: many(sizes[asked.length - 1]) }; });
    assert.deepEqual(asked, offsets); assert.equal(read.more, true);
    const card = mergeMemory(null, { ...none(), contexts: summarizeContexts(read) }); assert.equal(memoryStatus(card), TEXT.inexact); assert.match(memoryRows(card)[1].value, /^at least \d+ shared$/);
  }
});

test('the card says whether it is complete, empty, inexact, partly old or failed', () => {
  const status = fresh => memoryStatus(mergeMemory(null, fresh));
  assert.equal(status(some()), TEXT.ready); assert.equal(status({}), TEXT.failed); assert.deepEqual(memoryRows(mergeMemory(null, {})), []);
  assert.equal(status(none()), TEXT.empty); assert.deepEqual(memoryRows(mergeMemory(null, none())), []);
  for (const fresh of [{ contexts: contexts([], true) }, { contexts: contexts([null]) }, { memory: summarizeMemory(reads({ archived: counts({ total: 9 }) })) }]) assert.equal(status({ ...none(), ...fresh }), TEXT.inexact);
  const first = mergeMemory(null, { ...some(), contexts: null }); assert.equal(memoryState(first), 'partial');
  assert.equal(memoryStatus(first), 'Could not be read: Shared context stores. Refresh to retry.'); assert.deepEqual(memoryRows(first).map(row => row.warning), [null, TEXT.missing]);
  const next = mergeMemory(first, { contexts: contexts([context()]) }); assert.match(memoryStatus(next), /^Could not be read again: Durable memory records\./); assert.deepEqual(memoryRows(next).map(row => row.warning), [TEXT.old, null]);
  assert.equal(memoryStatus(mergeMemory(next, some())), TEXT.ready);
});

const ok = value => ({ ok: true, value });
const replies = (changes = {}) => ({ hostedAgents: async () => ({ agents: [] }), agentQuestions: async () => ({ questions: [] }), status: async () => ({ id: 'one' }),
  involvement: async () => ok({ project_id: 'p1', configured_level: null, effective_level: 'hands_on', downgrades: [] }), ownerInbox: async () => ok({ items: [], next_cursor: null, sources_unavailable: [] }),
  listProjectMcpGrants: async () => ({ grants: [], next_offset: null }),
  agentMemoryCounts: async (_id, _project, part) => ok(reads()[part]), agentContextFacts: async () => ok({ contexts: [context()], next_offset: null }), ...changes });
const shownIn = ui => [ui.$('agent-memory-status').textContent, allText(ui.$('agent-memory-rows'))].join(' ').trim();
const statusIn = ui => ui.$('agent-memory-status').textContent;
const refusal = status => ({ ok: false, status, code: null, sent: true });

test('the card loads with the agents view from four bounded reads, and clears with it', async () => {
  const ui = viewFixture(createAgentsView, replies()); const loading = ui.view.load(); assert.equal(statusIn(ui), TEXT.reading); await loading;
  assert.equal(statusIn(ui), TEXT.ready); assert.match(shownIn(ui), /3 active.*1 shared/);
  assert.deepEqual(ui.named('agentMemoryCounts'), ['pinned', 'unpinned', 'archived'].map(part => ['agentMemoryCounts', 'one', 'p1', part]));
  assert.deepEqual(ui.named('agentContextFacts'), [['agentContextFacts', 'one', 'p1', { offset: 0, limit: 40 }]]);
  ui.view.clear(); assert.equal(shownIn(ui), '');
  const agent = viewFixture(createAgentsView, replies(), { role: 'agent' }); await agent.view.load(); assert.equal(agent.calls.length, 0); assert.equal(shownIn(agent), '');
  const person = viewFixture(createAgentsView, replies(), { role: 'human', kind: 'human_session', principalId: 'person' }); await person.view.load(); assert.equal(statusIn(person), TEXT.ready);
});

test('an empty project and a first read that fails are told apart', async () => {
  const empty = viewFixture(createAgentsView, replies({ agentMemoryCounts: async () => ok(zero), agentContextFacts: async () => ok({ contexts: [], next_offset: null }) }));
  await empty.view.load(); assert.equal(shownIn(empty), TEXT.empty);
  const down = viewFixture(createAgentsView, replies({ agentMemoryCounts: async () => refusal(503), agentContextFacts: async () => { throw new Error('down'); } }));
  await down.view.load(); assert.equal(shownIn(down), TEXT.failed);
});

test('a timeout or an outage keeps what was read and marks it as old', async () => {
  let fail = null; const ui = viewFixture(createAgentsView, replies({ agentMemoryCounts: async (_id, _project, part) => (fail && part === 'archived' ? refusal(fail) : ok(reads()[part])) })); await ui.view.load();
  for (const status of [408, 429, 500, 502, 503]) {
    fail = status; await ui.view.load();
    assert.match(shownIn(ui), /^Could not be read again: Durable memory records\..*may be out of date.*3 active.*1 shared/, `${status}`);
    fail = null; await ui.view.load(); assert.equal(statusIn(ui), TEXT.ready); assert.doesNotMatch(shownIn(ui), /out of date/);
  }
  const first = viewFixture(createAgentsView, replies({ agentContextFacts: async () => refusal(408) })); await first.view.load();
  assert.match(shownIn(first), /^Could not be read: Shared context stores\. Refresh to retry\..*3 active.*Not known/);
});

test('a refusal of any read clears this card at once and keeps the other card', async () => {
  for (const status of [401, 403, 404]) for (const method of ['agentMemoryCounts', 'agentContextFacts']) {
    let refuse = false; let next_offset = null; const held = []; const release = () => { for (const answer of held.splice(0)) answer(); }; const base = replies({ agentContextFacts: async () => ok({ contexts: [context()], next_offset }) });
    const ui = viewFixture(createAgentsView, { ...base, ...Object.fromEntries(['agentMemoryCounts', 'agentContextFacts'].map(name => [name, async (...args) => {
      if (refuse && name === method) return refusal(status);
      if (refuse) await new Promise(resolve => { held.push(resolve); });
      return base[name](...args);
    }])) });
    await ui.view.load(); assert.equal(statusIn(ui), TEXT.ready); refuse = true; next_offset = 40;
    const loading = ui.view.load(); await settle(); assert.equal(shownIn(ui), TEXT.refused, `${method} ${status}`);
    release(); await settle(); if (method === 'agentMemoryCounts') assert.equal(ui.named('agentContextFacts').length, 2, 'no further page is read');
    release(); await loading; assert.equal(shownIn(ui), TEXT.refused); assert.doesNotMatch(ui.$('autonomy-status').textContent, /refused/);
  }
});

test('a refusal behind an earlier failure of the same part still clears the card', async () => {
  let bad = false; const ui = viewFixture(createAgentsView, replies({ agentMemoryCounts: async (_id, _project, part) => {
    if (!bad) return ok(reads()[part]);
    if (part === 'archived') { await settle(); return refusal(403); }
    return refusal(503);
  } }));
  await ui.view.load(); bad = true; await ui.view.load(); await settle(); assert.equal(shownIn(ui), TEXT.refused);
});

test('a read of an earlier project, or one that a newer read replaced, changes nothing', async () => {
  const waiting = []; let hold = true; const base = replies();
  const ui = viewFixture(createAgentsView, replies({ agentContextFacts: (...args) => (hold ? new Promise(resolve => { waiting.push(resolve); }) : base.agentContextFacts(...args)) }));
  const first = ui.view.load(); await settle(); hold = false; await ui.view.load(); assert.equal(statusIn(ui), TEXT.ready); const shown = shownIn(ui);
  waiting[0](refusal(403)); await first; assert.equal(shownIn(ui), shown);
  for (const change of [{ project: { id: 'p2' } }, { epoch: 2 }, { connectionId: 'two' }]) {
    hold = true; waiting.length = 0; const loading = ui.view.load(); await settle(); const before = ui.named('agentContextFacts').length;
    Object.assign(ui.state, change); ui.view.clear(); waiting[0](ok({ contexts: [context()], next_offset: 40 })); await loading;
    assert.equal(shownIn(ui), ''); assert.equal(ui.named('agentContextFacts').length, before, 'no further page is read');
  }
});

test('a failed Refresh marks both cards as old, and a lost connection reaches the shell', async () => {
  const ui = viewFixture(createAgentsView, replies()); await ui.view.load(); const before = ui.calls.length; ui.view.overviewMarker()();
  assert.equal(ui.calls.length, before); assert.equal(shownIn(ui).split(TEXT.old).length - 1, MEMORY_PARTS.length); assert.match(ui.$('autonomy-status').textContent, /^Could not be read again/);
  const lost = viewFixture(createAgentsView, replies({ agentMemoryCounts: async () => refusal(401), status: async () => null }));
  await assert.rejects(lost.view.load(), /401/); assert.equal(shownIn(lost), TEXT.refused);
});

test('text that a bridge should not have passed on is never shown', async () => {
  const leak = { title: SECRET, body: SECRET, token: SECRET, memory_id: SECRET, content_base64: SECRET };
  const ui = viewFixture(createAgentsView, replies({ agentMemoryCounts: async (_id, _project, part) => ok({ ...reads()[part], ...leak, records: [leak], by_kind: { fact: 2, [SECRET]: 1 } }),
    agentContextFacts: async () => ok({ contexts: [context(leak), { ...leak }, context({ created_at: SECRET, ...leak })], next_offset: null, ...leak }) }));
  await ui.view.load(); assert.match(shownIn(ui), /3 active/); assert.doesNotMatch(shownIn(ui), new RegExp(SECRET));
  const html = readFileSync(new URL('../index.html', import.meta.url), 'utf8'); const place = name => html.indexOf(`id="${name}-heading"`);
  assert.ok(place('autonomy') < place('agent-memory') && place('agent-memory') < place('mcp-approvals'));
  assert.match(html, /It shows only counts and times, never the contents of memory or shared contexts, and no credentials\./);
});

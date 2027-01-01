import { readFileSync } from 'node:fs';
import { describe, expect, it } from 'vitest';
import type { AgentContextFacts } from '../../src/api/types';
import { MEMORY_CONTEXT_PAGE, MEMORY_CONTEXT_PAGES, MEMORY_INTRO, MEMORY_PARTS, MEMORY_READS, MEMORY_TEXT as TEXT, MEMORY_TITLE, memoryRows, memoryState, memoryStatus, memoryView, mergeMemory, readContextPages,
  summarizeContexts, summarizeMemory, type MemoryAnswers, type MemoryPart } from '../../src/features/agents/memory';
import { desktop, hasDesktop } from '../desktop';
import { AGENT, OWNER, PROJECT, signedIn, tick, type Call, type Handler, type Reply } from '../fakes';

const PRIVATE = 'PRIVATE_SENTINEL'; const T1 = '2030-01-01T00:00:00Z'; const T2 = '2030-02-01T00:00:00.123456Z';
const counts = (changes = {}) => ({ total: 0, active: 3, max_active: 2000, near_limit: false, by_kind: { fact: 2, lesson: 1 }, newest_at: null as unknown, ...changes });
const reads = (changes = {}) => ({ pinned: counts({ total: 1, newest_at: T1 }), unpinned: counts({ total: 6, newest_at: T2 }), archived: counts({ total: 3 }), ...changes });
const zero = counts({ active: 0, by_kind: {} }); const noMemory = { pinned: zero, unpinned: zero, archived: zero };
const context = (changes = {}) => ({ created_at: T1, classification: 'project', artifact: false, ...changes });
const contexts = (list: unknown[], more = false) => summarizeContexts({ contexts: list, more });
const some = (): MemoryAnswers => ({ memory: summarizeMemory(reads()), contexts: contexts([context()]) });
const none = (): MemoryAnswers => ({ memory: summarizeMemory(noMemory), contexts: contexts([]) });
const rowOf = (answers: Partial<MemoryAnswers>, name: MemoryPart) => { const row = memoryRows(mergeMemory(null, { ...some(), ...answers })).find(found => found.name === name)!; return [row.value, ...row.details].join(' '); };

describe('memory card rules', () => {
  it('counts memory by status and kind, with the newest change of either half', () => {
    const found = summarizeMemory(reads()); expect(found).toMatchObject({ total: 7, active: 3, pinned: 1, archived: 3, closed: 1, latest: T2, partial: false });
    const text = rowOf({ memory: found }, 'memory'); expect(text).toMatch(/^3 active/);
    for (const part of ['at most 2000 active', 'Active by kind: facts 2, lessons 1.', 'Archived or expired: 3. Superseded or refuted: 1. Pinned by the owner: 1.', `Latest change to a record: ${T2}.`, TEXT.memory]) expect(text).toContain(part);
    expect(rowOf({ memory: summarizeMemory(reads({ archived: counts({ total: 3, near_limit: true }) })) }, 'memory')).toContain(TEXT.near);
  });
  it('marks counts that do not fit together or have no time, and refuses unusable ones', () => {
    for (const archived of [counts({ total: 3, active: 4 }), counts({ total: 9 })]) expect(rowOf({ memory: summarizeMemory(reads({ archived })) }, 'memory')).toContain(TEXT.changed);
    for (const newest_at of [null, 'soon', PRIVATE, 7]) { const text = rowOf({ memory: summarizeMemory(reads({ pinned: counts({ total: 1, newest_at }) })) }, 'memory'); expect(text).toContain('latest change was not reported'); expect(text).not.toContain(PRIVATE); }
    for (const reply of [null, {}, reads({ pinned: null }), reads({ archived: counts({ total: -1 }) }), reads({ unpinned: counts({ by_kind: null }) })]) expect(() => summarizeMemory(reply)).toThrow('memory counts');
  });
  it('counts contexts by form and classification, and malformed ones apart', () => {
    expect(rowOf({ contexts: contexts([context(), context({ artifact: true, classification: 'public', created_at: T2 })]) }, 'contexts')).toMatch(/^2 shared Texts: 1\. Files: 1\. Classified public: 1\. Classified project: 1\. Latest shared: 2030-02-01/);
    const text = rowOf({ contexts: contexts([context(), null, 7, context({ artifact: 'yes' }), context({ classification: PRIVATE })]) }, 'contexts'); expect(text).toMatch(/^at least 1 shared.*4 context record\(s\)/); expect(text).not.toContain(PRIVATE); expect(text).not.toContain('Latest shared');
  });
  it('reads on until the control plane says that the list ended, whatever a page holds', async () => {
    const many = (length: number, item: unknown = context()) => Array.from({ length }, () => item);
    for (const [records, offsets, total] of [[[], [0], 0], [many(40), [0], 40], [many(41), [0, 40], 41], [[...many(40, null), context({ created_at: T2 })], [0, 40], 1], [many(40, null), [0], 0], [many(200), [0, 40, 80, 120, 160], 200], [many(201), [0, 40, 80, 120, 160], 200]] as [unknown[], number[], number][]) {
      const asked: number[] = []; const read = await readContextPages(async ({ offset, limit }) => { asked.push(offset); const end = offset + limit; return { contexts: records.slice(offset, end).filter(Boolean), next_offset: end < records.length ? end : null } as AgentContextFacts; });
      expect(asked).toEqual(offsets); expect(read.contexts).toHaveLength(total); expect(read.more).toBe(records.length > 200);
    }
  });
  it('gives no complete count when an older control plane does not say where the list ends', async () => {
    for (const [sizes, offsets] of [[[0], [0]], [[1, MEMORY_CONTEXT_PAGE, 0], [0, 40, 80]], [[1, 1, 1, 1, 1], [0, 40, 80, 120, 160]]] as const) {
      const asked: number[] = []; const read = await readContextPages(async ({ offset }) => { asked.push(offset); return { contexts: Array.from({ length: sizes[asked.length - 1]! }, () => context()) } as AgentContextFacts; });
      expect(asked).toEqual(offsets); const text = rowOf({ contexts: summarizeContexts(read) }, 'contexts'); expect(text).toMatch(/^at least \d+ shared/); expect(text).toContain(TEXT.more); expect(text).not.toContain('Latest shared');
    }
  });
  it('states that it shows only counts and times', () => { expect(MEMORY_INTRO).toContain('only counts and times, never the contents of memory or shared contexts'); });
});

describe.skipIf(!hasDesktop)('parity with the desktop memory card', () => {
  it('uses the same words and bounds', async () => {
    const theirs = await desktop('agent-memory-overview.mjs');
    expect(TEXT).toEqual(theirs.MEMORY_TEXT); expect([MEMORY_PARTS, MEMORY_READS, MEMORY_CONTEXT_PAGE, MEMORY_CONTEXT_PAGES]).toEqual([theirs.MEMORY_PARTS, theirs.MEMORY_READS, theirs.MEMORY_CONTEXT_PAGE, theirs.MEMORY_CONTEXT_PAGES]);
    const html = readFileSync(new URL('../../../desktop/index.html', import.meta.url), 'utf8'); expect(html).toContain(`>${MEMORY_TITLE.replace('&', '&amp;')}</h2><p class="muted">${MEMORY_INTRO}</p>`);
  });
  it('shows the same summaries, rows and status', async () => {
    const theirs = await desktop('agent-memory-overview.mjs'); const answers: MemoryAnswers[] = [none(), some(), { ...some(), memory: null }, { ...some(), contexts: null }, { memory: null, contexts: null }];
    const kinds = { working: 1, run_summary: 1, handoff: 1, fact: 1, lesson: 1, anti_pattern: 1, preference: 1, hypothesis: 1, decision: 1, other: 3, constructor: 'x' };
    for (const replies of [noMemory, reads({ unpinned: counts({ total: 20, active: 12, by_kind: kinds, newest_at: T2, max_active: null }) }), reads({ archived: counts({ total: 9, near_limit: true }) }), reads({ pinned: counts({ total: 1, newest_at: 'soon' }) })]) {
      const found = summarizeMemory(replies); expect(found).toEqual(theirs.summarizeMemory(replies)); answers.push({ ...some(), memory: found }, { ...none(), memory: found });
    }
    for (const list of [[], [context()], [context({ created_at: null })], [context({ created_at: T2, artifact: true, classification: 'public' }), context()], [null, [], context({ artifact: 1 }), context({ classification: 'constructor' })]]) for (const more of [false, true]) {
      const found = contexts(list, more); expect(found).toEqual(theirs.summarizeContexts({ contexts: list, more })); answers.push({ ...some(), contexts: found }, { ...none(), contexts: found });
    }
    for (const fresh of answers) for (const before of [null, mergeMemory(null, some())]) {
      const mine = mergeMemory(before, fresh); const other = theirs.mergeMemory(before, fresh); expect(mine).toEqual(other);
      expect(memoryState(mine)).toBe(theirs.memoryState(other)); expect(memoryStatus(mine)).toBe(theirs.memoryStatus(other)); expect(memoryRows(mine)).toEqual(theirs.memoryRows(other));
    }
  });
});

const RECORDS = 'GET /projects/proj1/memory-records'; const SHARED = 'GET /projects/proj1/agent-contexts'; const PATHS = [RECORDS, SHARED];
/** As the control plane answers: with everything that this card must drop. */
const list = (call: Call, active = 3): Reply => {
  const record = { project_id: 'proj1', memory_id: PRIVATE, title: PRIVATE, body: PRIVATE }; const quota = { active_records: active, max_records: 2000, by_kind: { fact: { active_records: active } } };
  const [total, records] = call.path.includes('pinned=true') ? [1, [{ ...record, updated_at: T1 }]] : call.path.includes('pinned=false') ? [active + 3, [{ ...record, updated_at: T2 }]] : [3, []];
  return { json: { total, quota, quota_warning: false, records } };
};
const shared = (length = 1, next: number | null = null): Reply => ({ json: { next_offset: next, contexts: Array.from({ length }, () => ({ project_id: 'proj1', context_id: PRIVATE, text: PRIVATE, classification: 'project', created_at: T1 })) } });
const good = (): Record<string, Handler> => ({ [RECORDS]: call => list(call), [SHARED]: () => shared() });
const start = (routes: Record<string, Reply | Handler> = {}, identity?: Record<string, unknown>) => signedIn({ routes: { ...good(), ...routes }, ...(identity ? { identity } : {}) });
type App = Awaited<ReturnType<typeof start>>['app'];
const load = (app: App, signal?: AbortSignal) => app.agents.memory.load(signal);
const state = (app: App) => app.agents.memory.state.get();
const view = (app: App) => memoryView(state(app));
const values = (app: App) => view(app).rows.map(row => row.value);
const silent: Handler = () => new Promise<Reply>(() => {});
function deferred() { let resolve!: (reply: Reply) => void; const reply = new Promise<Reply>(done => { resolve = done; }); return { handler: () => reply, resolve }; }
const interrupted = async (app: App) => { const background = new AbortController(); const work = load(app, background.signal); await tick(60); background.abort(); await work; };

describe('memory card reads', () => {
  it.each([['the owner', OWNER], ['an enrolled person', undefined]])('composes two existing lists for %s and keeps no private text', async (_name, identity) => {
    const { app, net } = await start({}, identity); net.calls.length = 0; expect(view(app)).toEqual({ status: TEXT.reading, rows: [] }); await load(app);
    expect(net.calls.map(call => `${call.method} ${call.path}`).sort()).toEqual([`${RECORDS}?pinned=true&limit=1`, `${RECORDS}?pinned=false&limit=1`, `${RECORDS}?status=archived&limit=1&offset=${Number.MAX_SAFE_INTEGER}`, `${SHARED}?offset=0&limit=40`].sort());
    expect(view(app).status).toBe(TEXT.ready); expect(values(app)).toEqual(['3 active', '1 shared']); expect(JSON.stringify(state(app))).not.toContain(PRIVATE);
  });
  it('reads nothing for an agent credential', async () => { const { app, net } = await start({}, AGENT); net.calls.length = 0; await load(app); expect(net.calls).toHaveLength(0); expect(app.agents.memory.allowed()).toBe(false); });
  it('says when a project is empty, and when nothing could be read', async () => {
    const empty = await start({ [RECORDS]: { json: { total: 0, quota: { active_records: 0, max_records: 2000, by_kind: {} }, records: [] } }, [SHARED]: { json: { contexts: [], next_offset: null } } }); await load(empty.app); expect(view(empty.app)).toEqual({ status: TEXT.empty, rows: [] });
    const down = await start({ [RECORDS]: { status: 503 }, [SHARED]: { json: {} } }); await load(down.app); expect(view(down.app)).toEqual({ status: TEXT.failed, rows: [] });
  });
  it('stops at five pages, and then says at least and claims no latest time', async () => {
    const { app, net } = await start({ [SHARED]: call => shared(2, Number(new URLSearchParams(call.path.split('?')[1]).get('offset')) + 40) }); await load(app); expect(net.sent(SHARED)).toHaveLength(MEMORY_CONTEXT_PAGES);
    expect(view(app).status).toBe(TEXT.inexact); expect(values(app)[1]).toBe('at least 10 shared'); const text = view(app).rows[1]!.details.join(' '); expect(text).toContain(TEXT.more); expect(text).not.toContain('Latest shared');
  });
  it('finds a context behind a page of withdrawn files, and never calls an unknown end empty', async () => {
    const { app, net } = await start({ [SHARED]: call => (call.path.includes('offset=0&') ? shared(0, 40) : shared(1)) }); await load(app); expect(net.sent(SHARED)).toHaveLength(2); expect(view(app).status).toBe(TEXT.ready); expect(values(app)[1]).toBe('1 shared');
    const none = { json: { total: 0, quota: { active_records: 0, by_kind: {} }, records: [] } };
    for (const next of [{}, { next_offset: PRIVATE }, { next_offset: 0 }]) { const older = await start({ [RECORDS]: none, [SHARED]: { json: { contexts: [], ...next } } }); await load(older.app); expect(older.net.sent(SHARED)).toHaveLength(1); expect(view(older.app).status).toBe(TEXT.inexact); expect(values(older.app)[1]).toBe('at least 0 shared'); }
  });
  it.each([408, 429, 500, 503])('keeps the last values, marked as old, after a %i', async status => {
    const { app, net } = await start(); await load(app); net.routes[RECORDS] = call => (call.path.includes('archived') ? { status } : list(call, 9)); await load(app);
    expect(view(app).status).toContain('Could not be read again: Durable memory records.'); expect(values(app)).toEqual(['3 active', '1 shared']); expect(view(app).rows.map(row => row.warning)).toEqual([TEXT.old, null]);
    for (const path of PATHS) net.routes[path] = { status }; await load(app); expect(view(app).rows.map(row => row.warning)).toEqual([TEXT.old, TEXT.old]);
    Object.assign(net.routes, good()); await load(app); expect(view(app).status).toBe(TEXT.ready);
  });
  it('names a part that was never read', async () => { const { app } = await start({ [SHARED]: { status: 408 } }); await load(app); expect(view(app).rows[1]).toMatchObject({ value: 'Not known', warning: TEXT.missing }); expect(view(app).status).toBe('Could not be read: Shared context stores. Refresh to retry.'); });
  it.each(PATHS.flatMap(path => [403, 404].map((status): [string, number] => [path, status])))('clears the whole card at once when %s is refused with %i, and reads no further page', async (path, status) => {
    const { app, net } = await start(); await load(app); const slow = deferred(); const other = path === RECORDS ? SHARED : RECORDS; net.routes[path] = { status }; net.routes[other] = slow.handler; const before = net.sent(SHARED).length;
    const work = load(app); await tick(60); expect(view(app)).toEqual({ status: TEXT.refused, rows: [] }); slow.resolve(shared(1, 40)); await work; expect(view(app)).toEqual({ status: TEXT.refused, rows: [] }); expect(net.sent(SHARED)).toHaveLength(before + 1);
  });
  it('lets a refusal behind an earlier failure of the same part clear the card', async () => {
    const { app, net } = await start(); await load(app); const slow = deferred(); net.routes[RECORDS] = call => (call.path.includes('archived') ? slow.handler() : { status: 503 }); const work = load(app); await tick(60); slow.resolve({ status: 403 }); await work; expect(view(app)).toEqual({ status: TEXT.refused, rows: [] });
  });
  it('drops everything when the session ends with a 401', async () => { const { app, net } = await start(); await load(app); net.routes[RECORDS] = { status: 401 }; await load(app); expect(view(app).rows).toEqual([]); expect(app.session.status()).toBeNull(); });
  it('applies nothing of a cancelled read, neither new values nor a failure', async () => {
    for (const routes of [{ [RECORDS]: silent }, { [SHARED]: silent }, { [RECORDS]: silent, [SHARED]: silent }, { [RECORDS]: (call: Call) => list(call, 9), [SHARED]: silent }, { [RECORDS]: { status: 503 }, [SHARED]: silent },
      { [RECORDS]: (call: Call) => (call.path.includes('archived') ? silent(call) : { status: 503 }) }, { [SHARED]: (call: Call) => (call.path.includes('offset=0&') ? shared(5, 40) : silent(call)) }]) {
      const { app, net } = await start(); await load(app); const before = state(app); Object.assign(net.routes, routes); await interrupted(app); expect(state(app)).toBe(before); Object.assign(net.routes, good()); await load(app); expect(view(app).status).toBe(TEXT.ready);
    }
    const first = await start({ [SHARED]: silent }); await interrupted(first.app); expect(view(first.app)).toEqual({ status: TEXT.reading, rows: [] });
  });
  it('still clears the card for a refusal that arrived before the cancel', async () => { const { app, net } = await start(); await load(app); net.routes[RECORDS] = { status: 403 }; net.routes[SHARED] = silent; await interrupted(app); expect(view(app).status).toBe(TEXT.refused); });
  it('ignores answers for the project that was left, and reads no further page of it', async () => {
    const slow = deferred(); const { app, net } = await start(); await load(app); net.routes[SHARED] = slow.handler; const work = load(app); await tick(60); const before = net.sent(SHARED).length;
    app.workspace.select({ id: 'proj2', name: 'Other' }); expect(view(app)).toEqual({ status: TEXT.reading, rows: [] }); slow.resolve({ status: 403 }); await work; expect(view(app)).toEqual({ status: TEXT.reading, rows: [] }); expect(net.sent(SHARED)).toHaveLength(before); app.workspace.select(PROJECT); expect(view(app).rows).toEqual([]);
  });
  it('ignores an older answer that arrives after a newer one', async () => {
    const slow = deferred(); const { app, net } = await start({ [SHARED]: slow.handler }); const first = load(app); await tick(60); Object.assign(net.routes, good()); await load(app); const before = state(app); slow.resolve({ status: 403 }); await first; expect(state(app)).toBe(before);
  });
  it('marks the card as read earlier after the screen closed, until a full read confirms it', async () => {
    const { app, net } = await start(); await load(app); app.agents.memory.leave(); expect(view(app).status).toBe(TEXT.refreshing); expect(view(app).rows).toHaveLength(2); net.routes[SHARED] = silent; await interrupted(app); expect(view(app).status).toBe(TEXT.refreshing);
    Object.assign(net.routes, good()); await load(app); expect(view(app).status).toBe(TEXT.ready);
  });
});

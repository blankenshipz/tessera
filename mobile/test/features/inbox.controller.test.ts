import { describe, expect, it } from 'vitest';
import { ApiError, statusKind } from '../../src/core/errors';
import { createInboxController, type InboxData } from '../../src/features/inbox/controller';
import { STALE_MS, type InboxItem, type InboxPage, type Involvement } from '../../src/features/inbox/model';
import { AGENT, digest, signedIn, tick } from '../fakes';

const item = (changes: Partial<InboxItem> = {}): InboxItem => ({ item_id: 'campaign_approval:c1', kind: 'campaign_approval', project_id: 'proj1', subject_digest: digest('d'), revision: 3, title: 'Approve campaign', cost_cents: 500, state: 'open', allowed_actions: ['approve', 'cancel', 'steer'], agent: 'chem', ...changes });
const page = (items: InboxItem[], changes: Partial<InboxPage> = {}): InboxPage => ({ items, next_cursor: null, counts: { total: items.length, overdue: 0 }, sources_unavailable: [], ...changes });
const level = (changes: Partial<Involvement> = {}): Involvement => ({ project_id: 'proj1', configured_level: null, effective_level: 'hands_on', scopes: [], downgrades: [], ...changes });
const lost = () => new ApiError('unknown_outcome', 'lost'); const refused = () => new ApiError('conflict', 'Control request failed (409).', { status: 409 });
const YES = { confirmed: true };
/** `server.items` is what the server lists. Every call is recorded with its arguments. */
async function setup(items: InboxItem[], methods: Partial<InboxData> = {}, identity?: Record<string, unknown>) {
  const made = await signedIn(identity ? { identity } : {}); const server = { items }; const calls: [string, ...unknown[]][] = [];
  const base: InboxData = { loadInbox: async () => page(server.items), decideItem: async (id, body) => ({ item_id: id, action: body.action, settled: body.action !== 'steer' }), acknowledgeItem: async () => ({}), snoozeItem: async () => ({}), loadInvolvement: async () => level(), setInvolvement: async () => ({}), ...methods };
  const data = Object.fromEntries(Object.entries(base).map(([name, method]) => [name, (...args: unknown[]) => { calls.push([name, ...args]); return (method as (...values: unknown[]) => unknown)(...args); }])) as unknown as InboxData;
  const inbox = createInboxController(made.app.workspace, data, made.clock.now);
  return { ...made, inbox, server, calls, named: (name: string) => calls.filter(call => call[0] === name), said: () => made.app.workspace.notice.get()?.text };
}

describe('inbox controller', () => {
  it('asks nothing for a non-human identity', async () => { const { inbox, calls } = await setup([item()], {}, AGENT); for (const work of [() => inbox.load(), () => inbox.loadList(), () => inbox.loadLevel(), () => inbox.decide(item(), 'approve', YES), () => inbox.acknowledge(item()), () => inbox.setLevel({ level: 'hands_on', reason: 'x' })]) await expect(work()).rejects.toThrow('person only'); expect(calls).toEqual([]); });
  it('sends the reviewed digest and revision once confirmed', async () => {
    const { inbox, named, server, said } = await setup([item()]); await inbox.load(); await expect(inbox.decide(item(), 'approve')).rejects.toThrow('Confirm the displayed cost'); await expect(inbox.decide(item(), 'reject', YES)).rejects.toThrow('changed'); expect(named('decideItem')).toEqual([]); expect(inbox.attempts.get().size).toBe(0);
    server.items = []; expect(await inbox.decide(item(), 'approve', YES)).toBe(true); expect(named('decideItem').map(call => call.slice(1, 3))).toEqual([['campaign_approval:c1', { action: 'approve', subject_digest: digest('d'), expected_revision: 3 }]]); expect(said()).toBe('Approve: recorded.'); expect(inbox.list.get().items).toEqual([]);
  });
  it.each([{ everywhere: true }, { includeSnoozed: true }])('keeps the count of the project correct while the list shows %j', async change => {
    const other = item({ item_id: 'campaign_approval:c2' }); const mine = { total: 2 };
    const { inbox, app, named } = await setup([], { loadInbox: async (project, query) => (project && !query.includeSnoozed ? page([], { counts: { total: mine.total, overdue: 0 } }) : page([item(), other], { counts: { total: 9, overdue: 0 } })) });
    app.workspace.select({ id: 'proj1' }); await inbox.setFilter(change); expect(inbox.count.get()?.total).toBe(2); expect(inbox.list.get()).toMatchObject({ total: 9 });
    mine.total = 1; await inbox.decide(item(), 'approve', YES); expect(inbox.count.get()?.total).toBe(1);
    mine.total = 0; await inbox.snooze(other, 1); expect(inbox.count.get()?.total).toBe(0); expect(inbox.list.get()).toMatchObject({ total: 9, error: null });
    expect(named('loadInbox').filter(call => (call[2] as { limit: number }).limit === 1)).toHaveLength(3);
  });
  it('decides nothing while offline or held', async () => {
    const { inbox, app, net, named } = await setup([item()]); await inbox.load(); net.routes['GET /me'] = { status: 503 }; net.routes['GET /projects'] = { status: 503 }; await app.projects.projects.refresh().catch(() => {}); expect(app.session.online()).toBe(false);
    expect(inbox.blocked.list()).toContain('offline'); await expect(inbox.decide(item(), 'approve', YES)).rejects.toThrow('offline'); await expect(inbox.setLevel({ level: 'hands_on', reason: 'x' })).rejects.toThrow('offline'); await expect(inbox.acknowledge(item())).rejects.toThrow('offline'); expect(named('decideItem')).toEqual([]);
  });
  it('decides nothing from a list that is too old, failed to refresh or was never read', async () => {
    let fail = false; const { inbox, clock, named } = await setup([item()], { loadInbox: async () => { if (fail) throw new ApiError('network', 'down'); return page([item()]); } }); await expect(inbox.decide(item(), 'approve', YES)).rejects.toThrow('Refresh before');
    await inbox.load(); expect(inbox.blocked.list()).toBeNull(); await clock.advance(STALE_MS); await expect(inbox.decide(item(), 'approve', YES)).rejects.toThrow('too long ago');
    await inbox.loadList(); fail = true; await expect(inbox.loadList()).rejects.toThrow('down'); expect(inbox.list.get().items).toHaveLength(1); await expect(inbox.decide(item(), 'approve', YES)).rejects.toThrow('refresh failed'); expect(named('decideItem')).toEqual([]);
  });
  it('refuses an item that changed since it was reviewed', async () => { const { inbox, server, named } = await setup([item()]); await inbox.load(); for (const change of [{ revision: 4 }, { subject_digest: digest('e') }, { cost_cents: 900 }, { allowed_actions: ['cancel'] }]) { server.items = [item(change)]; await inbox.loadList(); await expect(inbox.decide(item(), 'approve', YES)).rejects.toThrow('changed'); } expect(named('decideItem')).toEqual([]); });
  it('reports a lost answer as unknown and blocks the item until it was read again', async () => {
    let fail = true; let readable = false; const { inbox, named, said } = await setup([item()], { decideItem: async (id, body) => { if (fail) throw lost(); return { item_id: id, action: body.action, settled: true }; }, loadInbox: async (_project, query) => { if (query.kind && !readable) throw new ApiError('network', 'down'); return page([item()]); } });
    await inbox.loadList(); await expect(inbox.decide(item(), 'approve', YES)).rejects.toThrow(/Outcome unknown.*could not be read again/); expect(inbox.attempts.get().get(item().item_id)).toMatchObject({ phase: 'unresolved', refused: false });
    await inbox.loadList(); await expect(inbox.decide(item(), 'cancel', YES)).rejects.toThrow('Read this item again'); expect(named('decideItem')).toHaveLength(1);
    readable = true; await inbox.resolve(item().item_id); expect(said()).toMatch(/Outcome unknown.*still waits.*same request/); expect(inbox.attempts.get().size).toBe(0); expect(named('loadInbox').at(-1)!.slice(1)).toEqual([null, { kind: 'campaign_approval', includeSnoozed: true, cursor: null, limit: 200 }]);
    fail = false; await inbox.decide(item(), 'approve', YES); const sent = named('decideItem'); expect(sent[1]).toEqual(sent[0]);
  });
  it('blocks an item across a project change while its decision is under way', async () => {
    let reject!: (error: unknown) => void; const { inbox, app, server } = await setup([item()], { decideItem: () => new Promise((_resolve, no) => { reject = no; }) }); await inbox.load(); const sending = inbox.decide(item(), 'approve', YES); const outcome = expect(sending).rejects.toThrow(/Outcome unknown.*no longer waits/); await tick();
    app.workspace.select({ id: 'proj2' }); await inbox.loadList(); await expect(inbox.decide(item(), 'approve', YES)).rejects.toThrow('Read this item again'); server.items = []; reject(lost()); await outcome; expect(inbox.list.get().items).toEqual([]);
  });
  it('takes an answer about another item as unknown', async () => { const { inbox } = await setup([item()], { decideItem: async () => ({}) }); await inbox.load(); await expect(inbox.decide(item(), 'approve', YES)).rejects.toThrow('Outcome unknown'); });
  it('tells a refusal from an unknown outcome', async () => { const { inbox, server } = await setup([item()], { decideItem: async () => { server.items = [item({ revision: 4 })]; throw refused(); } }); await inbox.load(); await expect(inbox.decide(item(), 'approve', YES)).rejects.toThrow(/refused; nothing was decided/); expect(inbox.list.get().items[0]!.revision).toBe(4); });
  it('sends a repeated steer as a new message', async () => { const { inbox, named, said } = await setup([item()]); await inbox.load(); await inbox.decide(item(), 'steer', { message: 'go' }); await inbox.decide(item(), 'steer', { message: 'go' }); expect(new Set(named('decideItem').map(call => call[3])).size).toBe(2); expect(said()).toContain('nothing was approved'); expect(inbox.list.get().items).toHaveLength(1); });
  it('pages without duplicates, keeps the pages on a refresh and names missing sources', async () => {
    const second = item({ item_id: 'campaign_approval:c2' }); const { inbox, named } = await setup([], { loadInbox: async (_project, query) => (query.cursor ? page([item(), second], { sources_unavailable: [{ source: 'gates' }] }) : page([item()], { next_cursor: 'n' })) });
    await inbox.loadList(); await inbox.more(); expect(inbox.list.get()).toMatchObject({ next: null, unavailable: ['gates'] }); expect(inbox.list.get().items).toHaveLength(2); await inbox.loadList(); expect(inbox.list.get().items).toHaveLength(2); await inbox.setFilter({ everywhere: true }); expect(named('loadInbox').at(-1)![1]).toBeNull();
  });
  it.each([401, 403, 404])('clears the items and their counts when a read is refused with %i', async status => {
    let fail = false; const { inbox } = await setup([], { loadInbox: async (_project, query) => { if (fail) throw new ApiError(statusKind(status), 'no', { status }); return page([item()], { next_cursor: query.cursor ? null : 'n' }); } });
    for (const read of [() => inbox.loadList(), () => inbox.more()]) {
      fail = false; await inbox.loadList(); expect(inbox.count.get()?.total).toBe(1); fail = true; await expect(read()).rejects.toThrow('no');
      expect(inbox.list.get()).toMatchObject({ items: [], next: null, total: null, overdue: null, readAt: null, loading: false, error: expect.stringContaining('was refused, so what was shown is cleared') }); expect(inbox.count.get()).toBeNull();
      await expect(inbox.decide(item(), 'approve', YES)).rejects.toThrow('Refresh before');
    }
    fail = false; await inbox.loadList(); expect(inbox.list.get()).toMatchObject({ error: null }); expect(inbox.blocked.list()).toBeNull();
  });
  it.each([408, 503, null])('keeps the items undecidable when a read fails with %j', async status => {
    let fail = false; const { inbox } = await setup([], { loadInbox: async () => { if (fail) throw status === null ? new ApiError('network', 'no') : new ApiError(statusKind(status), 'no', { status }); return page([item()]); } });
    await inbox.loadList(); fail = true; await expect(inbox.loadList()).rejects.toThrow('no'); expect(inbox.list.get()).toMatchObject({ items: [item()], error: 'no' }); expect(inbox.blocked.list()).toContain('refresh failed');
  });
  it('changes nothing when a read is cancelled, as in the background', async () => {
    let cancel = false; const { inbox } = await setup([], { loadInbox: async () => { if (cancel) throw new ApiError('stale', 'cancelled'); return page([item()]); } });
    await inbox.loadList(); inbox.show('open'); const before = inbox.list.get(); cancel = true; await inbox.loadList().catch(() => {}); expect(inbox.list.get()).toEqual(before); expect(inbox.shown.get()).toBe('open'); expect(inbox.blocked.list()).toBeNull(); expect(inbox.count.get()?.total).toBe(1);
  });
  it('ignores a refusal that answers for a project left meanwhile', async () => {
    let reject!: (error: unknown) => void; let hold = false; const { inbox, app } = await setup([], { loadInbox: () => (hold ? new Promise((_resolve, no) => { reject = no; }) : Promise.resolve(page([item()]))) });
    hold = true; const old = inbox.loadList(); await tick(); app.workspace.select({ id: 'proj2' }); hold = false; await inbox.loadList(); reject(new ApiError('forbidden', 'no', { status: 403 })); await old; expect(inbox.list.get()).toMatchObject({ items: [item()], error: null });
  });
  it('keeps an unknown outcome when the list is refused', async () => {
    let refuse = false; const { inbox } = await setup([], { decideItem: async () => { refuse = true; throw lost(); }, loadInbox: async () => { if (refuse) throw new ApiError('forbidden', 'no', { status: 403 }); return page([item()]); } });
    await inbox.loadList(); await expect(inbox.decide(item(), 'approve', YES)).rejects.toThrow('Outcome unknown'); await inbox.loadList().catch(() => {}); expect(inbox.list.get().items).toEqual([]); expect(inbox.attempts.get().has(item().item_id)).toBe(true);
  });
  it.each([401, 403, 404, 408, 503])('after a read-back answered with %i keeps only what may still be seen, and the unknown outcome', async status => {
    let fail = false; const no = () => new ApiError(statusKind(status), 'no', { status }); const other = item({ item_id: 'campaign_approval:c2' });
    const { inbox } = await setup([], { decideItem: async () => { fail = true; throw lost(); }, loadInbox: async () => { if (fail) throw no(); return page([item(), other]); } });
    await inbox.loadList(); await expect(inbox.decide(item(), 'approve', YES)).rejects.toThrow(/Outcome unknown.*could not be read again/); expect(inbox.attempts.get().get(item().item_id)).toMatchObject({ phase: 'unresolved' });
    if (status < 405) { expect(inbox.list.get()).toMatchObject({ items: [], total: null, readAt: null, loading: false, error: expect.stringContaining('was refused, so what was shown is cleared') }); expect(inbox.count.get()).toBeNull(); await expect(inbox.decide(other, 'approve', YES)).rejects.toThrow('Refresh before'); }
    else { expect(inbox.list.get()).toMatchObject({ items: [item(), other], error: null }); expect(inbox.count.get()?.total).toBe(2); }
    fail = false; await inbox.resolve(item().item_id); await inbox.loadList(); expect(inbox.attempts.get().size).toBe(0); expect(inbox.list.get().items).toHaveLength(2);
  });
  it('lets no older list read bring the items back after a refused read-back', async () => {
    let release!: () => void; let hold = false; let status = 503; const { inbox } = await setup([], { decideItem: async () => { throw lost(); }, loadInbox: async (_project, query) => { if (query.kind) throw new ApiError(statusKind(status), 'no', { status }); if (hold) await new Promise<void>(done => { release = done; }); return page([item()]); } });
    await inbox.loadList(); await expect(inbox.decide(item(), 'approve', YES)).rejects.toThrow('Outcome unknown'); hold = true; const old = inbox.loadList(); await tick(); status = 403; await expect(inbox.resolve(item().item_id)).rejects.toThrow('could not be read again'); release(); await old;
    expect(inbox.list.get()).toMatchObject({ items: [], loading: false }); expect(inbox.count.get()).toBeNull();
  });
  it.each([[[]], [[item({ state: 'snoozed' })]]])('corrects the totals once an item is settled or snoozed on a read-back', async back => {
    const other = item({ item_id: 'campaign_approval:c2' }); const { inbox } = await setup([], { decideItem: async () => { throw lost(); }, loadInbox: async (_project, query) => (query.kind ? page(back) : page([item({ overdue: true }), other], { next_cursor: 'n', counts: { total: 3, overdue: 1 } })) });
    await inbox.loadList(); await expect(inbox.decide(item(), 'approve', YES)).rejects.toThrow('Outcome unknown'); expect(inbox.list.get()).toMatchObject({ items: [other], total: 2, overdue: 0, includesSnoozed: false });
  });
  it.each([[lost, false], [lost, true], [refused, false]])('reports an item read back as snoozed as snoozed (%#)', async (failure, includeSnoozed) => {
    const { inbox, said } = await setup([], { decideItem: async () => { throw failure(); }, loadInbox: async (_project, query) => page([item(query.kind ? { state: 'snoozed' } : {})]) });
    await inbox.setFilter({ includeSnoozed }); await expect(inbox.decide(item(), 'approve', YES)).rejects.toThrow('snoozed and still undecided');
    expect(said()).not.toContain('still waits'); expect(said()!.includes('Turn on “Include snoozed items”')).toBe(!includeSnoozed);
  });
  it('keeps the loaded items until a list with snoozed items was read', async () => {
    const more = item({ item_id: 'campaign_approval:c2' }); const snoozed = item({ item_id: 'campaign_approval:c0', state: 'snoozed' }); let fail = false;
    const { inbox, named } = await setup([], { loadInbox: async (_project, query) => { if (fail) throw new ApiError('network', 'down'); const all = query.includeSnoozed ? [snoozed, item(), more] : [item(), more]; const at = Number(query.cursor ?? 0); return page(all.slice(at, at + 1), { next_cursor: at + 1 < all.length ? String(at + 1) : null }); } });
    await inbox.loadList(); fail = true; await expect(inbox.setFilter({ includeSnoozed: true })).rejects.toThrow('down'); expect(inbox.list.get()).toMatchObject({ items: [item()], includesSnoozed: false, error: 'down' }); expect(inbox.blocked.list()).toContain('refresh failed');
    fail = false; await inbox.more(); expect(named('loadInbox').at(-1)![2]).toMatchObject({ includeSnoozed: false, cursor: '1' }); expect(inbox.list.get().items).toEqual([item(), more]);
    await inbox.loadList(); expect(inbox.list.get()).toMatchObject({ items: [snoozed, item(), more], includesSnoozed: true, error: null });
    await inbox.setFilter({ includeSnoozed: false }); expect(inbox.list.get()).toMatchObject({ items: [item(), more], includesSnoozed: false });
  });
  it('filters without a request, keeps the filter on a refresh and drops every choice with the project', async () => {
    const { inbox, app, calls, named } = await setup([item()]); app.workspace.select({ id: 'proj1' }); await inbox.setFilter({ includeSnoozed: true, everywhere: true }); expect(inbox.list.get().includesSnoozed).toBe(true); const before = calls.length; inbox.show('snoozed'); expect(calls).toHaveLength(before);
    await inbox.loadList(); expect(inbox.shown.get()).toBe('snoozed'); app.workspace.select({ id: 'proj2' }); expect(inbox.shown.get()).toBe('all'); expect(inbox.filter.get()).toEqual({ everywhere: false, includeSnoozed: false });
    await inbox.loadList(); expect(named('loadInbox').at(-1)!.slice(1, 3)).toEqual(['proj2', { kind: null, includeSnoozed: false, cursor: null, limit: 50 }]); expect(inbox.list.get().includesSnoozed).toBe(false);
  });
  it('notices items that the last page did not list', async () => { const { inbox } = await setup([], { loadInbox: async () => page([item()], { counts: { total: 2, overdue: 0 } }) }); await inbox.loadList(); expect(inbox.list.get()).toMatchObject({ next: null, missed: true }); });
  it('marks an item without deciding it', async () => { const { inbox, named, clock, said } = await setup([item()]); await inbox.load(); await inbox.acknowledge(item()); await inbox.snooze(item(), 4); expect(named('snoozeItem')[0]![2]).toEqual({ snoozed_until: new Date(clock.now() + 4 * 3600000).toISOString() }); expect(said()).toContain('Nothing was decided'); expect(named('decideItem')).toEqual([]); });
  it('sets the level of the scope that was read', async () => {
    const { inbox, named } = await setup([], { loadInvolvement: async () => level({ scopes: [{ scope_kind: 'agent', scope_id: 'chem', level: 'hands_on', revision: 2 }] }) }); await inbox.loadLevel({ kind: 'agent', id: ' chem ' }); expect(named('loadInvolvement')[0]!.slice(1, 3)).toEqual(['proj1', { campaignId: null, agent: 'chem' }]); await expect(inbox.setLevel({ level: 'autonomous', reason: 'x' })).rejects.toThrow('without you');
    expect(await inbox.setLevel({ level: 'autonomous', reason: 'x', confirmed: true })).toBe(true); expect(named('setInvolvement').map(call => call.slice(1, 3))).toEqual([['proj1', { level: 'autonomous', reason: 'x', scope_kind: 'agent', scope_id: 'chem', expected_revision: 2 }]]);
  });
  it('blocks the level after a lost change until it was read again', async () => {
    let fail = false; const { inbox } = await setup([], { loadInvolvement: async () => { if (fail) throw new ApiError('network', 'down'); return level(); }, setInvolvement: async () => { fail = true; throw lost(); } }); await inbox.loadLevel(); const change = { level: 'hands_on', reason: 'x' };
    await expect(inbox.setLevel(change)).rejects.toThrow(/Outcome unknown.*could not be read again/); await expect(inbox.setLevel(change)).rejects.toThrow('Refresh'); fail = false; await inbox.loadLevel(); expect(inbox.blocked.level()).toBeNull();
  });
});

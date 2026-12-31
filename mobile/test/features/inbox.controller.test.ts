import { describe, expect, it } from 'vitest';
import { ApiError } from '../../src/core/errors';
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

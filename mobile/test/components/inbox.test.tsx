import { describe, expect, it } from 'vitest';
import { Root } from '../../App';
import { AGENT, digest, harness, OWNER, PROJECT, type Handler, type Reply } from '../fakes';
import { render } from '../render';

const ALL = 'GET /inbox'; const MINE = 'GET /projects/proj1/inbox'; const LEVEL = 'GET /projects/proj1/involvement'; const SET = 'POST /projects/proj1/involvement';
const DECIDE = 'POST /inbox/campaign_approval%3Ac1/decide'; const CONFIRM = 'I reviewed the cost, digest and effect shown here.'; const RAISE = 'I understand that a higher level lets a signed delegation decide without me.';
const ENTRY = 'Inbox & involvement'; const TAB = 'Inbox';
const item = { item_id: 'campaign_approval:c1', kind: 'campaign_approval', project_id: 'proj1', subject_digest: digest('d'), revision: 3, title: 'Approve campaign', cost_cents: 500, state: 'open', allowed_actions: ['approve', 'reject'] };
const page = (items: unknown[], total = items.length, changes = {}): Reply => ({ json: { items, next_cursor: null, counts: { total, overdue: 0 }, sources_unavailable: [], ...changes } });
const level = (name: string, revision: number): Reply => ({ json: { project_id: 'proj1', configured_level: name, effective_level: name, set_by_scope: null, downgrades: [], delegation: null, scopes: revision ? [{ scope_kind: 'project', scope_id: 'proj1', level: name, revision }] : [] } });
const ROUTES: Record<string, Reply | Handler> = { 'GET /projects': { json: { projects: [PROJECT] } }, 'GET /operator/health': { json: { alerts: [] } }, [ALL]: page([item], 7), [MINE]: page([item], 3), [LEVEL]: level('hands_on', 2) };

async function start({ identity = OWNER as Record<string, unknown>, project = true, routes = {} as Record<string, Reply | Handler> } = {}) {
  const made = harness({ identity, routes: { ...ROUTES, ...routes } }); await made.connect(); if (project) made.app.workspace.select(PROJECT);
  const view = await render(<Root app={made.app} />); return { ...made, view, route: () => { const { tabs, active } = made.app.nav.get(); return tabs[active].at(-1); } };
}
async function open(options: Parameters<typeof start>[0] = {}) { const made = await start(options); await made.view.settle(() => made.app.dispatch({ type: 'switchTab', tab: 'inbox' })); return made; }

describe('the way in', () => {
  it('is a tab with the count of the selected project, read once', async () => {
    const { view, net, route } = await start(); expect(view.has(`${TAB}, 3 waiting`)).toBe(true); expect(net.sent(MINE).map(call => call.path)).toEqual(['/projects/proj1/inbox?include_snoozed=false&limit=1']); expect(net.sent(ALL)).toHaveLength(0);
    await view.press(`${TAB}, 3 waiting`); expect(route()).toEqual({ name: 'inbox' }); expect(view.text()).toContain('Waiting for you'); expect(view.text()).toContain('Involvement level'); expect(view.has('Approve')).toBe(true);
  });
  it('leads from the project workspace too', async () => { const { view, route } = await start(); await view.press('Open project Optics'); await view.press(`${ENTRY}: 3 waiting`); expect(route()).toEqual({ name: 'inbox' }); await view.press('More'); expect(view.has(ENTRY)).toBe(false); });
  it('counts again when the project changes', async () => { const { app, view } = await start({ project: false }); expect(view.has(`${TAB}, 7 waiting`)).toBe(true); await view.settle(() => app.workspace.select(PROJECT)); expect(view.has(`${TAB}, 3 waiting`)).toBe(true); });
  it('counts every project while none is selected, and lists them', async () => {
    const { view, net } = await start({ project: false }); await view.press(`${TAB}, 7 waiting`); expect(net.sent(MINE)).toHaveLength(0); expect(view.text()).toContain('No project is selected'); expect(view.has('Approve')).toBe(true); expect(view.text()).toContain('Select a project to see its involvement level.');
  });
  it('marks a count that may be too low', async () => { const { view } = await start({ routes: { [MINE]: page([item], 3, { sources_unavailable: [{ source: 'gates' }] }) } }); expect(view.has(`${TAB}, 3+ waiting`)).toBe(true); });
  it.each<[string, Reply]>([['at zero', page([])], ['when it cannot be read', { status: 404 }]])('shows no badge and no error %s', async (_name, reply) => {
    const { app, view } = await start({ routes: { [MINE]: reply } }); await view.press('Open project Optics'); expect(view.has(ENTRY)).toBe(true); await view.press('More'); expect(view.has(TAB)).toBe(true); expect(view.text()).not.toContain('waiting'); expect(app.workspace.notice.get()).toBeNull();
  });
  it('does not fail “Retry now” when only the count cannot be read', async () => {
    const { app, view, net } = await start({ routes: { [MINE]: { status: 404 } } }); const before = net.sent(MINE).length;
    await view.settle(() => expect(app.retryNow()).resolves.toBeUndefined()); expect(net.sent(MINE).length).toBe(before + 1); expect(view.has(TAB)).toBe(true);
    net.routes[MINE] = { status: 401 }; await view.settle(() => app.retryNow().catch(() => {})); expect(app.session.status()).toBeNull();
  });
  it('drops the count with the project and the session', async () => { const { app, view } = await start(); await view.press('More'); expect(app.inbox.count.get()).toEqual({ total: 3, incomplete: false }); await view.settle(() => app.session.lock()); expect(app.inbox.count.get()).toBeNull(); });
  it('asks nothing for an agent and says why', async () => {
    const { view, net } = await start({ identity: AGENT }); await view.press('Open project Optics'); await view.press(TAB); expect(view.text()).toContain('available to a person only'); expect(view.has('Refresh inbox')).toBe(false); expect(net.calls.filter(call => /inbox|involvement/.test(call.path))).toEqual([]);
  });
});

describe('the mounted inbox', () => {
  it('sends a decision only once confirmed, and counts again', async () => {
    const { view, net } = await open({ routes: { [DECIDE]: call => { net.routes[MINE] = page([], 2); return { json: { item_id: item.item_id, action: (call.body as { action: string }).action, settled: true } }; } } });
    for (const action of ['Approve', 'Reject']) { await view.press(action); expect(view.button(`Submit: ${action}`).props.disabled).toBe(true); }
    expect(net.sent(DECIDE)).toHaveLength(0); await view.flip(CONFIRM, true); await view.press('Submit: Reject');
    const [sent] = net.sent(DECIDE); expect(sent!.body).toEqual({ action: 'reject', subject_digest: digest('d'), expected_revision: 3 }); expect(sent!.headers['Idempotency-Key']).toMatch(/^[0-9a-f-]{36}$/); expect(view.text()).toContain('Reject: recorded.');
    expect(view.has(`${TAB}, 2 waiting`)).toBe(true);
  });
  it.each<[string, Reply, string]>([['a changed item', { status: 409, json: { code: 'item_changed' } }, 'This item changed since you read it.'], ['a hold or a missing right', { status: 403 }, 'nothing can change while a restored control plane is on hold']])('explains the refusal of %s and stays connected', async (_name, reply, text) => {
    const { app, view } = await open({ routes: { [DECIDE]: reply } }); await view.press('Approve'); await view.flip(CONFIRM, true); await view.press('Submit: Approve'); expect(view.text()).toContain('was refused; nothing was decided.'); expect(view.text()).toContain(text); expect(app.session.canMutate()).toBe(true);
  });
  it('repeats a lost decision under the same key', async () => {
    const { view, net } = await open({ routes: { [DECIDE]: { status: 500 } } }); for (let attempt = 0; attempt < 2; attempt++) { await view.press('Approve'); await view.flip(CONFIRM, true); await view.press('Submit: Approve'); expect(view.text()).toContain('Outcome unknown'); }
    const keys = net.sent(DECIDE).map(call => call.headers['Idempotency-Key']); expect(keys).toHaveLength(2); expect(new Set(keys).size).toBe(1);
  });
  it('raises a level only once confirmed', async () => {
    const { view, net } = await open({ routes: { [SET]: () => { net.routes[LEVEL] = level('autonomous', 3); return { json: {} }; } } }); const choice = view.hosts('Pressable').find(node => /Autonomous/.test(String(node.props.accessibilityLabel)))!;
    await view.press(choice.props.accessibilityLabel); await view.type('Reason', 'Routine work'); expect(view.button('Set this level').props.disabled).toBe(true); expect(net.sent(SET)).toHaveLength(0);
    await view.flip(RAISE, true); await view.press('Set this level'); expect(net.sent(SET).map(call => call.body)).toEqual([{ level: 'autonomous', reason: 'Routine work', scope_kind: 'project', expected_revision: 2 }]); expect(net.sent(SET)[0]!.headers['Idempotency-Key']).toBeTruthy(); expect(view.text()).toContain('Level recorded.');
  });
  it('explains a level that changed meanwhile', async () => { const { view } = await open({ routes: { [SET]: { status: 409 } } }); await view.type('Reason', 'Back to me'); await view.press('Set this level'); expect(view.text()).toContain('The level was not changed. This changed since you read it'); });
  it('changes nothing on a held control plane', async () => { const { view } = await open({ routes: { 'GET /recovery': { json: { recovery_hold: true, state: 'held_restore' } } } }); expect(view.text()).toContain('Changes are unavailable'); expect(view.button('Approve').props.disabled).toBe(true); expect(view.button('Set this level').props.disabled).toBe(true); });
  it('says so while offline and keeps what it read', async () => {
    const { app, net, view } = await open(); net.routes['GET /recovery'] = { status: 503 }; await view.settle(() => app.session.refreshRecovery().catch(() => {})); expect(view.text()).toContain('the control plane is offline'); expect(view.text()).toContain('Approve campaign'); expect(view.button('Approve').props.disabled).toBe(true);
  });
  it('sends a long cursor whole', async () => {
    const cursor = `${'eyJrIjoi'.repeat(40)}==`; const { view, net } = await open({ routes: { [MINE]: call => (call.path.includes('cursor=') ? page([{ ...item, item_id: 'campaign_approval:c2', title: 'Second' }], 2) : page([item], 2, { next_cursor: cursor })) } });
    await view.press('More items'); expect(view.text()).toContain('Second'); expect(new URL(net.sent(MINE).at(-1)!.url).searchParams.get('cursor')).toBe(cursor);
  });
});

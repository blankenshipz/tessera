import { describe, expect, it, vi } from 'vitest';
import { Root } from '../../App';
import { TABS, TITLES, type Route, type RouteName } from '../../src/navigation/routes';
import { MESSAGES } from '../../src/core/errors';
import { HELD_BANNER } from '../../src/session/session';
import { BackHandler, setScheme } from '../stubs/react-native';
import { AGENT, digest, harness, HUMAN, ORIGIN, OWNER, PROJECT, signedIn, type Handler, type Reply } from '../fakes';
import { render } from '../render';

const campaign = { id: 'c1', project_id: 'proj1', status: 'submitted', revision: 2, spec_digest: digest(), spec: { name: 'Sweep', stages: [] } };
const DATA: Record<string, Reply | Handler> = { 'GET /projects': { json: { projects: [PROJECT] } }, 'GET /operator/health': { json: { alerts: [] } }, 'GET /campaigns/c1': { json: campaign }, 'GET /projects/proj1/campaigns': { json: { campaigns: [campaign] } }, 'GET /projects/proj1/agents': { json: { agents: [{ agent: 'scout' }] } }, 'GET /projects/proj1/agent-questions': { json: { questions: [] } },
  'GET /projects/proj1/approval-delegations': { json: { approval_delegations: [] } } };
async function shell(options: Parameters<typeof harness>[0] = {}) { const made = await signedIn({ ...options, routes: { ...DATA, ...options.routes } }); const view = await render(<Root app={made.app} />); return { ...made, view, go: (route: Route) => view.settle(() => made.app.dispatch({ type: 'push', route })) }; }
const open: Route = { name: 'campaign', campaignId: 'c1' };

describe('banners', () => {
  it('shows an outage, disables commands, and recovers on retry', async () => {
    const { app, net, view, go } = await shell(); await go(open); expect(view.button('Review approval').props.disabled).toBe(false);
    net.routes['GET /recovery'] = { status: 503 }; await view.settle(async () => { await expect(app.session.refreshRecovery()).rejects.toThrow(); }); expect(view.text()).toContain('Offline — showing data from'); expect(view.text()).toContain('Sweep'); expect(view.button('Review approval').props.disabled).toBe(true);
    net.routes['GET /recovery'] = { json: { recovery_hold: false, state: 'active' } }; await view.press('Retry now'); expect(view.text()).not.toContain('Offline —'); expect(view.button('Review approval').props.disabled).toBe(false);
  });
  it('says that it is retrying, checking, or still offline, without a separate notice', async () => {
    const unhandled = vi.fn(); process.on('unhandledRejection', unhandled);
    try {
      const { app, net, view } = await shell(); net.routes['GET /recovery'] = net.routes['GET /projects'] = { status: 503 }; await view.settle(() => app.session.refreshRecovery().catch(() => {}));
      const banner = () => view.hosts('View').find(node => node.props.accessibilityRole === 'alert')!; expect(banner().props.accessibilityLiveRegion).toBe('polite');
      expect(view.text()).toContain('Retrying automatically…'); expect(view.text()).not.toContain('Still offline.');
      let answer!: (reply: Reply) => void; net.routes['GET /recovery'] = () => new Promise<Reply>(resolve => { answer = resolve; });
      await view.press('Retry now'); expect(view.text()).toContain('Checking the connection…'); expect(view.text()).not.toContain('Retrying automatically…'); expect(view.button('Retry now').props.accessibilityState).toEqual({ disabled: true, busy: true });
      net.routes['GET /recovery'] = { status: 503 }; await view.settle(() => answer({ status: 503 })); expect(view.text()).toContain('Still offline. Retrying automatically…'); expect(app.workspace.notice.get()).toBeNull(); expect(view.button('Retry now').props.disabled).toBe(false);
      await new Promise(resolve => { setTimeout(resolve, 0); }); expect(unhandled).not.toHaveBeenCalled();
    } finally { process.off('unhandledRejection', unhandled); }
  });
  it('still explains a reply that is not from the control plane', async () => {
    const { app, net, view } = await shell(); net.routes['GET /recovery'] = net.routes['GET /projects'] = { status: 503 }; await view.settle(() => app.session.refreshRecovery().catch(() => {}));
    net.routes['GET /recovery'] = { bytes: new TextEncoder().encode('<html>') }; await view.press('Retry now'); expect(view.text()).toContain('Still offline.'); expect(app.workspace.notice.get()).toEqual({ text: MESSAGES.protocol, error: true });
  });
  it('shows a recovery hold and disables commands', async () => { const { view, go } = await shell({ routes: { 'GET /recovery': { json: { recovery_hold: true, state: 'held_restore' } } } }); await go(open); expect(view.text()).toContain(HELD_BANNER); expect(view.button('Review approval').props.disabled).toBe(true); });
  it('shows a credential problem to the root owner and leads to health', async () => { const { app, view } = await shell({ identity: OWNER, routes: { 'GET /operator/health': { json: { alerts: [], credentials: { items: [{ provider_id: 'p1', state: 'expired' }] } } } } }); expect(view.text()).toContain('Provider credential p1 has expired.'); await view.press('Open operator health'); expect(app.nav.get()).toMatchObject({ active: 'more', tabs: { more: [{ name: 'more' }, { name: 'health' }] } }); });
  it('warns ten minutes before the credential expires', async () => {
    const start = Date.UTC(2030, 0, 1); const { view, clock } = await shell({ identity: { ...HUMAN, expires_at: new Date(start + 20 * 60000).toISOString() } }); expect(view.text()).not.toContain('expires in');
    await view.settle(() => clock.advance(10 * 60000)); expect(view.text()).toContain('This credential expires in 10 minutes.');
    // One minute at a time, so React renders between timers as it does on a device.
    for (let minute = 0; minute < 10; minute++) await view.settle(() => clock.advance(60000));
    expect(view.text()).toContain('This credential has expired.');
  });
});
describe('navigation', () => {
  it('walks from a project to a decision', async () => { const { app, view } = await shell(); await view.press('Campaigns'); await view.settle(() => app.dispatch({ type: 'push', route: open })); await view.press('Review approval'); expect(view.text()).toContain('Approve campaign'); expect(view.has('Approve this exact spec')).toBe(true); });
  it('reaches operator health and server administration under More without a project', async () => {
    const { app, net, view } = await shell({ routes: { 'GET /modules': { json: { modules: [{ module_id: 'demo.module', installed: true, enabled: false }], pending_proposals: [] } }, 'GET /experiment-definitions': { json: { experiments: [{ id: 'plan1', title: 'First plan', type: 'plan', state: 'locked' }] } } } });
    await view.settle(() => app.workspace.select(null)); await view.press('More'); await view.press('Operator health'); expect(view.text()).toContain(TITLES.health); await view.press('More');
    await view.press('Administration'); expect(view.text()).toContain('kept for each project'); expect(view.has('Read audit events')).toBe(false); expect(net.calls.filter(call => call.path.startsWith('/admin/'))).toEqual([]);
    await view.press('Research modules'); expect(view.text()).toContain('demo.module'); await view.settle(() => app.dispatch({ type: 'pop' })); await view.press('Plans and gates'); expect(view.text()).toContain('First plan');
    await view.settle(() => app.dispatch({ type: 'pop' })); await view.press('Choose a project'); expect(app.nav.get().active).toBe('workspace');
  });
  it('names a withheld module config as visible to the owner only', async () => {
    const withheld = { module_id: 'tessera.trading', config: {}, config_withheld: true };
    const { view } = await shell({ routes: { 'GET /modules': { json: { modules: [{ module_id: 'tessera.trading', installed: true, enabled: true, state: withheld }], pending_proposals: [{ ...withheld, action: 'configure' }] } } } });
    await view.press('More'); await view.press('Administration'); await view.press('Research modules'); expect(view.text()).toContain('Pending: configure tessera.trading');
    expect(view.text().split('visible to the owner only')).toHaveLength(2); await view.press('Module record'); await view.press('state (2)');
    expect(view.text().split('visible to the owner only')).toHaveLength(3); expect(view.text()).not.toContain('config_withheld');
  });
  it('returns to the connections when the session ends', async () => { const { app, view, go } = await shell(); await go(open); await view.settle(() => app.session.lock('Locked.')); expect(view.text()).toContain('Tessera connections'); expect(view.text()).toContain('Locked.'); expect(view.text()).not.toContain('Sweep'); expect(view.has('Campaigns')).toBe(false); });
  it('uses the Android back button until the root', async () => { const { app, view, go } = await shell(); await go(open); await view.settle(() => { expect(BackHandler.press()).toBe(true); }); expect(app.nav.get().tabs.workspace).toHaveLength(1); expect(BackHandler.press()).toBe(false); await view.unmount(); });
  it('starts at the stored connections without a session', async () => { const made = harness(); await made.connect(); made.app.session.lock(); const view = await render(<Root app={made.app} />); expect(view.text()).toContain(ORIGIN); expect(view.has('Unlock')).toBe(true); });
  it('opens even when storage cannot be read', async () => { const made = harness(); made.kv.get = async () => { throw new Error('disk'); }; const view = await render(<Root app={made.app} />); expect(view.text()).toContain('No connection yet'); });
  it('renders in dark mode', async () => { setScheme('dark'); try { const { view } = await shell(); expect(view.hosts('View')[0]!.props.style.backgroundColor).toBe('#19171e'); } finally { setScheme('light'); } });
});

const id = { profileId: 'x', experimentId: 'e1', campaignId: 'c1', manifestId: 'm1', artifactId: 'a1', taskId: 't1', studyId: 's1', threadId: 'h1', operationId: '0'.repeat(32), grantId: 'g1', label: 'w1', delegationId: 'd1', agent: 'scout', securityId: `sm_${'0'.repeat(16)}`, connectorId: 'conn_1' };
describe.each([['person', HUMAN], ['root owner', OWNER], ['agent', AGENT]])('every screen for a %s', (_name, identity) => {
  it.each(Object.keys(TITLES) as RouteName[])('%s renders with nothing available and sends no command', async name => {
    const errors = vi.spyOn(console, 'error').mockImplementation(() => {}); const { net, view, go, app } = await shell({ identity, routes: Object.fromEntries(Object.keys(DATA).filter(key => key !== 'GET /projects').map(key => [key, { status: 404 }])) });
    await go({ name, ...id } as Route); expect(view.text()).toContain(TITLES[name]); expect(view.text()).not.toContain('stopped because'); expect(app.session.status()).not.toBeNull(); expect(net.calls.every(call => call.method === 'GET')).toBe(true);
    if (identity.kind !== 'local_owner') expect(net.sent('GET /operator/health')).toHaveLength(0); if (identity.role !== 'human') expect(net.calls.filter(call => /\/agents|agent-questions/.test(call.path))).toEqual([]);
    if (identity !== OWNER) expect(net.calls.filter(call => /\/mcp-connectors|\/mcp-calls/.test(call.path))).toEqual([]); if (identity === AGENT) expect(net.calls.filter(call => /mcp|agent-tool-approvals/.test(call.path))).toEqual([]);
    expect(errors.mock.calls.filter(([text]) => !/react-test-renderer is deprecated/.test(String(text)))).toEqual([]); errors.mockRestore(); await view.unmount();
  });
});
it('has a tab for each root', async () => { const { view } = await shell(); for (const tab of TABS) expect(view.has(tab.title)).toBe(true); });

import { describe, expect, it } from 'vitest';
import { Root } from '../../App';
import { harness, type Handler, type Reply } from '../fakes';
import { render } from '../render';

const SUMMARY = 'GET /trading/summary'; const STATUS = 'GET /trading/data/secmaster/status'; const SEASONS = 'GET /trading/inspect/tournament/seasons';
const summary = { mode: 'paper', live_execution: { status: 'disabled' }, generated_at: '2030-01-01T00:00:00Z', issues: [{ severity: 'info', code: 'kill_switch_not_configured', subject: 'kill_switch' }],
  packages: [{ name: 'tessera-trading', state: 'installed', version: '1.2.3' }, { name: 'tessera-trading-stress', state: 'not_installed', version: null }], plugins: [],
  vendor_data: { config: 'configured', sources: [{ connector_id: 'vendor-a', configured: true, problem: null, freshness: { state: 'ok', newest_manifest_at: '2029-12-31T00:00:00Z', age_days: 1.5 } }] },
  posture: { execution: 'paper_only', plan: 'locked' }, kill_switch: { state: 'engaged', detail: 'Paper actions are stopped.' } };
const CLI = 'Check one with `tessera trading summary --operator-config PATH`.';
const bare = { ...summary, health: 'ok', vendor_data: { config: 'not_configured', sources: [] }, posture: { execution: 'paper_only', plan: 'none' }, kill_switch: { state: 'not_configured', detail: CLI },
  issues: [['data_not_configured', 'vendor_data'], ['plan_none', 'posture'], ['kill_switch_not_configured', 'kill_switch']].map(([code, subject]) => ({ severity: 'info', code, subject })) };
const page = (offset: number, total = 30) => ({ total, limit: 25, offset, next_offset: offset + 25 < total ? offset + 25 : null });
const MODULES = 'GET /modules'; const modules = (state = {}) => ({ json: { modules: [{ module_id: 'tessera.trading', installed: true, enabled: true, active: true, ...state }] } });
const ROUTES: Record<string, Reply | Handler> = {
  [MODULES]: modules(),
  'GET /projects': { json: { projects: [] } }, [SUMMARY]: { json: summary }, [STATUS]: { json: { cursor: 1 } },
  'GET /trading/preview': ({ path }) => { const query = new URL(path, 'https://x.example').searchParams; const scenario = query.get('scenario')!; const offset = Number(query.get('offset'));
    return { json: { state: 'ok', note: 'Dry run.', scenarios: ['baseline', 'tight_limits'], page: page(offset), items: [{ symbol: `SYN${offset}`, target_weight: 0.1 }],
      report: { scenario, summary: `About ${scenario}`, risk: { names_held: 14 }, turnover_cost: { last_cost: 0.1 }, constraints: [], readiness: { reason: 'Never enters a season.', checks: [] }, orders_placed: 0 } } }; },
  [SEASONS]: { json: { state: 'ok', page: page(0, 1), items: [{ season_id: 'spring', state: 'ok' }] } },
  [`${SEASONS}/spring`]: { json: { state: 'ok', page: page(0, 1), report: { season_id: 'spring' }, items: [{ contestant: 'ridge', rank: 1 }] } },
};
/** More > Trading, signed in with no project selected. */
async function open(routes: Record<string, Reply | Handler> = {}) {
  const made = harness({ routes: { ...ROUTES, ...routes } }); await made.connect(); const view = await render(<Root app={made.app} />);
  await view.press('More'); await view.press('Trading'); expect(made.app.workspace.project.get()).toBeNull(); return { ...made, view };
}

describe('Where Trading is listed', () => {
  const start = async (routes: Record<string, Reply | Handler>) => { const made = harness({ routes: { ...ROUTES, ...routes } }); await made.connect(); return { ...made, view: await render(<Root app={made.app} />) }; };
  it('is listed once, under More and not in a project', async () => {
    const { view } = await start({ 'GET /projects': { json: { projects: [{ id: 'proj1', name: 'Optics' }] } } });
    await view.press('Open project Optics'); expect(view.has('Experiments')).toBe(true); expect(view.has('Trading')).toBe(false);
    await view.press('More'); expect(view.hosts('Pressable').filter(node => node.props.accessibilityLabel === 'Trading')).toHaveLength(1);
  });
  it.each<[string, Reply]>([['disabled', modules({ enabled: false })], ['not installed', modules({ installed: false })], ['absent', { json: { modules: [] } }]])('is hidden when the module is %s', async (_name, reply) => {
    const { view } = await start({ [MODULES]: reply }); await view.press('More'); expect(view.has('Settings')).toBe(true); expect(view.has('Trading')).toBe(false);
  });
  it.each<[string, Reply, boolean]>([['answers', { json: summary }, true], ['says disabled', { status: 409, json: { code: 'trading_module_disabled' } }, false], ['is refused too', { status: 403 }, false]])('survives a refused module list when the summary %s', async (_name, reply, listed) => {
    const { app, view } = await start({ [MODULES]: { status: 403 }, [SUMMARY]: reply }); await view.press('More');
    expect(view.has('Trading')).toBe(listed); expect(app.workspace.notice.get()).toBeNull(); expect(app.session.status()).not.toBeNull();
  });
  it('keeps the last answer when a later check fails, and forgets it with the session', async () => {
    const { app, net, view } = await start({}); await view.press('More'); net.routes[MODULES] = { status: 500 }; net.routes[SUMMARY] = { status: 500 };
    await app.trading.checkOffered(); expect(app.trading.offered.get()).toBe(true); app.session.lock(); expect(app.trading.offered.get()).toBe(false);
  });
});

describe('More > Trading without a project', () => {
  it('shows the posture, kill switch, packages and vendor freshness', async () => {
    const { view, net } = await open(); expect(view.text()).not.toContain('1.2.3'); await view.press('Installed packages (1 of 2)'); const text = view.text();
    for (const part of ['Research only', 'Paper only', 'No broker connection', 'cannot place live orders', 'Ready', 'Engaged', 'Paper actions are stopped.', 'no live orders to stop', 'tessera-trading', '1.2.3', 'Not installed: tessera-trading-stress.', 'vendor-a', '1.5', '1 of 2 Trading packages']) expect(text).toContain(part);
    for (const title of ['Dry-run preview', 'Inspection and diagnostics', 'Security master and proposals', 'Universe and securities', 'Vendor archive status']) expect(view.has(title)).toBe(true);
    expect(net.calls.every(call => call.method === 'GET')).toBe(true); expect(net.sent('GET /trading/data/historicaldata/archive-status')).toHaveLength(0);
  });
  it('shows a setup to finish, and one explanation for every market data view', async () => {
    const { view, net } = await open({ [SUMMARY]: { json: bare }, [STATUS]: { status: 409, json: { code: 'data_not_configured' } } }); const text = view.text();
    for (const part of ['Setup needed', 'data-only mode', 'Done · Trading module: Enabled', 'To do · Market data: Not set up yet', 'To do · Trading plan: None (data-only mode)', 'Data only, without a Trading plan', '3 notes', 'decisions that wait for you are made in the inbox']) expect(text).toContain(part);
    for (const word of ['Ready', 'No warnings', 'operator', 'tessera trading', 'data_not_configured', 'only reads Trading']) expect(text).not.toContain(word);
    expect(text.split('\nMarket data is not set up yet\n')).toHaveLength(2);
    for (const title of ['Dry-run preview', 'Inspection and diagnostics']) expect(view.has(title)).toBe(true);
    for (const title of ['Security master and proposals', 'Universe and securities', 'Vendor archive status', 'Audit', 'Review queue']) expect(view.has(title)).toBe(false);
    net.routes[SUMMARY] = { json: summary }; net.routes[STATUS] = { json: { cursor: 1 } }; await view.press('Check again');
    expect(view.text()).toContain('Ready'); expect(view.has('Security master and proposals')).toBe(true); expect(view.has('Audit')).toBe(true);
  });
  it('needs a locked plan as well as market data to be ready', async () => { const { view } = await open({ [SUMMARY]: { json: { ...summary, posture: bare.posture } } }); expect(view.text()).toContain('Setup needed'); expect(view.text()).not.toContain('Ready'); expect(view.has('Vendor archive status')).toBe(true); });
  it('explains missing market data without a summary, and shows no code', async () => { const { view } = await open({ [SUMMARY]: { status: 404 }, [STATUS]: { status: 409, json: { code: 'data_not_configured' } } }); expect(view.text()).toContain('Market data is not set up yet'); expect(view.text()).not.toContain('data_not_configured'); expect(view.has('Vendor archive status')).toBe(false); });
  it('leads from the proposals to the inbox', async () => { const { app, view } = await open({ 'GET /trading/data/secmaster/proposals': { json: { proposals: [] } } }); await view.press('Security master and proposals'); expect(app.workspace.isHuman()).toBe(true); await view.press('Open the inbox'); expect(view.text()).toContain('Waiting for you'); });
  it.each<[string, Reply, string]>([['not installed', { status: 404 }, 'not installed on this instance'], ['disabled', { status: 409, json: { code: 'trading_module_disabled' } }, 'installed but not enabled'], ['forbidden', { status: 403 }, 'does not have permission']])('explains %s without an error', async (_name, reply, text) => {
    const { app, view, net } = await open({ [SUMMARY]: reply, [STATUS]: reply }); expect(view.text()).toContain(text); expect(view.text()).toContain('Paper only'); expect(view.has('Dry-run preview')).toBe(false); expect(view.has('Try again')).toBe(false); expect(app.workspace.notice.get()).toBeNull(); expect(app.session.status()).not.toBeNull();
    net.routes[SUMMARY] = { json: summary }; await view.press('Check again'); expect(view.has('Dry-run preview')).toBe(true);
  });
  it('still offers the other views when only the data status answers', async () => { const { view } = await open({ [SUMMARY]: { status: 404 } }); expect(view.text()).toContain('does not provide a Trading summary'); expect(view.has('Dry-run preview')).toBe(true); });
  it('shows one refusal once, where it was asked for', async () => {
    const { view } = await open(); await view.press('Audit'); const alerts = view.hosts('View').filter(node => node.props.accessibilityRole === 'alert'); expect(alerts.length).toBeGreaterThan(0);
    expect(view.hosts('Pressable').filter(node => node.props.accessibilityLabel === 'Try again')).toHaveLength(1);
  });
});

describe('Trading screens', () => {
  it('previews a chosen scenario page by page', async () => {
    const { view, net } = await open(); await view.press('Dry-run preview'); expect(view.text()).toContain('About baseline'); expect(view.has('Scenario: Price shock')).toBe(false); expect(view.button('Previous page: Target weights by name').props.disabled).toBe(true);
    await view.press('Scenario: Tight limits'); expect(view.text()).toContain('About tight_limits'); expect(view.text()).not.toContain('About baseline');
    await view.press('Next page: Target weights by name'); expect(view.text()).toContain('SYN25'); expect(view.text()).toContain('Showing 26–30 of 30'); expect(view.button('Next page: Target weights by name').props.disabled).toBe(true);
    expect(net.sent('GET /trading/preview').map(call => call.path)).toEqual(['baseline&offset=0', 'tight_limits&offset=0', 'tight_limits&offset=25'].map(query => `/trading/preview?scenario=${query}&limit=25`));
  });
  it('loads inspection views only when asked, and keeps a refusal to its own view', async () => {
    const { view, net } = await open(); await view.press('Inspection and diagnostics'); expect(net.calls.filter(call => call.path.includes('/inspect/'))).toHaveLength(0);
    await view.press('Load Stress'); expect(view.text()).toContain('package that serves this view is not installed');
    await view.press('Load Paper seasons'); await view.press('Show rankings: spring'); expect(view.text()).toContain('Season spring'); expect(view.text()).toContain('ridge'); expect(net.sent(`${SEASONS}/spring`)).toHaveLength(1);
  });
});

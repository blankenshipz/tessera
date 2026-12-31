import { describe, expect, it } from 'vitest';
import { Root } from '../../App';
import { harness, type Handler, type Reply } from '../fakes';
import { render } from '../render';

const SUMMARY = 'GET /trading/summary'; const STATUS = 'GET /trading/data/secmaster/status'; const SEASONS = 'GET /trading/inspect/tournament/seasons';
const summary = { mode: 'paper', live_execution: { status: 'disabled' }, generated_at: '2030-01-01T00:00:00Z', issues: [{ severity: 'info', code: 'kill_switch_not_configured', subject: 'kill_switch' }],
  packages: [{ name: 'tessera-trading', state: 'installed', version: '1.2.3' }, { name: 'tessera-trading-stress', state: 'not_installed', version: null }], plugins: [],
  vendor_data: { config: 'configured', sources: [{ connector_id: 'vendor-a', problem: null, freshness: { state: 'ok', newest_manifest_at: '2029-12-31T00:00:00Z', age_days: 1.5 } }] },
  posture: { execution: 'paper_only', plan: 'locked' }, kill_switch: { state: 'engaged', detail: 'Paper actions are stopped.' } };
const page = (offset: number, total = 30) => ({ total, limit: 25, offset, next_offset: offset + 25 < total ? offset + 25 : null });
const ROUTES: Record<string, Reply | Handler> = {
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

describe('More > Trading without a project', () => {
  it('shows the posture, kill switch, packages and vendor freshness', async () => {
    const { view, net } = await open(); const text = view.text();
    for (const part of ['Research only', 'Paper only', 'No broker connection', 'cannot place live orders', 'Ready', 'Engaged', 'Paper actions are stopped.', 'no live orders to stop', 'tessera-trading', '1.2.3', 'Not installed: tessera-trading-stress.', 'vendor-a', '1.5', '1 of 2 Trading packages']) expect(text).toContain(part);
    for (const title of ['Dry-run preview', 'Inspection and diagnostics', 'Security master and proposals', 'Universe and securities', 'Vendor archive status']) expect(view.has(title)).toBe(true);
    expect(net.calls.every(call => call.method === 'GET')).toBe(true); expect(net.sent('GET /trading/data/historicaldata/archive-status')).toHaveLength(0);
  });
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

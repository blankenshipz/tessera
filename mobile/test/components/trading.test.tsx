import { describe, expect, it } from 'vitest';
import { Root } from '../../App';
import { harness, type Handler, type Reply } from '../fakes';
import { render } from '../render';

const SUMMARY = 'GET /trading/summary'; const STATUS = 'GET /trading/data/secmaster/status'; const SEASONS = 'GET /trading/inspect/tournament/seasons';
const summary = { mode: 'paper', live_execution: { status: 'disabled' }, generated_at: '2030-01-01T00:00:00Z', issues: [{ severity: 'info', code: 'kill_switch_not_configured', subject: 'kill_switch' }],
  packages: [{ name: 'tessera-trading', state: 'installed', version: '1.2.3' }, { name: 'tessera-trading-stress', state: 'not_installed', version: null }], plugins: [],
  vendor_data: { config: 'configured', sources: [{ connector_id: 'vendor-a', configured: true, problem: null, freshness: { state: 'ok', newest_manifest_at: '2029-12-31T00:00:00Z', age_days: 1.5 } }] },
  posture: { execution: 'paper_only', plan: 'locked' }, kill_switch: { state: 'engaged', detail: 'Paper actions are stopped.' } };
const RISK = 'GET /trading/diagnostics/risk-regime'; const unset = { state: 'not_configured', value: null };
const riskRegime = (latest: object) => ({ guardrails: { execution: 'paper_only', live_execution: { status: 'disabled' }, kill_switch: { state: 'engaged' }, drawdown_cap: unset, max_position_weight: { state: 'configured', value: 0.05 },
  max_gross_exposure: { state: 'owner_only', value: null }, max_net_exposure: unset, max_daily_turnover: unset }, walk_forward_plan: { state: 'no_plan' }, latest_paper_run: latest });
const READY = 'GET /trading/diagnostics/promotion-readiness';
const promotion = (latest: object, changes = {}) => ({ live_execution: { status: 'disabled' }, posture: { state: 'data_only', plan: 'none' }, live_approval: { state: 'none' }, promotion: { state: 'blocked', reasons: [{ effect: 'blocks', code: 'data_only', detail: 'Promotion needs a locked Trading plan.' }] }, latest_paper_season: latest, ...changes });
const ACTIVITY = 'GET /trading/diagnostics/paper-activity';
const activity = (latest: object) => ({ mode: 'paper', latest_paper_season: latest });
const LIMITS = 'GET /trading/diagnostics/risk-limits';
const limits = (changes = {}) => ({ live_execution: { status: 'disabled' }, posture: { state: 'data_only', execution: 'paper_only' }, guardrails: riskRegime({}).guardrails, policy: { state: 'owner_only', experiment_id: null, digest: null }, notices: [], ...changes });
const HISTORY = 'GET /trading/diagnostics/policy-history';
const policyHistory = (list = {}, changes = {}) => ({ posture: { state: 'data_only' }, policy: { state: 'owner_only', experiment_id: null, digest: null }, kill_switch: { state: 'not_configured' }, module: { state: 'recorded', enabled: true, revision: 1, module_version: '0.1.0', updated_at: '2030-01-01T00:00:00Z' },
  history: { state: 'none_recorded', plan_changes: 'owner_only', total: 0, truncated: false, changes: [], ...list }, ...changes });
const enabled = { at: '2030-01-01T00:00:00Z', kind: 'module_enable', status: 'approved', actor: 'human', configured_mode: 'data_only' };
const EXPOSURE = 'GET /trading/diagnostics/exposure'; const noLimit = { state: 'owner_only', limit: null, used: null, headroom: null };
const book = (changes = {}) => ({ contestant_id: 'c1', contestant: 'alpha', state: 'recorded', session: '2030-01-02', marked_session: '2030-01-03', unfinished_session: null, price_basis: 'adjusted_tape', synthetic: true, positions_total: 1, positions_without_mark: 0,
  gross_exposure: 6000, net_exposure: 6000, cash: null, equity: null, max_gross: noLimit, max_position_weight: noLimit, truncated: false, positions: [{ symbol: 'ABC', side: 'long', quantity: 4800, mark: 1.25, notional: 6000, cost_basis: null }], record_digest: null, ...changes });
const exposure = (books: object[], season = {}) => ({ mode: 'paper', live_execution: { status: 'disabled' }, posture: { state: 'data_only' }, latest_paper_season: { state: 'ok', season_id: 'spring', last_recorded_at: '2030-01-03T14:00:00Z', unreadable_seasons: 0, truncated: false, contestants_total: books.length, books, ...season } });
const ORDERS = 'GET /trading/diagnostics/order-health'; const orderCounts = { submitted: 3, filled: 3, partially_filled: 0, unfilled: 0, buys: 2, sells: 1, skipped: null, blocked: null, rejected: null };
const entrant = (changes = {}) => ({ contestant_id: 'c1', contestant: 'gamma', state: 'recorded', problem: null, problem_session: null, paper_days: 5, paper_days_truncated: false, days_without_orders: 4, last_session: '2030-01-02', last_fill_session: '2030-01-03', unfinished_session: null, synthetic: true,
  orders: orderCounts, guard_trimmed_days: 1, guard_interventions: null, abandoned_days: 1, abandoned_days_truncated: false, recent_abandoned: [{ session: '2029-12-28', reason: null, reason_truncated: null, record_digest: null }], record_digest: null, ...changes });
const orderHealth = (contestants: object[], season = {}) => ({ mode: 'paper', live_execution: { status: 'disabled' }, posture: { state: 'data_only' }, latest_paper_season: { state: 'ok', season_id: 'spring', last_recorded_at: '2030-01-03T14:00:00Z', unreadable_seasons: 0, truncated: false, contestants_total: contestants.length, contestants_truncated: false, contestants, ...season } });
const PERFORMANCE = 'GET /trading/diagnostics/performance';
const runner = (changes = {}) => ({ contestant_id: 'c1', contestant: 'epsilon', state: 'recorded', problem: null, problem_session: null, paper_days: 7, paper_days_truncated: false, budget_reached: false, last_session: '2030-01-08', marked_session: '2030-01-09', unfinished_session: null, synthetic: true,
  starting_equity: 100000, latest_equity: 104000, cumulative_return_pct: 4, max_drawdown_pct: 25, winning_days: 3, losing_days: 3, flat_days: 1, record_digest: null, ...changes });
const CONTESTANTS = 'GET /trading/diagnostics/contestants'; const liveOff = { state: 'disabled', detail: 'Live promotion is disabled.' };
const gatesHeld = ['primary_comparison', 'coverage', 'scored_sessions', 'drawdown', 'stop_monitors', 'planned_test'].map(gate => ({ gate, state: gate === 'coverage' ? 'failed' : 'passed', detail: `Detail of ${gate}.` }));
const member = (changes = {}) => ({ contestant_id: 'c1', contestant: 'theta', state: 'active', problem: null, problem_session: null, completed_days: 7, abandoned_days: 1, pending_days: 0, missing_days: 0, last_session: '2030-01-08', last_abandoned_session: '2030-01-03', unfinished_session: null, missing_session: null,
  last_entry_session: '2030-01-08', last_entry_at: '2030-01-08T14:00:00Z', days_verified: 8, verification_truncated: false, budget_reached: false, record_digest: null, promotion: { state: 'blocked', reasons: [{ effect: 'blocks', code: 'coverage', detail: 'Detail of coverage.' }], gates: gatesHeld, live_promotion: liveOff }, ...changes });
const paperContestants = (contestants: object[], season = {}) => ({ ...orderHealth(contestants, season), live_approval: { state: 'none' }, promotion: { state: 'blocked', summary: 'No contestant can be promoted. Live promotion is disabled.', reasons: [{ effect: 'blocks', code: 'data_only', detail: 'The module runs data only.' }],
  contestants_eligible: 0, contestants_blocked: contestants.length, contestants_not_determined: 0, live_promotion: liveOff } });
const CLI = 'Check one with `tessera trading summary --operator-config PATH`.';
const bare = { ...summary, health: 'ok', vendor_data: { config: 'not_configured', sources: [] }, posture: { execution: 'paper_only', plan: 'none' }, kill_switch: { state: 'not_configured', detail: CLI },
  issues: [['data_not_configured', 'vendor_data'], ['plan_none', 'posture'], ['kill_switch_not_configured', 'kill_switch']].map(([code, subject]) => ({ severity: 'info', code, subject })) };
const page = (offset: number, total = 30) => ({ total, limit: 25, offset, next_offset: offset + 25 < total ? offset + 25 : null });
const MODULES = 'GET /modules'; const modules = (state = {}) => ({ json: { modules: [{ module_id: 'tessera.trading', installed: true, enabled: true, active: true, ...state }] } });
const ROUTES: Record<string, Reply | Handler> = {
  [MODULES]: modules(),
  'GET /projects': { json: { projects: [] } }, [SUMMARY]: { json: summary }, [STATUS]: { json: { cursor: 1 } }, [RISK]: { json: riskRegime({ state: 'no_paper_runs' }) }, [READY]: { json: promotion({ state: 'no_paper_runs' }) }, [ACTIVITY]: { json: activity({ state: 'no_paper_runs' }) }, [LIMITS]: { json: limits() }, [HISTORY]: { json: policyHistory() }, [EXPOSURE]: { json: exposure([], { state: 'no_paper_runs', contestants_total: null }) }, [ORDERS]: { json: orderHealth([], { state: 'no_paper_runs', contestants_total: null }) }, [PERFORMANCE]: { json: orderHealth([], { state: 'no_paper_runs', contestants_total: null }) }, [CONTESTANTS]: { json: paperContestants([], { state: 'no_paper_runs', contestants_total: null }) },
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

describe('The guardrails card', () => {
  it('shows limits by value or state, and one message without a paper run', async () => {
    const { view } = await open(); const text = view.text();
    for (const part of ['Risk & regime guardrails', '5% of equity', 'Owner only', 'Not configured', 'Not planned', 'No paper run is recorded']) expect(text).toContain(part);
    for (const part of ['Sessions scored', 'Drawdown headroom']) expect(text).not.toContain(part);
  });
  it('shows the coverage and drawdown of a run, and what was not recorded', async () => {
    const { view } = await open({ [RISK]: { json: riskRegime({ state: 'ok', season_id: 'spring', coverage: { scheduled_days: 40, scored_days: 10, scored_share: 0.25, void_days: null }, drawdown: { state: 'recorded', drawdown: 0.03, drawdown_cap: 0.1, headroom: 0.07 } }) } });
    for (const part of ['10 of 40 scheduled (25%)', 'Drawdown headroom\n7%', 'Void sessions\nNot recorded', 'Regimes covered\nNot recorded']) expect(view.text()).toContain(part);
  });
  it('says so when the server does not provide it', async () => {
    const { app, view } = await open({ [RISK]: { status: 404 } }); expect(view.text()).toContain('guardrails are unavailable: this server does not provide them'); expect(view.has('Dry-run preview')).toBe(true); expect(app.workspace.notice.get()).toBeNull();
  });
});

describe('The promotion readiness card', () => {
  it('shows the mode, the exact reasons and one message without a paper run', async () => {
    const { view } = await open(); const text = view.text();
    for (const part of ['Promotion readiness\nBlocked', 'Promotion needs a locked Trading plan.', 'Mode\nData only, without a Trading plan', 'no live approval exists', 'Latest paper season\nNo paper run is recorded']) expect(text).toContain(part);
    expect(text).not.toContain('Eligible'); expect(text.indexOf('Promotion readiness')).toBeGreaterThan(text.indexOf('Risk & regime guardrails'));
  });
  it('shows each contestant with what it fails and what was not recorded', async () => {
    const gates = [{ gate: 'coverage', state: 'failed', detail: '1 of 2 sessions covered.', value: 0.5, required: 0.9 }];
    const { view } = await open({ [READY]: { json: promotion({ state: 'ok', season_id: 'spring', promotable: true, contestants: [{ contestant_id: 'id-1', label: 'alpha', state: 'blocked', gates }] }) } });
    const title = 'alpha: Blocked (failed: coverage; no usable record: primary comparison, scored sessions, drawdown, stop monitors, planned test)';
    await view.press(title); for (const part of ['Coverage\nFailed. 50%, 90% needed. 1 of 2 sessions covered.', 'Drawdown\nNot recorded.']) expect(view.text()).toContain(part);
  });
  it('keeps the card through a transient failure, and says when the server does not provide it', async () => {
    const { app, net, view } = await open(); net.routes[READY] = { status: 503 }; await view.press('Refresh summary');
    expect(view.text()).toContain('The record below may be out of date.'); expect(view.text()).toContain('Promotion needs a locked Trading plan.');
    net.routes[READY] = { status: 404 }; await view.press('Refresh summary'); expect(view.text()).toContain('Promotion readiness is unavailable: this server does not provide it.'); expect(view.text()).not.toContain('Promotion needs a locked');
    expect(view.text()).toContain('Risk & regime guardrails'); expect(app.workspace.notice.get()).toBeNull();
  });
  it('stays on the screen, marked as old, while no Trading route answers, and goes once Trading is disabled', async () => {
    const { net, view } = await open(); const fail = (reply: Reply) => { for (const route of [SUMMARY, STATUS, RISK, READY]) net.routes[route] = reply; };
    fail({ status: 503 }); await view.press('Refresh summary'); expect(view.text()).toContain('The record below may be out of date.'); expect(view.text()).toContain('Promotion needs a locked Trading plan.');
    fail({ status: 409, json: { code: 'trading_module_disabled' } }); await view.press('Check again'); expect(view.text()).not.toContain('Promotion readiness'); expect(view.text()).toContain('Not enabled');
  });
});

describe('The recent paper activity card', () => {
  const season = { state: 'ok', season_id: 'spring', contestants_total: 1, scheduled_days: 3, scored_days: 0, void_days: 0, entries_committed: 1, missed_cutoffs: 0, sessions_total: 1, activity_total: 4,
    sessions: [{ trading_date: '2030-01-01', state: 'not_scored', entries_committed: 1, missed_cutoffs: 0, contestants_scored: 0 }],
    activity: [{ seq: 4, kind: 'entry_committed', detail: 'A paper entry was recorded before the cutoff.', trading_date: '2030-01-01', contestant_id: 'id-1', contestant: 'alpha', recorded_at: '2030-01-01T13:00:00Z' }] };
  it('is below the promotion readiness, with one message and no rows without a paper run', async () => {
    const { view } = await open(); const text = view.text(); const at = text.indexOf('Recent paper activity');
    expect(at).toBeGreaterThan(text.indexOf('Promotion readiness')); expect(at).toBeLessThan(text.indexOf('Refresh summary'));
    expect(text.slice(at)).toContain('No paper run is recorded'); expect(text).not.toContain('Latest records'); expect(text).toContain('not an order or a fill');
  });
  it('shows what was recorded, and stays through a transient failure until a refusal', async () => {
    const { net, view } = await open({ [ACTIVITY]: { json: activity(season) } });
    for (const part of ['Sessions scored\n0 of 3 scheduled', 'Latest records', 'A paper entry was recorded before the cutoff.', 'alpha', 'Latest sessions', 'Not scored', 'Showing the newest 1 of 4 records.']) expect(view.text()).toContain(part);
    net.routes[ACTIVITY] = { status: 408 }; await view.press('Refresh summary'); expect(view.text()).toContain('The record below may be out of date.'); expect(view.text()).toContain('A paper entry was recorded');
    net.routes[ACTIVITY] = { status: 404 }; await view.press('Refresh summary'); expect(view.text()).toContain('Recent paper activity is unavailable: this server does not provide it.'); expect(view.text()).not.toContain('A paper entry was recorded'); expect(view.text()).toContain('Promotion readiness');
  });
  it('stays on the screen while no Trading route answers, and goes once Trading is disabled', async () => {
    const { net, view } = await open({ [ACTIVITY]: { json: activity(season) } }); const fail = (reply: Reply) => { for (const route of [SUMMARY, STATUS, RISK, READY, ACTIVITY]) net.routes[route] = reply; };
    fail({ status: 503 }); await view.press('Refresh summary'); expect(view.text()).toContain('A paper entry was recorded'); expect(view.text()).toContain('The record below may be out of date.');
    fail({ status: 409, json: { code: 'trading_module_disabled' } }); await view.press('Check again'); expect(view.text()).not.toContain('Recent paper activity'); expect(view.text()).toContain('Not enabled');
  });
});

describe('The risk and guardrails card', () => {
  const notices = [{ severity: 'block', code: 'data_only', subject: 'posture', detail: 'The holdout is refused without a Trading plan.' }, { severity: 'info', code: 'kill_switch_not_configured', subject: 'kill_switch', detail: CLI }];
  it('is directly below the paper activity, names each state and says None without a notice', async () => {
    const { view } = await open(); const text = view.text(); const at = text.indexOf('Risk & guardrails'); const card = text.slice(at, text.indexOf('Refresh summary'));
    expect(at).toBeGreaterThan(text.indexOf('Recent paper activity')); expect(text).toContain('Risk & regime guardrails');
    for (const part of ['Mode\nData only, without a Trading plan', 'Execution\nPaper only', 'Live execution\nDisabled', 'Planned gross exposure\nOwner only', 'Locked plan\nOwner only', 'Notices\nNone']) expect(card).toContain(part);
    expect(card).not.toContain('Plan digest');
  });
  it('groups the notices, and stays through a transient failure until a refusal', async () => {
    const { net, view } = await open({ [LIMITS]: { json: limits({ notices }) } }); expect(view.text()).toContain('Blocks\nThe holdout is refused without a Trading plan.\nInformation\nThe kill switch state is not reported here.'); expect(view.text()).not.toContain(CLI);
    net.routes[LIMITS] = { status: 408 }; await view.press('Refresh summary'); expect(view.text()).toContain('The record below may be out of date.'); expect(view.text()).toContain('The holdout is refused');
    net.routes[LIMITS] = { status: 404 }; await view.press('Refresh summary'); expect(view.text()).toContain('Risk & guardrails are unavailable: this server does not provide them.'); expect(view.text()).not.toContain('The holdout is refused'); expect(view.text()).toContain('Recent paper activity');
  });
  it('stays on the screen while no Trading route answers, and goes once Trading is disabled', async () => {
    const { net, view } = await open({ [LIMITS]: { json: limits({ notices }) } }); const fail = (reply: Reply) => { for (const route of [SUMMARY, STATUS, RISK, READY, ACTIVITY, LIMITS]) net.routes[route] = reply; };
    fail({ status: 503 }); await view.press('Refresh summary'); expect(view.text()).toContain('The holdout is refused'); expect(view.text()).toContain('The record below may be out of date.');
    fail({ status: 409, json: { code: 'trading_module_disabled' } }); await view.press('Check again'); expect(view.text()).not.toContain('Risk & guardrails'); expect(view.text()).toContain('Not enabled');
  });
});

describe('The policy and change history card', () => {
  const recorded = { json: policyHistory({ state: 'recorded', total: 30, truncated: true, changes: [enabled] }) };
  it('is directly below the risk and guardrails, and says when nothing is recorded', async () => {
    const { view } = await open(); const text = view.text(); const at = text.indexOf('Policy & change history'); const card = text.slice(at, text.indexOf('Refresh summary'));
    expect(at).toBeGreaterThan(text.indexOf('Risk & guardrails'));
    for (const part of ['Mode\nData only, without a Trading plan', 'Active plan\nShown to the owner only', 'Kill switch\nNot reported here', 'Module\nEnabled', 'Recent changes\nNo module changes are recorded yet.', 'Changes of Trading plans are shown to the owner only.']) expect(card).toContain(part);
    expect(card).not.toContain('Plan digest');
  });
  it('lists each change as one labelled row, with the plan when one is named', async () => {
    const { net, view } = await open({ [HISTORY]: recorded }); const labels = () => view.hosts('View').map(node => node.props.accessibilityLabel);
    expect(labels()).toContain('When: 2030-01-01T00:00:00Z, Change: Enable the module (data only), Status: Approved, By: Human account'); expect(view.text()).toContain('Only the newest 1 of 30 changes are shown.');
    net.routes[HISTORY] = { json: policyHistory({ state: 'recorded', plan_changes: 'included', total: 1, changes: [{ ...enabled, kind: 'plan_lock', status: 'locked', configured_mode: null, experiment_id: 'exp-1', version: 2 }] }) }; await view.press('Refresh summary');
    expect(labels()).toContain('When: 2030-01-01T00:00:00Z, Change: Trading plan version, Status: Locked, By: Human account, Plan: exp-1, version 2');
  });
  it('says when the changes may not or cannot be read', async () => {
    const { net, view } = await open({ [HISTORY]: { json: policyHistory({ state: 'restricted', total: null }, { module: { state: 'restricted' } }) } }); expect(view.text()).toContain('Module\nNot shown to this account'); expect(view.text()).toContain('This account may not read module changes, so none are shown.');
    net.routes[HISTORY] = { json: policyHistory({ state: 'unreadable', total: null }) }; await view.press('Refresh summary'); expect(view.text()).toContain('The stored changes could not be read.');
  });
  it('stays through a transient failure until a refusal', async () => {
    const { net, view } = await open({ [HISTORY]: recorded }); net.routes[HISTORY] = { status: 408 }; await view.press('Refresh summary'); expect(view.text()).toContain('The record below may be out of date.'); expect(view.text()).toContain('Enable the module (data only)');
    net.routes[HISTORY] = { status: 404 }; await view.press('Refresh summary'); expect(view.text()).toContain('Policy & change history is unavailable: this server does not provide it.'); expect(view.text()).not.toContain('Enable the module (data only)'); expect(view.text()).toContain('Risk & guardrails');
  });
  it('stays on the screen while no Trading route answers, and goes once Trading is disabled', async () => {
    const { net, view } = await open({ [HISTORY]: recorded }); const fail = (reply: Reply) => { for (const route of [SUMMARY, STATUS, RISK, READY, ACTIVITY, LIMITS, HISTORY]) net.routes[route] = reply; };
    fail({ status: 503 }); await view.press('Refresh summary'); expect(view.text()).toContain('Enable the module (data only)'); expect(view.text()).toContain('The record below may be out of date.');
    fail({ status: 409, json: { code: 'trading_module_disabled' } }); await view.press('Check again'); expect(view.text()).not.toContain('Policy & change history'); expect(view.text()).toContain('Not enabled');
  });
});

describe('The paper positions and exposure card', () => {
  const recorded = { json: exposure([book()]) }; const TITLE = 'Paper positions & exposure';
  it('is directly below the policy history, is marked as paper and says when nothing is recorded', async () => {
    const { view } = await open(); const text = view.text(); const at = text.indexOf(TITLE); const card = text.slice(at, text.indexOf('Refresh summary')); expect(at).toBeGreaterThan(text.indexOf('Policy & change history'));
    for (const part of ['Paper only', 'never live positions', 'Mode\nData only, without a Trading plan', 'Live execution\nDisabled', 'No paper run is recorded on this instance yet.']) expect(card).toContain(part);
    expect(card).not.toContain('Contestants');
  });
  it('opens a single book with its figures and one labelled row for each position', async () => {
    const { view } = await open({ [EXPOSURE]: recorded }); const text = view.text();
    for (const part of ['alpha: 1 open paper position', 'Gross exposure\n6,000', 'Cash\nUnavailable', 'Max gross exposure\nOwner only', 'The prices of this book are synthetic.']) expect(text).toContain(part);
    expect(view.hosts('View').map(node => node.props.accessibilityLabel)).toContain('Symbol: ABC, Side: Long, Quantity (adjusted-tape units): 4,800, Mark (adjusted tape value): 1.25, Notional: 6,000, Cost basis: Unavailable');
  });
  it('keeps several books closed until asked, and never adds them up', async () => {
    const { view } = await open({ [EXPOSURE]: { json: exposure([book(), book({ contestant_id: 'c2', contestant: 'beta', state: 'no_paper_days' })]) } }); expect(view.text()).not.toContain('Gross exposure\n'); expect(view.text()).not.toContain('12,000');
    await view.press('beta: No paper days'); expect(view.text()).toContain('No completed paper day is recorded for this contestant yet.'); await view.press('alpha: 1 open paper position'); expect(view.text()).toContain('Gross exposure\n6,000');
  });
  it('stays through a transient failure until a refusal', async () => {
    const { net, view } = await open({ [EXPOSURE]: recorded }); net.routes[EXPOSURE] = { status: 408 }; await view.press('Refresh summary'); expect(view.text()).toContain('The record below may be out of date.'); expect(view.text()).toContain('alpha: 1 open paper position');
    net.routes[EXPOSURE] = { status: 404 }; await view.press('Refresh summary'); expect(view.text()).toContain('Paper positions & exposure are unavailable: this server does not provide them.'); expect(view.text()).not.toContain('alpha'); expect(view.text()).toContain('Policy & change history');
  });
  it('stays on the screen while no Trading route answers, and goes once Trading is disabled', async () => {
    const { net, view } = await open({ [EXPOSURE]: recorded }); const fail = (reply: Reply) => { for (const route of [SUMMARY, STATUS, RISK, READY, ACTIVITY, LIMITS, HISTORY, EXPOSURE, ORDERS, PERFORMANCE, CONTESTANTS]) net.routes[route] = reply; };
    fail({ status: 503 }); await view.press('Refresh summary'); expect(view.text()).toContain('alpha: 1 open paper position'); expect(view.text()).toContain('The record below may be out of date.');
    fail({ status: 409, json: { code: 'trading_module_disabled' } }); await view.press('Check again'); expect(view.text()).not.toContain(TITLE); expect(view.text()).toContain('Not enabled');
  });
});

describe('The paper order and execution health card', () => {
  const recorded = { json: orderHealth([entrant()]) }; const TITLE = 'Paper order & execution health';
  it('is directly below the paper positions, is marked as paper and says when nothing is recorded', async () => {
    const { view } = await open(); const text = view.text(); const at = text.indexOf(TITLE); const card = text.slice(at, text.indexOf('Refresh summary')); expect(at).toBeGreaterThan(text.indexOf('Paper positions & exposure'));
    for (const part of ['Paper only', 'never live orders', 'no latency is shown', 'Mode\nData only, without a Trading plan', 'Live execution\nDisabled', 'No paper run is recorded on this instance yet.']) expect(card).toContain(part);
    expect(card).not.toContain('Contestants');
  });
  it('opens a single contestant with every count and its abandoned days', async () => {
    const { view } = await open({ [ORDERS]: recorded }); const text = view.text();
    for (const part of ['gamma: 3 paper orders', 'Submitted\n3', 'Partially filled\n0', 'Skipped\nNot recorded', 'Blocked\nNot recorded', 'Rejected\nNot recorded', 'Guard interventions\nUnavailable', 'The prices of the newest paper day are synthetic.']) expect(text).toContain(part);
    expect(view.hosts('View').map(node => node.props.accessibilityLabel)).toContain('Session: 2029-12-28, Reason: Owner only');
  });
  it('keeps several contestants closed until asked, and never adds them up', async () => {
    const { view } = await open({ [ORDERS]: { json: orderHealth([entrant(), entrant({ contestant_id: 'c2', contestant: 'delta' })]) } }); expect(view.text()).not.toContain('Submitted\n');
    await view.press('delta: 3 paper orders'); expect(view.text()).toContain('Submitted\n3'); expect(view.text()).not.toContain('Submitted\n6');
  });
  it('stays through a transient failure until a refusal', async () => {
    const { net, view } = await open({ [ORDERS]: recorded }); net.routes[ORDERS] = { status: 408 }; await view.press('Refresh summary'); expect(view.text()).toContain('The record below may be out of date.'); expect(view.text()).toContain('gamma: 3 paper orders');
    net.routes[ORDERS] = { status: 404 }; await view.press('Refresh summary'); expect(view.text()).toContain('Paper order & execution health is unavailable: this server does not provide it.'); expect(view.text()).not.toContain('gamma'); expect(view.text()).toContain('Paper positions & exposure');
  });
  it('shows an error in place of an answer whose counts contradict each other', async () => {
    const { view } = await open({ [ORDERS]: { json: orderHealth([entrant({ orders: { ...orderCounts, rejected: 0 } })]) } }); expect(view.text()).toContain('The control plane did not return a matching paper order health record.'); expect(view.text()).not.toContain('gamma');
  });
  it('stays on the screen while no Trading route answers, and goes once Trading is disabled', async () => {
    const { net, view } = await open({ [ORDERS]: recorded }); const fail = (reply: Reply) => { for (const route of [SUMMARY, STATUS, RISK, READY, ACTIVITY, LIMITS, HISTORY, EXPOSURE, ORDERS, PERFORMANCE, CONTESTANTS]) net.routes[route] = reply; };
    fail({ status: 503 }); await view.press('Refresh summary'); expect(view.text()).toContain('gamma: 3 paper orders'); expect(view.text()).toContain('The record below may be out of date.');
    fail({ status: 409, json: { code: 'trading_module_disabled' } }); await view.press('Check again'); expect(view.text()).not.toContain(TITLE); expect(view.text()).toContain('Not enabled');
  });
});

describe('The paper performance and drawdown card', () => {
  const recorded = { json: orderHealth([runner()]) }; const TITLE = 'Paper performance & drawdown';
  it('is directly below the paper order health, is marked as paper and says when nothing is recorded', async () => {
    const { view } = await open(); const text = view.text(); const at = text.indexOf(TITLE); const card = text.slice(at, text.indexOf('Refresh summary')); expect(at).toBeGreaterThan(text.indexOf('Paper order & execution health'));
    for (const part of ['Paper only', 'never live results', 'Amounts are simulated', 'Mode\nData only, without a Trading plan', 'Live execution\nDisabled', 'No paper run is recorded on this instance yet.']) expect(card).toContain(part);
    expect(card).not.toContain('Contestants');
  });
  it('opens a single contestant with every figure, and no digest for another account', async () => {
    const { view } = await open({ [PERFORMANCE]: recorded }); const text = view.text();
    for (const part of ['epsilon: 4% return, 7 paper days', 'Starting equity\n100,000', 'Latest equity\n104,000', 'Cumulative return\n4%', 'Maximum drawdown\n25%', 'Winning days\n3', 'Flat days\n1', 'The prices of the newest paper day are synthetic.']) expect(text).toContain(part);
    expect(text).not.toContain('Newest record digest');
  });
  it('shows no figure for days that were left out', async () => {
    const { view } = await open({ [PERFORMANCE]: { json: orderHealth([runner({ paper_days: 401, paper_days_truncated: true, cumulative_return_pct: null, max_drawdown_pct: null, winning_days: null, losing_days: null, flat_days: null })]) } }); const text = view.text();
    for (const part of ['epsilon: Return not shown, 401 paper days', 'Cumulative return\nNot shown', 'Maximum drawdown\nNot shown', 'Only the newest of 401 paper days was read']) expect(text).toContain(part);
  });
  it('keeps several contestants closed until asked, and never adds them up', async () => {
    const { view } = await open({ [PERFORMANCE]: { json: orderHealth([runner(), runner({ contestant_id: 'c2', contestant: 'zeta' })]) } }); expect(view.text()).not.toContain('Latest equity\n');
    await view.press('zeta: 4% return, 7 paper days'); expect(view.text()).toContain('Latest equity\n104,000'); expect(view.text()).not.toContain('208,000');
  });
  it('stays through a transient failure until a refusal', async () => {
    const { net, view } = await open({ [PERFORMANCE]: recorded }); net.routes[PERFORMANCE] = { status: 408 }; await view.press('Refresh summary'); expect(view.text()).toContain('The record below may be out of date.'); expect(view.text()).toContain('epsilon: 4% return');
    net.routes[PERFORMANCE] = { status: 404 }; await view.press('Refresh summary'); expect(view.text()).toContain('Paper performance & drawdown are unavailable: this server does not provide them.'); expect(view.text()).not.toContain('epsilon'); expect(view.text()).toContain('Paper order & execution health');
  });
  it('shows an error in place of an answer whose figures contradict each other', async () => {
    const { view } = await open({ [PERFORMANCE]: { json: orderHealth([runner({ winning_days: 4 })]) } }); expect(view.text()).toContain('The control plane did not return a matching paper performance record.'); expect(view.text()).not.toContain('epsilon');
  });
  it('stays on the screen while no Trading route answers, and goes once Trading is disabled', async () => {
    const { net, view } = await open({ [PERFORMANCE]: recorded }); const fail = (reply: Reply) => { for (const route of [SUMMARY, STATUS, RISK, READY, ACTIVITY, LIMITS, HISTORY, EXPOSURE, ORDERS, PERFORMANCE, CONTESTANTS]) net.routes[route] = reply; };
    fail({ status: 503 }); await view.press('Refresh summary'); expect(view.text()).toContain('epsilon: 4% return'); expect(view.text()).toContain('The record below may be out of date.');
    fail({ status: 409, json: { code: 'trading_module_disabled' } }); await view.press('Check again'); expect(view.text()).not.toContain(TITLE); expect(view.text()).toContain('Not enabled');
  });
});

describe('The paper contestants and promotion readiness card', () => {
  const recorded = { json: paperContestants([member()]) }; const TITLE = 'Paper contestants & promotion readiness';
  it('is directly below the paper performance, is marked as paper and says when nothing is recorded', async () => {
    const { view } = await open(); const text = view.text(); const at = text.indexOf(TITLE); const card = text.slice(at, text.indexOf('Refresh summary')); expect(at).toBeGreaterThan(text.indexOf('Paper performance & drawdown'));
    for (const part of ['Paper only', 'it approves nothing, and live promotion is disabled', 'Live execution\nDisabled', 'Live promotion\nDisabled', 'Promotion readiness\nBlocked', 'The module runs data only.', 'No paper run is recorded on this instance yet.']) expect(card).toContain(part);
    expect(card).not.toContain('Promotion by contestant');
  });
  it('opens a single contestant with its days, its posture and the reasons, and no digest for another account', async () => {
    const { view } = await open({ [CONTESTANTS]: recorded }); const text = view.text();
    for (const part of ['theta: Active, 7 completed paper days. Promotion: Blocked', 'Completed paper days\n7', 'Missing paper days\n0', 'Ledger entry recorded\n2030-01-08T14:00:00Z', 'Promotion gates passed\n5 of 6', 'Coverage: Detail of coverage.', '1 contestant: 0 eligible on paper record, 1 blocked, 0 not determined']) expect(text).toContain(part);
    expect(text).not.toContain('Newest record digest');
    expect(view.hosts('Pressable').filter(node => /promote|approve|enable|order now/i.test(String(node.props.accessibilityLabel ?? '').replace(/^theta:.*/, '')))).toHaveLength(0);
  });
  it('shows no count for a damaged record', async () => {
    const none = { completed_days: null, abandoned_days: null, pending_days: null, missing_days: null, last_session: null, last_abandoned_session: null, days_verified: null };
    const { view } = await open({ [CONTESTANTS]: { json: paperContestants([member({ ...none, state: 'damaged', problem: 'day_record_damaged', problem_session: '2030-01-04' })]) } });
    for (const part of ['theta: Damaged record. Promotion: Blocked', 'Completed paper days\nNot shown', 'Missing paper days\nNot shown', 'The paper day of 2030-01-04 cannot be used']) expect(view.text()).toContain(part);
  });
  it('keeps several contestants closed until asked', async () => {
    const { view } = await open({ [CONTESTANTS]: { json: paperContestants([member(), member({ contestant_id: 'c2', contestant: 'iota' })]) } }); expect(view.text()).not.toContain('Completed paper days\n');
    await view.press('iota: Active, 7 completed paper days. Promotion: Blocked'); expect(view.text()).toContain('Completed paper days\n7');
  });
  it('stays through a transient failure until a refusal', async () => {
    const { net, view } = await open({ [CONTESTANTS]: recorded }); net.routes[CONTESTANTS] = { status: 408 }; await view.press('Refresh summary'); expect(view.text()).toContain('The record below may be out of date.'); expect(view.text()).toContain('theta: Active');
    net.routes[CONTESTANTS] = { status: 404 }; await view.press('Refresh summary'); expect(view.text()).toContain('Paper contestants & promotion readiness are unavailable: this server does not provide them.'); expect(view.text()).not.toContain('theta'); expect(view.text()).toContain('Paper performance & drawdown');
  });
  it('shows an error in place of an answer that contradicts itself', async () => {
    const { view } = await open({ [CONTESTANTS]: { json: paperContestants([member({ days_verified: 9 })]) } }); expect(view.text()).toContain('The control plane did not return a matching paper contestants record.'); expect(view.text()).not.toContain('theta');
  });
  it('stays on the screen while no Trading route answers, and goes once Trading is disabled', async () => {
    const { net, view } = await open({ [CONTESTANTS]: recorded }); const fail = (reply: Reply) => { for (const route of [SUMMARY, STATUS, RISK, READY, ACTIVITY, LIMITS, HISTORY, EXPOSURE, ORDERS, PERFORMANCE, CONTESTANTS]) net.routes[route] = reply; };
    fail({ status: 503 }); await view.press('Refresh summary'); expect(view.text()).toContain('theta: Active'); expect(view.text()).toContain('The record below may be out of date.');
    fail({ status: 409, json: { code: 'trading_module_disabled' } }); await view.press('Check again'); expect(view.text()).not.toContain(TITLE); expect(view.text()).toContain('Not enabled');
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

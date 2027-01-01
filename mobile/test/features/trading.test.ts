import { describe, expect, it, vi } from 'vitest';
import type { TradingSurface } from '../../src/features/trading/controller';
import { TRADING_TEXT, type TradingState } from '../../src/features/trading/detect';
import { DATA_SETUP, tradingDataProblem, tradingIssues, tradingSetup } from '../../src/features/trading/setup';
import { CONTESTANTS_NOTE, tradingContestants } from '../../src/features/trading/contestants';
import { EXPOSURE_HEADS, EXPOSURE_NOTE, tradingExposure } from '../../src/features/trading/exposure';
import { ABANDONED_HEADS, ORDER_HEALTH_NOTE, tradingOrderHealth } from '../../src/features/trading/order_health';
import { tradingPaperActivity } from '../../src/features/trading/paper_activity';
import { PERFORMANCE_NOTE, tradingPerformance } from '../../src/features/trading/performance';
import { POLICY_HISTORY_NOTE, tradingPolicyHistory } from '../../src/features/trading/policy_history';
import { tradingPromotionReadiness } from '../../src/features/trading/promotion';
import { tradingRiskRegime } from '../../src/features/trading/risk';
import { tradingRiskLimits } from '../../src/features/trading/risk_limits';
import { pageView, studyProblem, tableOf } from '../../src/features/trading/model';
import { INSPECTIONS, POSTURE, PREVIEW_SCENARIOS, RANKINGS, TRADING_REFUSAL_CODES, tradingRefusalText } from '../../src/features/trading/terms';
import { desktop, hasDesktop } from '../desktop';
import { signedIn, type Handler, type Reply } from '../fakes';
const STATUS = 'GET /trading/data/secmaster/status'; const ARCHIVE = 'GET /trading/data/historicaldata/archive-status'; const MODULE = { module_id: 'tessera.trading', enabled: true };
const setup = (reply: Reply, modules: Reply = { json: { modules: [{ module_id: 'other' }, MODULE] } }) => signedIn({ routes: { [STATUS]: reply, 'GET /modules': modules } });
const CASES: [string, Reply, TradingState, string | null][] = [['404', { status: 404 }, 'not_installed', null], ['module disabled', { status: 409, json: { code: 'trading_module_disabled' } }, 'module_disabled', 'trading_module_disabled'],
  ...['data_not_configured', 'data_config_invalid', 'connector_not_configured'].map((code): [string, Reply, TradingState, string] => [code, { status: 409, json: { code } }, 'not_configured', code]), ['403', { status: 403 }, 'forbidden', null], ['200', { json: { cursor: 1 } }, 'available', null],
  ['an unknown code', { status: 409, json: { code: 'other' } }, 'unavailable', 'other'], ['a malformed error', { status: 409, bytes: new TextEncoder().encode('<html>') }, 'unavailable', null], ['500', { status: 500 }, 'unavailable', null]];
describe('Trading detection', () => {
  it.each(CASES)('reads %s', async (_name, reply, state, code) => { const { app } = await setup(reply); await app.trading.detect(); expect(app.trading.status.get().value).toMatchObject({ state, code, module: MODULE }); expect(TRADING_TEXT[state]).toBeTruthy(); expect(app.session.status()).not.toBeNull(); });
  it('works without the module list', async () => { const { app } = await setup({ json: {} }, { status: 403 }); await app.trading.detect(); expect(app.trading.status.get().value).toMatchObject({ state: 'available', module: null }); });
  it('leaves 401 to the session', async () => { const { app } = await setup({ status: 401 }); await app.trading.detect(); expect(app.session.status()).toBeNull(); expect(app.trading.status.get().value).toBeNull(); });
  it('asks once per session unless told to ask again', async () => { const { app, net } = await setup({ json: {} }); await app.trading.detect(); await app.trading.detect(); expect(net.sent(STATUS)).toHaveLength(1); await app.trading.detect(true); expect(net.sent(STATUS)).toHaveLength(2); });
});
describe('Trading reads', () => {
  it('uses verified GET routes only, and never the archive by itself', async () => {
    const { app, net } = await setup({ json: {} }); const before = net.calls.length; const { trading } = app; await trading.detect(); const security = `sm_${'0'.repeat(16)}`;
    for (const work of [trading.audit, trading.review, trading.policies, () => trading.proposals('build'), () => trading.proposal(`smp_${'0'.repeat(32)}`), () => trading.universe('2026-01-02'), () => trading.resolve('ABC', '2026-01-02'), () => trading.security(security), () => trading.finalReturn(security, {})]) await expect(work()).rejects.toThrow('no such Trading record');
    const calls = net.calls.slice(before); expect(calls).toHaveLength(12); for (const call of calls) { expect(call.method).toBe('GET'); expect(call.path).toMatch(/^\/(modules$|trading\/summary$|trading\/data\/secmaster\/(status|audit|review|policies|proposals|universe|resolve|securities))/); } expect(net.sent(ARCHIVE)).toHaveLength(0);
  });
  it('explains refusals in fixed sentences', async () => { const { app, net } = await setup({ json: {} }); const reply = (code: string) => ({ status: 409, json: { code, detail: 'internal path' } }); net.routes[ARCHIVE] = reply('archive_status_busy'); await expect(app.trading.readArchive()).rejects.toThrow('Another archive status read'); net.routes['GET /trading/data/secmaster/universe'] = reply('sealed_window_refused'); await expect(app.trading.universe('2026-01-02')).rejects.toThrow('the locked plan seals'); expect(app.trading.view.get().error).not.toContain('internal path'); });
  it('allows the archive read two minutes', async () => { const { app, net, clock } = await setup({ json: {} }); net.routes[ARCHIVE] = () => new Promise(() => {}); const outcome = expect(app.trading.readArchive()).rejects.toThrow('could not be read'); await clock.advance(119999); expect(net.sent(ARCHIVE)[0]!.signal.aborted).toBe(false); await clock.advance(1); await outcome; });
});

it('refuses an empty optional argument instead of sending it', async () => {
  const { app, net } = await signedIn(); const { trading } = app.session.api; const before = net.calls.length; const security = `sm_${'0'.repeat(16)}`;
  for (const read of [() => trading.audit(''), () => trading.review(''), () => trading.universe('2026-01-02', ''), () => trading.resolve('ABC', '2026-01-02', ''), () => trading.security(security, ''),
    () => trading.finalReturn(security, { asOf: '' }), () => trading.finalReturn(security, { policyRef: '' }), () => trading.finalReturn(security, { planPinDigest: '' })]) await expect((async () => read())()).rejects.toMatchObject({ kind: 'invalid' });
  expect(net.calls).toHaveLength(before);
});

const SUMMARY = 'GET /trading/summary'; const PREVIEW = 'GET /trading/preview'; const INSPECT = 'GET /trading/inspect';
const refusal = (status: number, code?: string): Reply => ({ status, json: { detail: 'internal path', ...(code ? { code } : {}) } });
const DISABLED = refusal(409, 'trading_module_disabled');
const summary = { mode: 'paper', kill_switch: { state: 'not_configured' }, posture: { execution: 'paper_only' }, packages: [{ name: 'tessera-trading', state: 'installed', version: '1' }], vendor_data: { sources: [] } };
const probe = async (first: Reply, second: Reply) => {
  const made = await signedIn({ routes: { [SUMMARY]: first, [STATUS]: second, 'GET /modules': { status: 403 } } });
  await made.app.trading.detect(); return { ...made, found: made.app.trading.status.get().value! };
};

describe('Trading detection from the summary and the data status', () => {
  it.each<[string, Reply, Reply, TradingState, string | null]>([
    ['neither route exists', refusal(404), refusal(404), 'not_installed', null], ['the module is off', DISABLED, DISABLED, 'module_disabled', 'trading_module_disabled'],
    ['only the summary says the module is off', DISABLED, refusal(404), 'module_disabled', 'trading_module_disabled'], ['permission is refused', refusal(403, 'forbidden'), refusal(403), 'forbidden', null],
    ['one route is missing and the other fails', refusal(404), refusal(500), 'unavailable', null], ['a record is missing, not a route', refusal(404, 'not_found'), refusal(404), 'unavailable', 'not_found'],
  ])('when %s', async (_name, first, second, state, code) => {
    const { found, app } = await probe(first, second); expect(found).toMatchObject({ state, code, summary: null, status: null }); expect(app.trading.surfaces.summary.get().value).toBeNull(); expect(app.session.status()).not.toBeNull();
  });
  it('says what each refusal means', () => { expect(TRADING_TEXT.not_installed).toContain('not installed'); expect(TRADING_TEXT.module_disabled).toContain('installed but not enabled'); expect(TRADING_TEXT.forbidden).toContain('permission'); });
  it('answers with the posture and packages', async () => { const { found, app } = await probe({ json: summary }, { json: { cursor: 1 } }); expect(found).toMatchObject({ state: 'available', summary, summaryProblem: null, status: { cursor: 1 }, statusProblem: null }); expect(app.trading.surfaces.summary.get().value).toEqual({ of: '', data: summary }); });
  it('answers when only the summary does, and says why market data is missing', async () => { const { found } = await probe({ json: summary }, refusal(409, 'data_not_configured')); expect(found).toMatchObject({ state: 'available', summary, status: null, statusProblem: 'Market data is not set up yet. The server’s owner sets it up on the server.', dataProblem: 'data_not_configured' }); expect((await probe({ json: summary }, refusal(404))).found.statusProblem).toContain('security master package'); });
  it('answers when only the data status does', async () => { const { found } = await probe(refusal(404), { json: { cursor: 1 } }); expect(found).toMatchObject({ state: 'available', summary: null, summaryProblem: 'This server does not provide a Trading summary.', status: { cursor: 1 }, dataProblem: null }); expect(tradingSetup(found.summary).ready).toBe(false); });
  it('drops an older summary once it is refused', async () => { const { app, net } = await probe({ json: summary }, { json: {} }); net.routes[SUMMARY] = refusal(500); await app.trading.detect(true); expect(app.trading.surfaces.summary.get().value).toBeNull(); });
  it('clears every answer when the session ends', async () => { const { app } = await probe({ json: summary }, { json: {} }); app.session.lock(); expect(app.trading.status.get().value).toBeNull(); expect(app.trading.surfaces.summary.get().value).toBeNull(); });
});

describe('Dry-run preview', () => {
  it('asks for the chosen scenario and page', async () => {
    const { app, net } = await signedIn({ routes: { [PREVIEW]: call => ({ json: { state: 'ok', path: call.path } }) } }); const { trading } = app;
    await trading.preview(); await trading.preview('tight_limits', 10, 20);
    expect(net.sent(PREVIEW).map(call => call.path)).toEqual(['/trading/preview?scenario=baseline&offset=0&limit=25', '/trading/preview?scenario=tight_limits&offset=20&limit=10']);
    expect(trading.surfaces.preview.get().value).toMatchObject({ of: 'tight_limits' });
  });
  it('never shows one scenario as another, but keeps a page when the next one fails', async () => {
    const { app, net } = await signedIn({ routes: { [PREVIEW]: { json: { state: 'ok' } } } }); const { trading } = app; await trading.preview('baseline'); net.routes[PREVIEW] = refusal(500);
    await expect(trading.preview('baseline', 25, 25)).rejects.toThrow('could not be read'); expect(trading.surfaces.preview.get().value).toMatchObject({ of: 'baseline' });
    net.routes[PREVIEW] = refusal(409, 'scenario_unknown'); await expect(trading.preview('other')).rejects.toThrow('That preview scenario does not exist'); expect(trading.surfaces.preview.get().value).toBeNull();
    const before = net.calls.length; await expect(trading.preview('a&mode=live')).rejects.toThrow('Invalid preview scenario.'); expect(net.calls).toHaveLength(before);
  });
  it('drops a slower answer for the scenario chosen before', async () => {
    let answer!: (reply: Reply) => void; const { app } = await signedIn({ routes: { [PREVIEW]: call => (call.path.includes('baseline') ? new Promise<Reply>(resolve => { answer = resolve; }) : { json: { state: 'ok' } }) } });
    const slow = app.trading.preview('baseline'); await app.trading.preview('high_cost'); answer({ json: { state: 'ok' } }); await slow; expect(app.trading.surfaces.preview.get().value).toMatchObject({ of: 'high_cost' });
  });
});

const PATHS: Record<Exclude<TradingSurface, 'summary' | 'preview' | 'tournamentRankings'>, string> = {
  diagnosticsPrereg: 'diagnostics/prereg', diagnosticsTimingIc: 'diagnostics/timing-ic', diagnosticsPersistence: 'diagnostics/persistence', evaluation: 'evaluation', stress: 'stress',
  parity: 'parity', shiftbench: 'shiftbench', tournamentSeasons: 'tournament/seasons',
};
describe('Inspection reads', () => {
  it('reads each surface on its own, with its page', async () => {
    expect(INSPECTIONS.map(item => item.name)).toEqual(Object.keys(PATHS));
    const { app, net } = await signedIn({ routes: Object.fromEntries(Object.values(PATHS).map(path => [`${INSPECT}/${path}`, { json: { state: 'ok', path } }])) }); const before = net.calls.length;
    for (const { name } of INSPECTIONS) { await app.trading[name](); await app.trading[name](10, 20); expect(net.calls.slice(-2).map(call => call.path)).toEqual([`/trading/inspect/${PATHS[name]}?offset=0&limit=25`, `/trading/inspect/${PATHS[name]}?offset=20&limit=10`]); expect(app.trading.surfaces[name].get().value!.data.path).toBe(PATHS[name]); }
    expect(net.calls).toHaveLength(before + 16); expect(net.calls.every(call => call.method === 'GET')).toBe(true);
  });
  it('drills down to one season and never shows it as another', async () => {
    const seasons = `${INSPECT}/tournament/seasons`; const { app, net } = await signedIn({ routes: { [`${seasons}/spring`]: { json: { state: 'ok' } }, [`${seasons}/autumn`]: refusal(500) } }); const { trading } = app;
    await trading.tournamentRankings('spring', 10, 10); expect(net.calls.at(-1)!.path).toBe('/trading/inspect/tournament/seasons/spring?offset=10&limit=10'); expect(trading.surfaces.tournamentRankings.get().value).toMatchObject({ of: 'spring' });
    await expect(trading.tournamentRankings('autumn')).rejects.toThrow(); expect(trading.surfaces.tournamentRankings.get().value).toBeNull();
    const before = net.calls.length; await expect(trading.tournamentRankings('../x')).rejects.toThrow('Invalid season identifier.'); expect(net.calls).toHaveLength(before);
  });
  it('keeps a refusal on the surface that was refused', async () => {
    const { app } = await probe({ json: summary }, { json: {} }); const { trading, session } = app;
    for (const name of ['stress', 'parity'] as const) await expect(trading[name]()).rejects.toThrow('package that serves this view');
    expect(trading.surfaces.stress.get()).toMatchObject({ value: null }); expect(trading.surfaces.evaluation.get()).toMatchObject({ value: null, error: null }); expect(trading.surfaces.summary.get()).toMatchObject({ value: { data: summary }, error: null });
    expect(trading.view.get().error).toBeNull(); expect(session.status()).not.toBeNull();
  });
  it('reads the others after a refusal, and offers a retry only where it can help', async () => {
    const { app } = await signedIn({ routes: { [`${INSPECT}/stress`]: refusal(403), [`${INSPECT}/parity`]: DISABLED, [`${INSPECT}/evaluation`]: { json: { state: 'ok' } } } }); const { trading } = app;
    const results = await Promise.allSettled([trading.stress(), trading.parity(), trading.evaluation()]); expect(results.map(result => result.status)).toEqual(['rejected', 'rejected', 'fulfilled']);
    expect(trading.surfaces.stress.get()).toMatchObject({ error: TRADING_TEXT.forbidden, retry: null }); expect(trading.surfaces.parity.get().error).toBe(TRADING_TEXT.module_disabled); expect(trading.surfaces.parity.get().retry).not.toBeNull();
    expect(trading.surfaces.evaluation.get()).toMatchObject({ value: { data: { state: 'ok' } }, error: null });
  });
  it('refuses an answer that is not a record', async () => { const { app } = await signedIn({ routes: { [`${INSPECT}/stress`]: { json: [1] } } }); await expect(app.trading.stress()).rejects.toThrow('did not return'); });
});

describe('Trading records on a phone', () => {
  it('describes pages', () => {
    expect(pageView({ total: 60, limit: 25, offset: 25, next_offset: 50 })).toEqual({ text: 'Showing 26–50 of 60', previous: 0, next: 50 }); expect(pageView({ total: 0, limit: 25, offset: 0, next_offset: null })).toEqual({ text: 'No rows', previous: null, next: null });
    expect(pageView({ total: 3, limit: 25, offset: 25, next_offset: null })).toEqual({ text: 'No rows here; 3 in all', previous: 0, next: null }); for (const page of [null, {}, { total: '3', limit: 1, offset: 0 }]) expect(pageView(page)).toBeNull();
  });
  it('aligns rows with different fields', () => { expect(tableOf([{ name: 'a', cell: { mean_ic: 0.123456789 } }, { name: 'b', equal: true }])).toEqual({ headers: ['Name', 'Cell · mean ic', 'Equal'], rows: [['a', '0.123457', 'not recorded'], ['b', 'not recorded', 'yes']] }); });
  it('explains an answer without a result', () => { expect(studyProblem({ state: 'ok' })).toBeNull(); expect(studyProblem({ state: 'not_installed', missing_package: 'x' })).toContain('package x'); expect(studyProblem({ state: 'refused', problem: 'chain_broken' })).toContain('chain_broken'); expect(studyProblem({})).toContain('unrecognised'); });
  it('needs a source that can be used', () => {
    const judge = (...sources: object[]) => tradingSetup({ vendor_data: { config: 'configured', sources: sources.map(item => ({ configured: true, ...item })) }, posture: { plan: 'locked' } });
    const absent = { connector_id: 'vendor.a', available: false, problem: null }; const custody = { connector_id: 'vendor.b', available: true, problem: 'custody_tier_mismatch' };
    const why = 'The package for a data source is not installed (vendor.a); The data class set for a data source does not match its licence, so it cannot be used (vendor.b)';
    const setup = judge(absent, custody); expect(setup).toMatchObject({ ready: false, detail: `Still needed: market data. ${why}.` });
    expect(setup.items.find(item => item.key === 'data')).toMatchObject({ state: 'missing', value: `No usable source. ${why}` });
    expect(judge({ ...absent, problem: 'custody_tier_mismatch' }, custody).detail).toBe(setup.detail);
    for (const usable of [{}, { connector_id: 'vendor.c', available: true, problem: null }]) { expect(judge(usable).ready).toBe(true); expect(judge(absent, usable).ready).toBe(true); }
  });
  it.skipIf(!hasDesktop)('judges the setup exactly as the desktop does', async () => {
    const terms = await desktop('trading-terms.mjs'); const sources = [{ connector_id: 'trading.vendor', configured: true }];
    const unusable = [{ ...sources[0], available: false, problem: null }, { connector_id: 'b', configured: true, problem: 'custody_tier_mismatch' }, { configured: true, available: false, problem: 'A b' }];
    for (const [code, text] of Object.entries(DATA_SETUP)) expect(text, code).toEqual(terms.DATA_SETUP[code]);
    const issues = ['data_not_configured', 'data_invalid', 'plan_none', 'plan_no_trading_extension', 'plan_unreadable', 'kill_switch_not_configured', 'kill_switch_unknown', 'kill_switch_engaged', 'plugin_failed', 'connector_unavailable', 'custody_tier_mismatch', 'archive_missing', 'archive_unreadable', 'archive_manifest_missing', 'custody_new', 'A b']
      .map((code, index) => ({ severity: index % 2 ? 'info' : 'warning', code, subject: index % 3 ? 'vendor_data' : 'trading.vendor' }));
    for (const config of ['configured', 'not_configured', 'invalid', 'other']) for (const plan of ['locked', 'none', 'no_trading_extension', 'unreadable', 'other']) for (const state of ['engaged', 'disengaged', 'not_configured', 'other']) for (const listed of [sources, [], unusable, [...unusable, ...sources]]) {
      const value = { health: 'ok', issues, vendor_data: { config, sources: listed }, posture: { plan }, kill_switch: { state } };
      expect(tradingSetup(value)).toEqual(terms.tradingSetup(value)); expect(tradingDataProblem(value)).toBe(terms.tradingDataProblem(value));
      expect(tradingSetup(value).ready).toBe(config === 'configured' && plan === 'locked' && listed.includes(sources[0]!));
    }
    for (const value of [null, {}, { health: 'ok' }, { health: 'ok', issues }, { issues: issues.slice(0, 1) }]) { const { label, lines } = terms.tradingIssues(value); expect(tradingIssues(value)).toEqual({ label, lines }); expect(tradingSetup(value)).toEqual(terms.tradingSetup(value)); }
  });
  it.skipIf(!hasDesktop)('uses the desktop wording', async () => {
    const terms = await desktop('trading-terms.mjs'); const view = await desktop('trading.mjs'); for (const code of [...TRADING_REFUSAL_CODES, 'something_new']) expect(tradingRefusalText(code), code).toBe(terms.tradingRefusalText(code));
    expect(PREVIEW_SCENARIOS).toEqual(view.PREVIEW_SCENARIOS); expect(POSTURE.summary).toBe(terms.TRADING_POSTURE.summary); expect(POSTURE.badges).toEqual(terms.TRADING_POSTURE.badges.map((badge: { label: string }) => badge.label));
    const inspected = Object.values(terms.TRADING_SURFACES as Record<string, { group: string; label: string; description: string; evidence: string }>).filter(item => !['overview', 'preview'].includes(item.group));
    expect([...INSPECTIONS, RANKINGS].map(item => [item.label, item.text, item.evidence])).toEqual(inspected.map(item => [item.label, item.description, terms.TRADING_EVIDENCE[item.evidence].label]));
  });
});

describe('Risk and regime guardrails', () => {
  const RISK = 'GET /trading/diagnostics/risk-regime'; const unset = { state: 'not_configured', value: null };
  const run = (changes = {}) => ({ state: 'ok', season_id: 'spring', coverage: { scheduled_days: 40, scored_days: 10, void_days: 0, scored_share: 0.25 }, drawdown: { state: 'recorded', drawdown: 0.12, drawdown_cap: 0.1, headroom: -0.02 }, regimes: { regimes_covered: null }, ...changes });
  const answer = (latest: object = run()) => ({ guardrails: { execution: 'paper_only', live_execution: { status: 'disabled' }, kill_switch: { state: 'engaged' }, drawdown_cap: unset, max_position_weight: { state: 'configured', value: 0.05 },
    max_gross_exposure: { state: 'owner_only' }, max_net_exposure: { state: 'unreadable' }, max_daily_turnover: { state: 'configured', value: null } }, walk_forward_plan: { state: 'planned', start: '2015-01-01', end: '2020-12-31', test_years: [2020] }, latest_paper_run: latest });
  const nulls = run({ season_id: null, coverage: { scheduled_days: null, scored_days: null, void_days: null, scored_share: null }, drawdown: { state: 'not_recorded', drawdown: null, drawdown_cap: null, headroom: null } });
  it('never shows a metric that was not recorded as a number', () => { const rows = tradingRiskRegime(answer(nulls))!.paperRows; expect(rows).toHaveLength(10); for (const [label, text] of rows) expect(text, label).toBe('Not recorded'); });
  const checked = (changes = {}) => answer(run({ drawdown: { state: 'recorded', contestant_id: 'alpha', contestants_checked: 2, contestants_without_drawdown: 0, drawdown: 0.1, drawdown_cap: 0.1, headroom: 0, breached: true, ...changes } }));
  it('names the contestant and marks a drawdown at the cap', () => {
    const rows = (changes = {}) => Object.fromEntries(tradingRiskRegime(checked(changes))!.paperRows);
    expect(rows()).toMatchObject({ 'Worst drawdown check': 'alpha (2 contestants checked)', 'Drawdown headroom': '0% (cap breached)' });
    expect(rows({ breached: undefined })['Drawdown headroom']).toBe('0% (cap breached)'); expect(rows({ headroom: 0.01, breached: false })['Drawdown headroom']).toBe('1%');
  });
  it.runIf(hasDesktop)('says the same as the desktop', async () => {
    const terms = await desktop('trading-terms.mjs');
    for (const value of [checked(), checked({ contestant_id: null, contestants_checked: 1, contestants_without_drawdown: 1 }), checked({ headroom: 0.01, breached: false }), null, {}, { guardrails: {}, latest_paper_run: {} }, answer(), answer(nulls), answer(run({ unreadable_seasons: 2, truncated: true })), { ...answer(), walk_forward_plan: { state: 'no_plan' } },
      ...['no_paper_runs', 'data_not_configured', 'config_invalid', 'not_installed', 'refused', 'other'].map(state => answer({ state, problem: 'chain_broken' }))]) expect(tradingRiskRegime(value)).toEqual(terms.tradingRiskRegime(value));
  });
  it('explains an older server and a malformed answer without failing the screen', async () => {
    const { app, net } = await signedIn({ routes: { [SUMMARY]: { json: summary }, [STATUS]: { json: {} }, 'GET /modules': { status: 403 }, [RISK]: refusal(404) } }); await app.trading.overview();
    expect(app.trading.riskRegime.get()).toMatchObject({ value: null, error: 'Risk and regime guardrails are unavailable: this server does not provide them.' });
    net.routes[RISK] = { json: { mode: 'paper' } }; await app.trading.overview(true); expect(app.trading.riskRegime.get()).toMatchObject({ value: null, error: 'The control plane did not return a matching risk and regime record.' });
    net.routes[RISK] = { json: answer() }; await app.trading.overview(true); expect(app.trading.riskRegime.get()).toMatchObject({ value: answer(), error: null });
    const reads = net.sent(RISK).length; await app.trading.overview(); expect(net.sent(RISK)).toHaveLength(reads); app.session.lock(); expect(app.trading.riskRegime.get().value).toBeNull();
  });
  it('is not read while the module does not answer', async () => { const { app, net } = await signedIn({ routes: { [SUMMARY]: DISABLED, [STATUS]: DISABLED } }); await app.trading.overview(); expect(net.sent(RISK)).toHaveLength(0); });
});

describe('Promotion readiness', () => {
  const READY = 'GET /trading/diagnostics/promotion-readiness'; const NAMES = ['primary_comparison', 'coverage', 'scored_sessions', 'drawdown', 'stop_monitors', 'planned_test'];
  const contestant = (state: string, changes: Record<string, object> = {}) => ({ contestant_id: 'id-alpha', label: 'alpha', state, gates: NAMES.map(gate => ({ gate, state: 'passed', detail: 'Fine.', value: gate === 'drawdown' ? 0.1 : null, required: gate === 'drawdown' ? 0.25 : null, ...changes[gate] })) });
  const season = (changes = {}) => ({ state: 'ok', season_id: 'spring', unreadable_seasons: 0, truncated: false, promotable: true, scheduled_days: 3, scored_days: 2, contestants_total: 1, contestants_eligible: 1, contestants_blocked: 0, contestants_not_determined: 0, contestants_truncated: false, contestants: [contestant('eligible')], ...changes });
  const answer = (changes = {}) => ({ live_execution: { status: 'disabled' }, posture: { state: 'paper', plan: 'locked' }, live_approval: { state: 'none' }, promotion: { state: 'eligible', reasons: [] as object[] }, latest_paper_season: season(), ...changes });
  const blocked = { state: 'blocked', reasons: [{ effect: 'blocks', code: 'data_only', detail: 'Needs a locked plan.' }] };
  const start = (reply: Reply) => signedIn({ routes: { [SUMMARY]: { json: summary }, [STATUS]: { json: {} }, 'GET /modules': { status: 403 }, [READY]: reply } });
  it('never says eligible or passed for what was not recorded', () => {
    const view = tradingPromotionReadiness(answer({ latest_paper_season: season({ contestants: [contestant('eligible', { drawdown: { state: 'not_recorded', value: null, required: null } })] }) }))!;
    expect(view.contestants[0]!.title).toBe('alpha: Not determined (no usable record: drawdown)'); expect(view.contestants[0]!.rows).toContainEqual(['Drawdown', 'Not recorded. Fine.']);
    for (const changes of [{ posture: {} }, { latest_paper_season: season({ promotable: false }) }, { latest_paper_season: season({ unreadable_seasons: 1 }) }, { latest_paper_season: { state: 'refused' } }]) expect(tradingPromotionReadiness(answer(changes))!.status).toBe('Not determined');
  });
  it.runIf(hasDesktop)('says the same as the desktop', async () => {
    const terms = await desktop('trading-terms.mjs');
    for (const value of [null, {}, answer(), answer({ promotion: blocked, posture: { state: 'data_only' } }), answer({ promotion: {}, posture: {}, latest_paper_season: {} }), answer({ promotion: { state: 'eligible', reasons: [{ code: 'odd_code' }] } }),
      answer({ latest_paper_season: season({ contestants: [contestant('blocked', { drawdown: { state: 'failed' }, coverage: { state: 'passed', value: 1, required: 0.9 }, planned_test: { state: 'odd', detail: 5 }, stop_monitors: { recorded_at: '2026-01-01T22:00:00+00:00' } }), {}], contestants_truncated: true, contestants_total: 40, unreadable_seasons: 2, truncated: true }) }),
      ...['no_paper_runs', 'data_not_configured', 'config_invalid', 'not_installed', 'refused', 'other'].map(state => answer({ latest_paper_season: { state, problem: 'ledger_tampered' } }))]) expect(tradingPromotionReadiness(value)).toEqual(terms.tradingPromotionReadiness(value));
  });
  it('explains an older server, a disabled module and a malformed answer without failing the screen', async () => {
    const { app, net } = await start(refusal(404)); await app.trading.overview();
    expect(app.trading.promotion.get()).toMatchObject({ value: null, error: 'Promotion readiness is unavailable: this server does not provide it.' });
    net.routes[READY] = DISABLED; await app.trading.overview(true); expect(app.trading.promotion.get().error).toMatch(/^Promotion readiness is unavailable\. .+/);
    net.routes[READY] = { json: { mode: 'paper' } }; await app.trading.overview(true); expect(app.trading.promotion.get()).toMatchObject({ value: null, error: 'The control plane did not return a matching promotion readiness record.' });
  });
  it('keeps the last answer through a transient failure, and drops it after a refusal or a sign-out', async () => {
    const { app, net } = await start({ json: answer() }); await app.trading.overview(); expect(app.trading.promotion.get()).toMatchObject({ value: answer(), error: null });
    net.routes[READY] = { status: 503 }; await app.trading.overview(true); expect(app.trading.promotion.get().value).toEqual(answer()); expect(app.trading.promotion.get().error).toMatch(/^Promotion readiness is unavailable/);
    net.routes[READY] = refusal(404); await app.trading.overview(true); expect(app.trading.promotion.get().value).toBeNull();
    net.routes[READY] = { json: answer() }; await app.trading.overview(true); app.session.lock(); expect(app.trading.promotion.get().value).toBeNull();
  });
  it('says when a monitor result was recorded', () => {
    const at = '2026-01-01T22:00:00+00:00'; const view = tradingPromotionReadiness(answer({ latest_paper_season: season({ contestants: [contestant('eligible', { stop_monitors: { recorded_at: at } })] }) }))!;
    expect(view.contestants[0]!.rows).toContainEqual(['Stop monitors', `Passed. Fine. Result recorded ${at}.`]); expect(view.contestants[0]!.rows).toContainEqual(['Planned test', 'Passed. Fine.']);
  });
  const all = (net: Awaited<ReturnType<typeof start>>['net'], reply: Reply) => { for (const route of [SUMMARY, STATUS, 'GET /modules', 'GET /trading/diagnostics/risk-regime', READY]) net.routes[route] = reply; };
  const up = (net: Awaited<ReturnType<typeof start>>['net']) => { all(net, { status: 403 }); net.routes[SUMMARY] = { json: summary }; net.routes[STATUS] = { json: {} }; net.routes[READY] = { json: answer() }; };
  it.each([503, 500, 429, 408])('keeps the last answer, marked as old, when every route fails with %s', async status => {
    const { app, net } = await start({ json: answer() }); await app.trading.overview(); all(net, { status }); await app.trading.overview(true);
    expect(app.trading.status.get().value).toMatchObject({ state: 'unavailable', transient: true });
    expect(app.trading.promotion.get()).toMatchObject({ value: answer(), error: expect.stringMatching(/^Promotion readiness is unavailable\. /) });
    await app.trading.promotion.get().retry!(); expect(app.trading.promotion.get().value).toEqual(answer()); expect(app.trading.promotion.get().error).toBeTruthy();
    up(net); await app.trading.promotion.get().retry!(); expect(app.trading.promotion.get()).toMatchObject({ value: answer(), error: null });
  });
  it('keeps the last answer when only the summary is out and market data is not set up', async () => {
    const { app, net } = await start({ json: answer() }); await app.trading.overview(); net.routes[SUMMARY] = { status: 503 }; net.routes[STATUS] = refusal(409, 'data_not_configured'); await app.trading.overview(true);
    expect(app.trading.promotion.get()).toMatchObject({ value: answer(), error: expect.any(String) });
  });
  it.each<[string, Reply]>([['disabled', DISABLED], ['not installed', refusal(404)], ['forbidden', refusal(403)], ['refused for another reason', refusal(409, 'other')], ['signed out', { status: 401 }]])('drops the kept answer once the module is %s', async (_name, reply) => {
    const { app, net } = await start({ json: answer() }); await app.trading.overview(); all(net, { status: 503 }); await app.trading.overview(true); expect(app.trading.promotion.get().value).toEqual(answer());
    all(net, reply); await app.trading.overview(true).catch(() => {}); expect(app.trading.promotion.get()).toMatchObject({ value: null, error: null });
  });
  it('drops the old answer when Try again gets a definite refusal, but not another transient failure', async () => {
    const { app, net } = await start({ json: answer() }); await app.trading.overview(); const again = () => app.trading.promotion.get().retry!().catch(() => {});
    net.routes[READY] = { status: 503 }; await app.trading.overview(true); await again(); expect(app.trading.promotion.get()).toMatchObject({ value: answer(), error: expect.any(String) });
    net.routes[READY] = DISABLED; await again(); expect(app.trading.promotion.get().value).toBeNull(); expect(app.trading.promotion.get().error).toMatch(/^Promotion readiness is unavailable\. .*not enabled/);
    net.routes[READY] = { json: answer() }; await again(); expect(app.trading.promotion.get()).toMatchObject({ value: answer(), error: null });
  });
  it('is not read while the module does not answer', async () => { const { app, net } = await signedIn({ routes: { [SUMMARY]: DISABLED, [STATUS]: DISABLED } }); await app.trading.overview(); expect(net.sent(READY)).toHaveLength(0); });
});

describe('Recent paper activity', () => {
  const ACTIVITY = 'GET /trading/diagnostics/paper-activity';
  const row = (changes = {}) => ({ seq: 9, kind: 'entry_committed', detail: 'A paper entry was recorded before the cutoff.', trading_date: '2030-01-02', contestant_id: 'id-alpha', contestant: 'alpha', recorded_at: '2030-01-02T13:00:00Z', ...changes });
  const season = (changes = {}) => ({ state: 'ok', problem: null, season_id: 'spring', last_recorded_at: '2030-01-02T13:00:00Z', unreadable_seasons: 0, truncated: false, contestants_total: 1, scheduled_days: 3, scored_days: 1, void_days: 0, entries_committed: 2, missed_cutoffs: 0,
    sessions_total: 1, sessions: [{ trading_date: '2030-01-02', state: 'not_scored', entries_committed: 1, missed_cutoffs: 0, contestants_scored: 0 }], activity_total: 9, activity: [row(), row({ detail: 'The season started.', trading_date: null, contestant_id: null, contestant: null })], ...changes });
  const answer = (changes = {}) => ({ mode: 'paper', latest_paper_season: season(changes) });
  const start = (reply: Reply) => signedIn({ routes: { [SUMMARY]: { json: summary }, [STATUS]: { json: {} }, 'GET /modules': { status: 403 }, [ACTIVITY]: reply } });
  const all = (net: Awaited<ReturnType<typeof start>>['net'], reply: Reply) => { for (const route of [SUMMARY, STATUS, 'GET /modules', 'GET /trading/diagnostics/risk-regime', 'GET /trading/diagnostics/promotion-readiness', ACTIVITY]) net.routes[route] = reply; };
  it('names what was recorded and never turns a missing figure into a number', () => {
    const view = tradingPaperActivity(answer({ contestants_total: null, missed_cutoffs: null }))!;
    expect(view.activity).toEqual([['A paper entry was recorded before the cutoff.', '2030-01-02', 'alpha', '2030-01-02T13:00:00Z'], ['The season started.', 'None', 'None', '2030-01-02T13:00:00Z']]);
    expect(view.sessions).toEqual([['2030-01-02', 'Not scored', '1', '0', '0']]); expect(view.seasonRows).toContainEqual(['Contestants', 'Not recorded']); expect(view.seasonRows).toContainEqual(['Entries that missed the cutoff', 'Not recorded']);
    expect(view.notes).toEqual(['Showing the newest 2 of 9 records.']);
  });
  it.runIf(hasDesktop)('says the same as the desktop', async () => {
    const terms = await desktop('trading-terms.mjs');
    for (const value of [null, {}, { latest_paper_season: { state: 'ok' } }, answer(), answer({ activity: [{}, row({ contestant: null, detail: 5 }), 7], sessions: [{}, { state: 'void' }], sessions_total: 40, unreadable_seasons: 2, truncated: true, scored_days: null }),
      ...['no_paper_runs', 'data_not_configured', 'config_invalid', 'not_installed', 'refused', 'other'].map(state => ({ latest_paper_season: { state, problem: 'ledger_tampered' } }))]) expect(tradingPaperActivity(value)).toEqual(terms.tradingPaperActivity(value));
    const own = await import('../../src/features/trading/paper_activity'); expect(own.PAPER_ACTIVITY_NOTE).toBe(terms.PAPER_ACTIVITY_NOTE); expect(own.PAPER_ACTIVITY_HEADS).toEqual(terms.PAPER_ACTIVITY_HEADS);
  });
  it('explains an older server, a disabled module and a malformed answer without failing the screen', async () => {
    const { app, net } = await start(refusal(404)); await app.trading.overview(); expect(app.trading.paperActivity.get()).toMatchObject({ value: null, error: 'Recent paper activity is unavailable: this server does not provide it.' });
    net.routes[ACTIVITY] = DISABLED; await app.trading.overview(true); expect(app.trading.paperActivity.get().error).toMatch(/^Recent paper activity is unavailable\. .*not enabled/);
    net.routes[ACTIVITY] = { json: answer({ activity: null }) }; await app.trading.overview(true); expect(app.trading.paperActivity.get()).toMatchObject({ value: null, error: 'The control plane did not return a matching paper activity record.' });
  });
  it.each([503, 500, 429, 408])('keeps the last answer, marked as old, when this read or every read fails with %s', async status => {
    const { app, net } = await start({ json: answer() }); await app.trading.overview(); net.routes[ACTIVITY] = { status }; await app.trading.overview(true);
    expect(app.trading.paperActivity.get()).toMatchObject({ value: answer(), error: expect.stringMatching(/^Recent paper activity is unavailable\. /) });
    await app.trading.paperActivity.get().retry!().catch(() => {}); expect(app.trading.paperActivity.get()).toMatchObject({ value: answer(), error: expect.any(String), retry: expect.any(Function) });
    all(net, { status }); await app.trading.overview(true); expect(app.trading.status.get().value).toMatchObject({ state: 'unavailable', transient: true });
    expect(app.trading.paperActivity.get()).toMatchObject({ value: answer(), error: expect.stringMatching(/^Recent paper activity is unavailable\. /) });
    net.routes[SUMMARY] = { json: summary }; net.routes[ACTIVITY] = { json: answer() }; await app.trading.paperActivity.get().retry!(); expect(app.trading.paperActivity.get()).toMatchObject({ value: answer(), error: null });
  });
  it.each<[string, Reply]>([['disabled', DISABLED], ['not installed', refusal(404)], ['forbidden', refusal(403)], ['signed out', { status: 401 }]])('drops the last answer once the module is %s', async (_name, reply) => {
    for (const every of [false, true]) {
      const { app, net } = await start({ json: answer() }); await app.trading.overview(); if (every) all(net, reply); else net.routes[ACTIVITY] = reply;
      await app.trading.overview(true).catch(() => {}); expect(app.trading.paperActivity.get().value).toBeNull();
    }
  });
  it('drops the old answer when Try again gets a definite refusal, and at a sign-out', async () => {
    const { app, net } = await start({ json: answer() }); await app.trading.overview(); net.routes[ACTIVITY] = { status: 503 }; await app.trading.overview(true);
    net.routes[ACTIVITY] = DISABLED; await app.trading.paperActivity.get().retry!().catch(() => {}); expect(app.trading.paperActivity.get().value).toBeNull();
    net.routes[ACTIVITY] = { json: answer() }; await app.trading.overview(true); expect(app.trading.paperActivity.get().value).toEqual(answer()); app.session.lock(); expect(app.trading.paperActivity.get().value).toBeNull();
  });
  it('is not read while the module does not answer', async () => { const { app, net } = await signedIn({ routes: { [SUMMARY]: DISABLED, [STATUS]: DISABLED } }); await app.trading.overview(); expect(net.sent(ACTIVITY)).toHaveLength(0); });
});

describe('Risk & guardrails', () => {
  const LIMITS = 'GET /trading/diagnostics/risk-limits'; const unset = { state: 'not_configured', value: null, source: null };
  const answer = (changes = {}) => ({ mode: 'paper', live_execution: { status: 'disabled' }, posture: { state: 'paper', plan: 'locked', execution: 'paper_only', detail: 'x' },
    guardrails: { kill_switch: { state: 'disengaged' }, drawdown_cap: unset, max_position_weight: { state: 'configured', value: 0.05 }, max_gross_exposure: { state: 'owner_only', value: null }, max_net_exposure: { state: 'unreadable', value: null }, max_daily_turnover: { state: 'configured', value: null } },
    policy: { state: 'configured', experiment_id: 'exp-1', digest: 'sha256:abc' },
    notices: [{ severity: 'block', code: 'kill_switch_engaged', subject: 'kill_switch', detail: 'Paper actions are refused.' }, { severity: 'warning', code: 'archive_missing', subject: 'trading.vendor', detail: 'The configured local archive does not exist.' }], ...changes });
  const start = (reply: Reply) => signedIn({ routes: { [SUMMARY]: { json: summary }, [STATUS]: { json: {} }, 'GET /modules': { status: 403 }, [LIMITS]: reply } });
  const all = (net: Awaited<ReturnType<typeof start>>['net'], reply: Reply) => { for (const route of [SUMMARY, STATUS, 'GET /modules', 'GET /trading/diagnostics/risk-regime', 'GET /trading/diagnostics/promotion-readiness', 'GET /trading/diagnostics/paper-activity', LIMITS]) net.routes[route] = reply; };
  it('names what is in force and never turns a missing limit into a number', () => {
    expect(tradingRiskLimits(answer())).toEqual({
      rows: [['Mode', 'Paper, with a locked Trading plan'], ['Execution', 'Paper only'], ['Live execution', 'Disabled'], ['Kill switch', 'Not engaged'], ['Drawdown cap', 'Not configured'], ['Max position weight', '5% of equity'],
        ['Planned gross exposure', 'Owner only'], ['Max net exposure', 'Unreadable'], ['Max daily turnover', 'Not recorded'], ['Locked plan', 'exp-1'], ['Plan digest', 'sha256:abc']],
      notices: [{ label: 'Blocks', lines: ['Paper actions are refused.'] }, { label: 'Warnings', lines: ['The configured local archive does not exist (trading.vendor).'] }] });
  });
  it.runIf(hasDesktop)('says the same as the desktop', async () => {
    const terms = await desktop('trading-terms.mjs'); const odd = [7, {}, { severity: 'odd', code: 'some_code', subject: 5 }, { severity: 'info', code: 'kill_switch_not_configured', subject: 'kill_switch', detail: 'Run a command.' }];
    for (const value of [null, {}, answer(), answer({ notices: null }), answer({ notices: [] }), answer({ notices: odd }), answer({ guardrails: {}, posture: {}, live_execution: null }), answer({ posture: { state: 'data_only' } }),
      ...['engaged', 'not_configured', 'unknown', null].map(state => answer({ guardrails: { kill_switch: { state } } })),
      ...['configured', 'not_configured', 'owner_only', 'unreadable', 'not_recorded', 'other'].map(state => answer({ policy: { state } }))]) expect(tradingRiskLimits(value)).toEqual(terms.tradingRiskLimits(value));
  });
  it('explains an older server, a disabled module and a malformed answer without failing the screen', async () => {
    const { app, net } = await start(refusal(404)); await app.trading.overview(); expect(app.trading.riskLimits.get()).toMatchObject({ value: null, error: 'Risk & guardrails are unavailable: this server does not provide them.' });
    net.routes[LIMITS] = DISABLED; await app.trading.overview(true); expect(app.trading.riskLimits.get().error).toMatch(/^Risk & guardrails are unavailable\. .*not enabled/);
    net.routes[LIMITS] = { json: answer({ notices: null }) }; await app.trading.overview(true); expect(app.trading.riskLimits.get()).toMatchObject({ value: null, error: 'The control plane did not return a matching risk limits record.' });
  });
  it.each([503, 500, 429, 408])('keeps the last answer, marked as old, when this read or every read fails with %s', async status => {
    const old = { value: answer(), error: expect.stringMatching(/^Risk & guardrails are unavailable\. /), retry: expect.any(Function) };
    const { app, net } = await start({ json: answer() }); await app.trading.overview(); net.routes[LIMITS] = { status }; await app.trading.overview(true); expect(app.trading.riskLimits.get()).toMatchObject(old);
    await app.trading.riskLimits.get().retry!().catch(() => {}); expect(app.trading.riskLimits.get()).toMatchObject(old);
    all(net, { status }); await app.trading.overview(true); expect(app.trading.status.get().value).toMatchObject({ state: 'unavailable', transient: true }); expect(app.trading.riskLimits.get()).toMatchObject(old);
    net.routes[SUMMARY] = { json: summary }; net.routes[LIMITS] = { json: answer() }; await app.trading.riskLimits.get().retry!(); expect(app.trading.riskLimits.get()).toMatchObject({ value: answer(), error: null });
  });
  it.each<[string, Reply]>([['disabled', DISABLED], ['not installed', refusal(404)], ['forbidden', refusal(403)], ['signed out', { status: 401 }]])('drops the last answer once the module is %s', async (_name, reply) => {
    for (const every of [false, true]) {
      const { app, net } = await start({ json: answer() }); await app.trading.overview(); expect(app.trading.riskLimits.get().value).toEqual(answer()); if (every) all(net, reply); else net.routes[LIMITS] = reply;
      await app.trading.overview(true).catch(() => {}); expect(app.trading.riskLimits.get().value).toBeNull();
    }
  });
  it('drops the old answer when Try again gets a definite refusal, and at a sign-out', async () => {
    const { app, net } = await start({ json: answer() }); await app.trading.overview(); net.routes[LIMITS] = { status: 503 }; await app.trading.overview(true);
    net.routes[LIMITS] = DISABLED; await app.trading.riskLimits.get().retry!().catch(() => {}); expect(app.trading.riskLimits.get().value).toBeNull();
    net.routes[LIMITS] = { json: answer() }; await app.trading.overview(true); expect(app.trading.riskLimits.get().value).toEqual(answer()); app.session.lock(); expect(app.trading.riskLimits.get().value).toBeNull();
  });
  it('is not read while the module does not answer', async () => { const { app, net } = await signedIn({ routes: { [SUMMARY]: DISABLED, [STATUS]: DISABLED } }); await app.trading.overview(); expect(net.sent(LIMITS)).toHaveLength(0); });
});

describe('Policy & change history', () => {
  const HISTORY = 'GET /trading/diagnostics/policy-history';
  const change = (changes = {}) => ({ id: 'c1', at: '2030-01-02T00:00:00Z', kind: 'module_enable', status: 'approved', detail: 'x', proposed_at: '2030-01-01T00:00:00Z', actor: 'human', actor_id: null, configured_mode: 'data_only', experiment_id: null, version: null, digest: null, ...changes });
  const lock = change({ kind: 'plan_lock', status: 'locked', actor_id: 'owner-1', configured_mode: null, experiment_id: 'exp-1', version: 2, digest: 'sha256:abc' });
  const answer = (history = {}, rest = {}) => ({ mode: 'paper', live_execution: { status: 'disabled' }, posture: { state: 'paper' }, policy: { state: 'configured', experiment_id: 'exp-1', digest: 'sha256:abc' }, kill_switch: { state: 'not_configured' },
    module: { state: 'recorded', enabled: true, revision: 3, module_version: '0.1.0', updated_at: '2030-01-02T00:00:00Z' }, history: { state: 'recorded', plan_changes: 'included', total: 2, truncated: false, changes: [lock, change()], ...history }, ...rest });
  const none = { state: 'none_recorded', total: 0, changes: [] };
  const malformed = [undefined, null, [], 'x', {}, ...['posture', 'policy', 'kill_switch', 'module', 'history'].flatMap(part => [undefined, null, [], 'x'].map(value => answer({}, { [part]: value }))),
    ...[{ state: 'other' }, { state: 'constructor', changes: [] }, { plan_changes: null }, { changes: null }, { changes: {} }, { changes: [null] }, { changes: [] }, { total: null }, { total: 1 }, { state: 'none_recorded' }, { state: 'restricted' }, { state: 'unreadable' }].map(changes => answer(changes))];
  const start = (reply: Reply) => signedIn({ routes: { [SUMMARY]: { json: summary }, [STATUS]: { json: {} }, 'GET /modules': { status: 403 }, [HISTORY]: reply } });
  const all = (net: Awaited<ReturnType<typeof start>>['net'], reply: Reply) => { for (const route of [SUMMARY, STATUS, 'GET /modules', 'GET /trading/diagnostics/risk-regime', 'GET /trading/diagnostics/promotion-readiness', 'GET /trading/diagnostics/paper-activity', 'GET /trading/diagnostics/risk-limits', HISTORY]) net.routes[route] = reply; };
  it('names the policy in force and each change in plain words', () => {
    expect(tradingPolicyHistory(answer())).toEqual({
      rows: [['Mode', 'Paper, with a locked Trading plan'], ['Active plan', 'exp-1'], ['Plan digest', 'sha256:abc'], ['Kill switch', 'Not reported here'], ['Module', 'Enabled'], ['Module revision', '3'], ['Module version', '0.1.0'], ['Module updated', '2030-01-02T00:00:00Z']],
      message: null, heads: ['When', 'Change', 'Status', 'By', 'Plan'], notes: [],
      changes: [['2030-01-02T00:00:00Z', 'Trading plan version', 'Locked', 'Human account (owner-1)', 'exp-1, version 2, sha256:abc'], ['2030-01-02T00:00:00Z', 'Enable the module (data only)', 'Approved', 'Human account', 'None']] });
  });
  it('says what another reader may not see, and how many changes there are', () => {
    const view = tradingPolicyHistory(answer({ plan_changes: 'owner_only', total: 45, truncated: true, changes: Array(20).fill(change()) }, { policy: { state: 'owner_only', experiment_id: null, digest: null } }))!;
    expect(view.rows).toContainEqual(['Active plan', 'Shown to the owner only']); expect(view.heads).toEqual(['When', 'Change', 'Status', 'By']); expect(view.changes).toHaveLength(20);
    expect(view.notes).toEqual(['Only the newest 20 of 45 changes are shown.', 'Changes of Trading plans are shown to the owner only.']);
    const restricted = tradingPolicyHistory(answer({ state: 'restricted', total: null, changes: [] }, { module: { state: 'restricted' } }))!; expect(restricted.message).toBe('This account may not read module changes, so none are shown.'); expect(restricted.rows).toContainEqual(['Module', 'Not shown to this account']);
    expect(tradingPolicyHistory(answer({ state: 'unreadable', total: null, changes: [] }))!.message).toBe('The stored changes could not be read.');
    expect(tradingPolicyHistory(answer(none))!.message).toBe('No policy or configuration changes are recorded yet.'); expect(tradingPolicyHistory(answer({ ...none, plan_changes: 'owner_only' }))!.message).toBe('No module changes are recorded yet.');
  });
  it('has no card for a malformed answer', () => { for (const value of malformed) expect(tradingPolicyHistory(value), JSON.stringify(value)).toBeNull(); });
  it.runIf(hasDesktop)('says the same as the desktop', async () => {
    const terms = await desktop('trading-terms.mjs'); expect(POLICY_HISTORY_NOTE).toBe(terms.POLICY_HISTORY_NOTE);
    const odd = [{}, change({ at: {}, kind: 'new_kind', status: '<b>', actor: 'constructor', actor_id: { a: 1 }, digest: [1], version: '2' }), ...['module_disable', 'module_configure'].map(kind => change({ kind, configured_mode: 'plan' })),
      ...['proposed', 'rejected', 'withdrawn', 'superseded'].map(status => change({ status })), ...['agent', 'system', 'unknown'].map(actor => change({ actor }))];
    for (const value of [...malformed, answer(), answer(none), answer({ ...none, plan_changes: 'owner_only' }), answer({ total: odd.length, changes: odd }), answer({ total: 25, changes: Array(25).fill(change()) }),
      ...['restricted', 'unreadable'].map(state => answer({ state, total: null, changes: [] }, { module: { state } })), ...[{}, { state: 'not_recorded' }, { state: 'recorded' }, { state: 'recorded', enabled: false, revision: 0 }].map(module => answer({}, { module })),
      ...['engaged', 'disengaged', 'unknown', null].map(state => answer({}, { kill_switch: { state } })), ...['data_only', 'not_determined', null].map(state => answer({}, { posture: { state } })),
      ...['configured', 'not_configured', 'owner_only', 'unreadable', 'not_recorded', 'other'].map(state => answer({}, { policy: { state } }))]) expect(tradingPolicyHistory(value)).toEqual(terms.tradingPolicyHistory(value));
  });
  it('explains an older server, both codes of a disabled module and a malformed answer without failing the screen', async () => {
    const { app, net } = await start(refusal(404)); await app.trading.overview(); expect(app.trading.policyHistory.get()).toMatchObject({ value: null, error: 'Policy & change history is unavailable: this server does not provide it.' });
    for (const code of ['trading_module_disabled', 'module_disabled_on_server']) {
      net.routes[HISTORY] = { json: answer() }; await app.trading.overview(true); expect(app.trading.policyHistory.get().value).toEqual(answer()); net.routes[HISTORY] = refusal(409, code); await app.trading.overview(true);
      expect(app.trading.policyHistory.get()).toMatchObject({ value: null, error: 'Policy & change history is unavailable. The Trading module is installed but not enabled on this instance.' });
    }
    net.routes[HISTORY] = { json: answer({ changes: null }) }; await app.trading.overview(true); expect(app.trading.policyHistory.get()).toMatchObject({ value: null, error: 'The control plane did not return a matching policy history record.' });
    expect(app.trading.status.get().value).toMatchObject({ state: 'available' });
  });
  it.each([503, 500, 429, 408])('keeps the last answer, marked as old, when this read or every read fails with %s', async status => {
    const old = { value: answer(), error: expect.stringMatching(/^Policy & change history is unavailable\. /), retry: expect.any(Function) };
    const { app, net } = await start({ json: answer() }); await app.trading.overview(); net.routes[HISTORY] = { status }; await app.trading.overview(true); expect(app.trading.policyHistory.get()).toMatchObject(old);
    await app.trading.policyHistory.get().retry!().catch(() => {}); expect(app.trading.policyHistory.get()).toMatchObject(old);
    all(net, { status }); await app.trading.overview(true); expect(app.trading.status.get().value).toMatchObject({ state: 'unavailable', transient: true }); expect(app.trading.policyHistory.get()).toMatchObject(old);
    net.routes[SUMMARY] = { json: summary }; net.routes[HISTORY] = { json: answer() }; await app.trading.policyHistory.get().retry!(); expect(app.trading.policyHistory.get()).toMatchObject({ value: answer(), error: null });
  });
  it.each<[string, Reply]>([['disabled', DISABLED], ['not installed', refusal(404)], ['forbidden', refusal(403)], ['signed out', { status: 401 }]])('drops the last answer once the module is %s', async (_name, reply) => {
    for (const every of [false, true]) {
      const { app, net } = await start({ json: answer() }); await app.trading.overview(); expect(app.trading.policyHistory.get().value).toEqual(answer()); if (every) all(net, reply); else net.routes[HISTORY] = reply;
      await app.trading.overview(true).catch(() => {}); expect(app.trading.policyHistory.get().value).toBeNull();
    }
  });
  it('drops the old answer when Try again gets a definite refusal, and at a sign-out', async () => {
    const { app, net } = await start({ json: answer() }); await app.trading.overview(); net.routes[HISTORY] = { status: 503 }; await app.trading.overview(true);
    net.routes[HISTORY] = DISABLED; await app.trading.policyHistory.get().retry!().catch(() => {}); expect(app.trading.policyHistory.get().value).toBeNull();
    net.routes[HISTORY] = { json: answer() }; await app.trading.overview(true); expect(app.trading.policyHistory.get().value).toEqual(answer()); app.session.lock(); expect(app.trading.policyHistory.get().value).toBeNull();
  });
  it('is not read while the module does not answer', async () => { const { app, net } = await signedIn({ routes: { [SUMMARY]: DISABLED, [STATUS]: DISABLED } }); await app.trading.overview(); expect(net.sent(HISTORY)).toHaveLength(0); });
});

describe('Paper positions & exposure', () => {
  const EXPOSURE = 'GET /trading/diagnostics/exposure';
  const limit = (state: string, value: unknown = null, used: number | null = null, headroom: number | null = null) => ({ state, limit: value, used, headroom });
  const position = (changes = {}) => ({ symbol: 'ABC', side: 'long', quantity: 4800, mark: 1.25, notional: 6000, cost_basis: null, ...changes });
  const book = (changes = {}) => ({ contestant_id: 'c1', contestant: 'alpha', state: 'recorded', problem: null, session: '2030-01-02', marked_session: '2030-01-03', unfinished_session: null, price_basis: 'adjusted_tape', synthetic: false,
    positions_total: 2, positions_without_mark: 0, gross_exposure: 7000.5, net_exposure: 4999.5, cash: 5000.5, equity: 10000, max_gross: limit('recorded', 0.8, 0.70005, 0.09995), max_position_weight: limit('not_set', null, 0.6),
    truncated: false, positions: [position(), position({ symbol: 'XYZ', side: 'short', quantity: -500.25, mark: 2, notional: -1000.5 })], record_digest: 'abc', ...changes });
  const answer = (books: unknown[] = [book()], season = {}, changes = {}) => ({ mode: 'paper', live_execution: { status: 'disabled' }, generated_at: '2030-01-03T22:00:00Z', posture: { state: 'paper' },
    latest_paper_season: { state: 'ok', problem: null, season_id: 'spring', last_recorded_at: '2030-01-03T14:00:00Z', unreadable_seasons: 0, truncated: false, contestants_total: books.length, books_truncated: false, books, ...season }, ...changes });
  const unread = { marked_session: null, positions_total: null, gross_exposure: null, cash: null, positions: [], max_gross: limit('not_recorded'), max_position_weight: limit('not_recorded'), record_digest: null };
  const none = book({ ...unread, state: 'no_paper_days', session: null, unfinished_session: '2030-01-04' }); const damaged = (problem: unknown) => book({ ...unread, state: 'damaged', problem });
  const gaps = book({ positions_total: 1, positions_without_mark: 1, gross_exposure: null, net_exposure: null, cash: null, equity: null, max_gross: limit('owner_only'), max_position_weight: limit('owner_only'), record_digest: null, positions: [position({ mark: null, notional: null })] });
  const flat = book({ positions_total: 0, positions: [], gross_exposure: 0, net_exposure: -0 });
  const short = answer([book({ positions_total: 60, truncated: true, synthetic: true, unfinished_session: '2030-01-04' })], { contestants_total: 25, books_truncated: true, unreadable_seasons: 1, truncated: true });
  const malformed: unknown[] = [undefined, null, [], 'x', {}, { mode: 'paper' }, answer([], {}, { mode: 'live' }), answer([], {}, { mode: null }), ...[null, {}, { status: 'enabled' }].map(live => answer([], {}, { live_execution: live })), answer([], {}, { posture: null }), answer([], {}, { latest_paper_season: [] }),
    answer([], { books: null }), answer([], { contestants_total: 2 }), answer([book()], { contestants_total: null }), answer([book()], { contestants_total: 0 }),
    ...[null, 'x', ...[{ state: 'other' }, { state: 'constructor' }, { price_basis: 'usd' }, { positions: null }, { positions: [null] }, { positions: [] }, { positions_total: 1 }, { positions_total: null }, { cash: '5' }, { equity: {} }, { max_gross: null }, { max_gross: limit('other') }, { max_gross: limit('recorded', '1') },
      ...[{ side: 'flat' }, { symbol: null }, { symbol: '' }, { quantity: null }, { mark: '1' }, { notional: [] }].map(change => ({ positions_total: 1, positions: [position(change)] }))].map(book)].map(item => answer([item]))];
  const start = (reply: Reply | Handler) => signedIn({ routes: { [SUMMARY]: { json: summary }, [STATUS]: { json: {} }, 'GET /modules': { status: 403 }, [EXPOSURE]: reply } });
  const all = (net: Awaited<ReturnType<typeof start>>['net'], reply: Reply) => { for (const route of [SUMMARY, STATUS, 'GET /modules', ...['risk-regime', 'promotion-readiness', 'paper-activity', 'risk-limits', 'policy-history', 'exposure'].map(name => `GET /trading/diagnostics/${name}`)]) net.routes[route] = reply; };
  it('labels every figure of a book, and its positions', () => {
    expect(tradingExposure(answer())).toEqual({ message: null, notes: [], rows: [['Mode', 'Paper, with a locked Trading plan'], ['Live execution', 'Disabled'], ['Season', 'spring'], ['Last recorded', '2030-01-03T14:00:00Z'], ['Contestants', '1']],
      books: [{ title: 'alpha: 2 open paper positions', message: null, notes: [], positions: [['ABC', 'Long', '4,800', '1.25', '6,000', 'Unavailable'], ['XYZ', 'Short', '-500.25', '2', '-1,000.5', 'Unavailable']],
        rows: [['Decided in session', '2030-01-02'], ['Marked in session', '2030-01-03'], ['Open positions', '2'], ['Gross exposure', '7,000.5'], ['Net exposure', '4,999.5'], ['Cash', '5,000.5'], ['Equity', '10,000'],
          ['Max gross exposure', '80% of equity, used 70.005%, headroom 9.995%'], ['Max position weight', 'No limit set, used 60% of equity'], ['Record digest', 'abc']] }] });
  });
  it('says unavailable for a missing figure, never 0, and hides the limits from others', () => {
    const [view] = tradingExposure(answer([gaps]))!.books; const rows = Object.fromEntries(view!.rows);
    for (const name of ['Gross exposure', 'Net exposure', 'Cash', 'Equity']) expect(rows[name]).toBe('Unavailable');
    expect(rows).toMatchObject({ 'Max gross exposure': 'Owner only', 'Max position weight': 'Owner only' }); expect(rows).not.toHaveProperty('Record digest');
    expect(view!.positions).toEqual([['ABC', 'Long', '4,800', 'Unavailable', 'Unavailable', 'Unavailable']]); expect(view!.notes).toEqual(['Positions without a recorded mark: 1. Totals that need it are unavailable.']);
  });
  it('names a flat, unstarted or damaged book and gives the last two no figures', () => {
    const books = tradingExposure(answer([flat, none, damaged('day_record_damaged')]))!.books;
    expect(books.map(({ title }) => title)).toEqual(['alpha: No open paper positions', 'alpha: No paper days', 'alpha: Damaged record']); expect(books[0]!.rows).toContainEqual(['Net exposure', '0']);
    expect(books[1]).toMatchObject({ rows: [], message: 'No completed paper day is recorded for this contestant yet.', notes: ['A later paper day (2030-01-04) was started but is not finished.'] });
    expect(books[2]).toMatchObject({ rows: [], message: 'The newest paper day (2030-01-02) cannot be used: the day file is not a completed paper day or does not match its own digest. No earlier day is shown in its place.' });
  });
  it('notes shortened lists, synthetic prices and an unfinished day', () => {
    const view = tradingExposure(short)!;
    expect(view.books[0]!.notes).toEqual(['The prices of this book are synthetic.', 'Showing the largest 2 of 60 positions. The totals cover all of them.', 'A later paper day (2030-01-04) was started but is not finished. This book is the one from before that day.']);
    expect(view.notes).toEqual(['Showing the first 1 of 25 contestants.', 'Paper seasons that could not be read: 1. One of them could be newer than this one.', 'There are more paper seasons than were checked, so a newer one could exist.']);
  });
  it('has no card for a malformed answer', () => { for (const value of malformed) expect(tradingExposure(value), JSON.stringify(value)).toBeNull(); });
  it.runIf(hasDesktop)('says the same as the desktop', async () => {
    const terms = await desktop('trading-terms.mjs'); expect(EXPOSURE_NOTE).toBe(terms.EXPOSURE_NOTE); expect(EXPOSURE_HEADS).toEqual(terms.EXPOSURE_HEADS);
    const problems = ['day_folder_unreadable', 'day_folder_too_large', 'day_file_unreadable', 'day_file_too_large', 'day_record_damaged', 'day_record_foreign', 'day_not_committed', 'book_invalid', 'some_new_problem', 'constructor', null];
    const limits = [limit('recorded', 0.5, 0.7, -0.2), limit('recorded', 0.5), limit('recorded'), limit('not_set'), limit('not_recorded'), limit('owner_only')];
    const sizes = [0.0000123, 0.00004, -0.0012, 1.005, 1234567.891, -0, 1e21].map(size => position({ quantity: size, mark: size, notional: size }));
    for (const value of [...malformed, answer(), answer([]), short, answer([flat, none, gaps, ...problems.map(damaged)]), answer(limits.map(item => book({ max_gross: item, max_position_weight: item }))), answer([book({ positions_total: sizes.length, positions: sizes })]),
      answer([book({ contestant: null, session: null, marked_session: 5 }), book({ contestant: '', contestant_id: null })]), ...['data_only', 'not_determined', null].map(state => answer([], {}, { posture: { state } })),
      ...['no_paper_runs', 'data_not_configured', 'config_invalid', 'not_installed', 'refused', 'other'].map(state => answer([], { state, problem: 'ledger_tampered', contestants_total: null }))]) expect(tradingExposure(value), JSON.stringify(value)).toEqual(terms.tradingExposure(value));
  });
  it('explains an older server, both codes of a disabled module and a malformed answer without failing the screen', async () => {
    const { app, net } = await start(refusal(404)); await app.trading.overview(); expect(app.trading.exposure.get()).toMatchObject({ value: null, error: 'Paper positions & exposure are unavailable: this server does not provide them.' });
    for (const code of ['trading_module_disabled', 'module_disabled_on_server']) {
      net.routes[EXPOSURE] = { json: answer() }; await app.trading.overview(true); expect(app.trading.exposure.get().value).toEqual(answer()); net.routes[EXPOSURE] = refusal(409, code); await app.trading.overview(true);
      expect(app.trading.exposure.get()).toMatchObject({ value: null, error: 'Paper positions & exposure are unavailable. The Trading module is installed but not enabled on this instance.' });
    }
    net.routes[EXPOSURE] = { json: answer([], {}, { mode: 'live' }) }; await app.trading.overview(true); expect(app.trading.exposure.get()).toMatchObject({ value: null, error: 'The control plane did not return a matching paper exposure record.' });
    expect(app.trading.status.get().value).toMatchObject({ state: 'available' });
  });
  it.each([503, 500, 429, 408])('keeps the last answer, marked as old, when this read or every read fails with %s', async status => {
    const old = { value: answer(), error: expect.stringMatching(/^Paper positions & exposure are unavailable\. /), retry: expect.any(Function) };
    const { app, net } = await start({ json: answer() }); await app.trading.overview(); net.routes[EXPOSURE] = { status }; await app.trading.overview(true); expect(app.trading.exposure.get()).toMatchObject(old);
    await app.trading.exposure.get().retry!().catch(() => {}); expect(app.trading.exposure.get()).toMatchObject(old);
    all(net, { status }); await app.trading.overview(true); expect(app.trading.status.get().value).toMatchObject({ state: 'unavailable', transient: true }); expect(app.trading.exposure.get()).toMatchObject(old);
    net.routes[SUMMARY] = { json: summary }; net.routes[EXPOSURE] = { json: answer() }; await app.trading.exposure.get().retry!(); expect(app.trading.exposure.get()).toMatchObject({ value: answer(), error: null });
  });
  it.each<[string, Reply]>([['disabled', DISABLED], ['not installed', refusal(404)], ['forbidden', refusal(403)], ['signed out', { status: 401 }]])('drops the last answer once the module is %s', async (_name, reply) => {
    for (const every of [false, true]) {
      const { app, net } = await start({ json: answer() }); await app.trading.overview(); expect(app.trading.exposure.get().value).toEqual(answer()); if (every) all(net, reply); else net.routes[EXPOSURE] = reply;
      await app.trading.overview(true).catch(() => {}); expect(app.trading.exposure.get().value).toBeNull();
    }
  });
  it.each<[string, Reply]>([['answer', { json: answer([book({ contestant: 'former' })]) }], ['refusal', DISABLED], ['failure', { status: 503 }]])('ignores a late %s to an earlier read, also after a project change', async (_name, late) => {
    for (const change of [() => {}, (app: Awaited<ReturnType<typeof start>>['app']) => app.workspace.select({ id: 'proj2', name: 'Other' } as never)]) {
      const waiting: ((reply: Reply) => void)[] = []; const { app } = await start(() => new Promise<Reply>(resolve => { waiting.push(resolve); }));
      const first = app.trading.overview(true).catch(() => {}); await vi.waitFor(() => expect(waiting).toHaveLength(1)); change(app);
      const second = app.trading.overview(true); await vi.waitFor(() => expect(waiting).toHaveLength(2));
      waiting[1]!({ json: answer() }); await second; waiting[0]!(late); await first; expect(app.trading.exposure.get()).toMatchObject({ value: answer(), error: null, loading: false });
    }
  });
  it('shows nothing of a former session, also when its answer is late', async () => {
    const waiting: ((reply: Reply) => void)[] = []; const { app, net } = await start({ json: answer() }); await app.trading.overview(); expect(app.trading.exposure.get().value).toEqual(answer());
    net.routes[EXPOSURE] = () => new Promise<Reply>(resolve => { waiting.push(resolve); }); const read = app.trading.overview(true).catch(() => {}); await vi.waitFor(() => expect(waiting).toHaveLength(1));
    app.session.lock(); expect(app.trading.exposure.get().value).toBeNull(); waiting[0]!({ json: answer() }); await read; expect(app.trading.exposure.get()).toMatchObject({ value: null, error: null });
  });
  it('is not read while the module does not answer', async () => { const { app, net } = await signedIn({ routes: { [SUMMARY]: DISABLED, [STATUS]: DISABLED } }); await app.trading.overview(); expect(net.sent(EXPOSURE)).toHaveLength(0); });
});

describe('Paper order & execution health', () => {
  const ORDERS = 'GET /trading/diagnostics/order-health';
  const counts = (changes = {}) => ({ submitted: 3, filled: 1, partially_filled: 1, unfilled: 1, buys: 2, sells: 1, skipped: null, blocked: null, rejected: null, ...changes });
  const noOrders = counts({ submitted: 0, filled: 0, partially_filled: 0, unfilled: 0, buys: 0, sells: 0 }); const noCounts = counts({ submitted: null, filled: null, partially_filled: null, unfilled: null, buys: null, sells: null });
  const day = (changes = {}) => ({ session: '2029-12-28', reason: 'the cut was lost', reason_truncated: false, record_digest: 'e', ...changes });
  const entrant = (changes = {}) => ({ contestant_id: 'c1', contestant: 'alpha', state: 'recorded', problem: null, problem_session: null, paper_days: 5, paper_days_truncated: false, days_without_orders: 4, last_session: '2030-01-02', last_fill_session: '2030-01-03',
    unfinished_session: null, synthetic: false, orders: counts(), guard_trimmed_days: 1, guard_interventions: 2, abandoned_days: 1, abandoned_days_truncated: false, recent_abandoned: [day()], record_digest: 'abc', ...changes });
  const answer = (contestants: unknown[] = [entrant()], season = {}, changes = {}) => ({ mode: 'paper', live_execution: { status: 'disabled' }, generated_at: '2030-01-03T22:00:00Z', posture: { state: 'paper' },
    latest_paper_season: { state: 'ok', problem: null, season_id: 'spring', last_recorded_at: '2030-01-03T14:00:00Z', unreadable_seasons: 0, truncated: false, contestants_total: contestants.length, contestants_truncated: false, contestants, ...season }, ...changes });
  const unread = { state: 'no_paper_days', paper_days: 0, days_without_orders: null, last_session: null, last_fill_session: null, synthetic: null, orders: noCounts, guard_trimmed_days: null, guard_interventions: null, abandoned_days: 0, recent_abandoned: [], record_digest: null };
  const none = entrant({ ...unread, unfinished_session: '2030-01-04' }); const givenUp = entrant({ ...unread, abandoned_days: 1, recent_abandoned: [day()] });
  const damaged = (problem: unknown, session: unknown = '2030-01-02') => entrant({ ...unread, state: 'damaged', problem, problem_session: session, paper_days: null, abandoned_days: null });
  const idle = entrant({ orders: noOrders, days_without_orders: 5, last_fill_session: null, abandoned_days: 0, recent_abandoned: [] });
  const leftOut = entrant({ ...unread, state: 'not_read', paper_days: null, paper_days_truncated: true, abandoned_days: null, abandoned_days_truncated: true });
  const partlyLeftOut = [entrant({ ...unread, state: 'not_read', paper_days: null, paper_days_truncated: true, abandoned_days: 1, recent_abandoned: [day()] }), entrant({ abandoned_days: null, abandoned_days_truncated: true, recent_abandoned: [] })];
  const gaps = entrant({ days_without_orders: null, guard_trimmed_days: null, guard_interventions: null, record_digest: null, recent_abandoned: [day({ reason: null, reason_truncated: null, record_digest: null })] });
  const short = answer([entrant({ paper_days: 30, paper_days_truncated: true, abandoned_days: 30, abandoned_days_truncated: true, synthetic: true, unfinished_session: '2030-01-04' })], { contestants_total: 25, contestants_truncated: true, unreadable_seasons: 1, truncated: true });
  const newestDays = (total: number) => answer([entrant({ paper_days: total, paper_days_truncated: true, days_without_orders: 0, abandoned_days: total, abandoned_days_truncated: true, recent_abandoned: Array.from({ length: total }, () => day()) })]);
  const malformed: unknown[] = [undefined, null, [], 'x', {}, { mode: 'paper' }, answer([], {}, { mode: 'live' }), answer([], {}, { mode: null }), ...[null, {}, { status: 'enabled' }].map(live => answer([], {}, { live_execution: live })), answer([], {}, { posture: null }), answer([], {}, { latest_paper_season: [] }),
    answer([], { contestants: null }), answer([], { contestants_total: 2 }), answer([entrant()], { contestants_total: null }), answer([entrant()], { contestants_total: 0 }),
    ...[null, 'x', ...[{ state: 'other' }, { state: 'constructor' }, { paper_days: null }, { paper_days: 0 }, { paper_days_truncated: null }, { last_session: null }, { last_fill_session: 5 }, { days_without_orders: 6 }, { guard_trimmed_days: '1' }, { guard_trimmed_days: 6 }, { guard_interventions: -1 },
      { orders: null }, { orders: noCounts }, ...[{ submitted: 4 }, { filled: 1.5 }, { buys: 3 }, { sells: '1' }, { skipped: 0 }, { blocked: 0 }, { rejected: 2 }].map(change => ({ orders: counts(change) })),
      { abandoned_days: null }, { abandoned_days: 0 }, { abandoned_days_truncated: null }, { recent_abandoned: null }, { recent_abandoned: [] }, { recent_abandoned: [null] }, ...[{ session: null }, { reason: 5 }, { reason: '' }, { reason_truncated: 'no' }].map(change => ({ recent_abandoned: [day(change)] })),
      { ...unread, paper_days: 1 }, { ...unread, state: 'not_read' }, { ...unread, state: 'not_read', paper_days: null }, { ...unread, abandoned_days: null }].map(entrant)].map(item => answer([item]))];
  const start = (reply: Reply | Handler) => signedIn({ routes: { [SUMMARY]: { json: summary }, [STATUS]: { json: {} }, 'GET /modules': { status: 403 }, [ORDERS]: reply } });
  const all = (net: Awaited<ReturnType<typeof start>>['net'], reply: Reply) => { for (const route of [SUMMARY, STATUS, 'GET /modules', ...['risk-regime', 'promotion-readiness', 'paper-activity', 'risk-limits', 'policy-history', 'exposure', 'order-health'].map(name => `GET /trading/diagnostics/${name}`)]) net.routes[route] = reply; };
  it('labels every count of a contestant, and says what is not recorded', () => {
    expect(tradingOrderHealth(answer())).toEqual({ message: null, notes: [], rows: [['Mode', 'Paper, with a locked Trading plan'], ['Live execution', 'Disabled'], ['Season', 'spring'], ['Last recorded', '2030-01-03T14:00:00Z'], ['Contestants', '1']],
      contestants: [{ title: 'alpha: 3 paper orders', message: null, notes: [], abandoned: [['2029-12-28', 'the cut was lost']],
        rows: [['Paper days read', '5'], ['Days without orders', '4'], ['Last session', '2030-01-02'], ['Last fill session', '2030-01-03'], ['Submitted', '3'], ['Filled', '1'], ['Partially filled', '1'], ['Unfilled', '1'], ['Buys', '2'], ['Sells', '1'],
          ['Skipped', 'Not recorded'], ['Blocked', 'Not recorded'], ['Rejected', 'Not recorded'], ['Days trimmed by the guard', '1'], ['Guard interventions', '2'], ['Abandoned days', '1'], ['Newest record digest', 'abc']] }] });
  });
  it('says unavailable for a missing figure, never 0, and hides the reasons from others', () => {
    const [view] = tradingOrderHealth(answer([gaps]))!.contestants; const rows = Object.fromEntries(view!.rows);
    for (const name of ['Days without orders', 'Days trimmed by the guard', 'Guard interventions']) expect(rows[name]).toBe('Unavailable');
    expect(rows).not.toHaveProperty('Newest record digest'); expect(view!.abandoned).toEqual([['2029-12-28', 'Owner only']]);
  });
  it('names a contestant without orders, without days or with a damaged day, and gives the last two no counts', () => {
    const list = tradingOrderHealth(answer([idle, none, givenUp, damaged('day_orders_invalid'), damaged('day_folder_unreadable', null)]))!.contestants;
    expect(list.map(({ title }) => title)).toEqual(['No paper orders recorded', 'No paper days', 'No paper days', 'Damaged record', 'Damaged record'].map(name => `alpha: ${name}`));
    expect(list[0]).toMatchObject({ message: 'No paper orders recorded in the days read.', abandoned: [] }); expect(list[0]!.rows).toContainEqual(['Submitted', '0']); expect(list[0]!.rows).toContainEqual(['Last fill session', 'Unavailable']);
    expect(list[1]).toMatchObject({ rows: [], message: 'No completed paper day is recorded for this contestant yet.', notes: ['A later paper day (2030-01-04) was started but is not finished.'] });
    expect(list[2]).toMatchObject({ rows: [['Abandoned days', '1']], abandoned: [['2029-12-28', 'the cut was lost']] });
    expect(list[3]).toMatchObject({ rows: [], message: 'The paper day of 2030-01-02 cannot be used: the orders in the day file are not usable. No count is shown, because one without it would be wrong.' });
    expect(list[4]!.message).toMatch(/^The record of paper days cannot be used: its folder cannot be read\./);
  });
  it('notes shortened lists, synthetic prices and an unfinished day', () => {
    const view = tradingOrderHealth(short)!;
    expect(view.contestants[0]!.notes).toEqual(['The prices of the newest paper day are synthetic.', 'The counts cover only the newest 30 paper days. There are older ones.', 'Showing the newest 1 of 30 abandoned days.', 'Only the newest 30 abandoned days were read. There are older ones.',
      'A later paper day (2030-01-04) was started but is not finished. It is not counted.']);
    expect(view.notes).toEqual(['Showing the first 1 of 25 contestants.', 'Paper seasons that could not be read: 1. One of them could be newer than this one.', 'There are more paper seasons than were checked, so a newer one could exist.']);
  });
  it('names one day in the singular and other counts in the plural', () => {
    const notes = (total: number) => tradingOrderHealth(newestDays(total))!.contestants[0]!.notes;
    expect(notes(1)).toEqual(['The counts cover only the newest 1 paper day. There are older ones.', 'Only the newest 1 abandoned day was read. There are older ones.']);
    expect(notes(2)).toEqual(['The counts cover only the newest 2 paper days. There are older ones.', 'Only the newest 2 abandoned days were read. There are older ones.']);
  });
  it('says that days were not read, never that there are none', () => {
    const [view, some, counted] = tradingOrderHealth(answer([leftOut, ...partlyLeftOut]))!.contestants;
    expect(view).toEqual({ title: 'alpha: Paper days not read', message: 'This contestant has completed paper days, but none was read, because one answer reads a limited amount of data. No count is shown.', rows: [['Abandoned days', 'Not read']], abandoned: [],
      notes: ['There are abandoned days, but none was read, because one answer reads a limited amount of data.'] });
    expect(some).toMatchObject({ title: 'alpha: Paper days not read', rows: [['Abandoned days', '1']], notes: [] }); expect(counted!.title).toBe('alpha: 3 paper orders'); expect(counted!.rows).toContainEqual(['Abandoned days', 'Not read']);
  });
  it('counts and cuts a reason by code point', () => {
    const reason = (value: string) => tradingOrderHealth(answer([entrant({ recent_abandoned: [day({ reason: value })] })]))!.contestants[0]!.abandoned[0]![1];
    expect(reason('😀'.repeat(500))).toBe('😀'.repeat(500)); expect(reason(`${'x'.repeat(499)}😀y`)).toBe(`${'x'.repeat(499)}😀… (shortened)`);
  });
  it('has no card for a malformed or contradictory answer', () => { for (const value of malformed) expect(tradingOrderHealth(value), JSON.stringify(value)).toBeNull(); });
  it.runIf(hasDesktop)('says the same as the desktop', async () => {
    const terms = await desktop('trading-terms.mjs'); expect(ORDER_HEALTH_NOTE).toBe(terms.ORDER_HEALTH_NOTE); expect(ABANDONED_HEADS).toEqual(terms.ABANDONED_HEADS);
    const problems = ['day_folder_unreadable', 'day_folder_too_large', 'day_file_unreadable', 'day_file_too_large', 'day_record_damaged', 'day_record_foreign', 'day_not_committed', 'day_orders_invalid', 'day_orders_too_many', 'some_new_problem', 'constructor', null];
    const reasons = [{ reason: 'x'.repeat(500) }, { reason: 'x'.repeat(500), reason_truncated: true }, { reason: 'x'.repeat(501) }, { reason: '😀'.repeat(500) }, { reason: '😀'.repeat(501) }, { reason: '😀'.repeat(500), reason_truncated: true }, { reason: null, reason_truncated: null }].map(change => entrant({ recent_abandoned: [day(change)] }));
    for (const value of [...malformed, answer(), answer([]), short, newestDays(1), newestDays(2), answer([idle, none, givenUp, gaps, leftOut, ...partlyLeftOut, ...problems.map(problem => damaged(problem)), damaged('day_folder_unreadable', null), ...reasons]),
      answer([entrant({ contestant: null, orders: counts({ submitted: 1, filled: 1, partially_filled: 0, unfilled: 0, buys: 1, sells: 0 }) }), entrant({ contestant: '', contestant_id: null, orders: counts({ submitted: 12345, filled: 12345, partially_filled: 0, unfilled: 0, buys: 12345, sells: 0 }) })]),
      ...['data_only', 'not_determined', null].map(state => answer([], {}, { posture: { state } })),
      ...['no_paper_runs', 'data_not_configured', 'config_invalid', 'not_installed', 'refused', 'other'].map(state => answer([], { state, problem: 'ledger_tampered', contestants_total: null }))]) expect(tradingOrderHealth(value), JSON.stringify(value)).toEqual(terms.tradingOrderHealth(value));
  });
  it('explains an older server, both codes of a disabled module and contradictory counts without failing the screen', async () => {
    const { app, net } = await start(refusal(404)); await app.trading.overview(); expect(app.trading.orderHealth.get()).toMatchObject({ value: null, error: 'Paper order & execution health is unavailable: this server does not provide it.' });
    for (const code of ['trading_module_disabled', 'module_disabled_on_server']) {
      net.routes[ORDERS] = { json: answer() }; await app.trading.overview(true); expect(app.trading.orderHealth.get().value).toEqual(answer()); net.routes[ORDERS] = refusal(409, code); await app.trading.overview(true);
      expect(app.trading.orderHealth.get()).toMatchObject({ value: null, error: 'Paper order & execution health is unavailable. The Trading module is installed but not enabled on this instance.' });
    }
    for (const orders of [counts({ submitted: 4 }), counts({ blocked: 0 })]) {
      net.routes[ORDERS] = { json: answer([entrant({ orders })]) }; await app.trading.overview(true); expect(app.trading.orderHealth.get()).toMatchObject({ value: null, error: 'The control plane did not return a matching paper order health record.' });
    }
    expect(app.trading.status.get().value).toMatchObject({ state: 'available' });
  });
  it.each([503, 500, 429, 408])('keeps the last answer, marked as old, when this read or every read fails with %s', async status => {
    const old = { value: answer(), error: expect.stringMatching(/^Paper order & execution health is unavailable\. /), retry: expect.any(Function) };
    const { app, net } = await start({ json: answer() }); await app.trading.overview(); net.routes[ORDERS] = { status }; await app.trading.overview(true); expect(app.trading.orderHealth.get()).toMatchObject(old);
    await app.trading.orderHealth.get().retry!().catch(() => {}); expect(app.trading.orderHealth.get()).toMatchObject(old);
    all(net, { status }); await app.trading.overview(true); expect(app.trading.status.get().value).toMatchObject({ state: 'unavailable', transient: true }); expect(app.trading.orderHealth.get()).toMatchObject(old);
    net.routes[SUMMARY] = { json: summary }; net.routes[ORDERS] = { json: answer() }; await app.trading.orderHealth.get().retry!(); expect(app.trading.orderHealth.get()).toMatchObject({ value: answer(), error: null });
  });
  it.each<[string, Reply]>([['disabled', DISABLED], ['not installed', refusal(404)], ['forbidden', refusal(403)], ['signed out', { status: 401 }]])('drops the last answer once the module is %s', async (_name, reply) => {
    for (const every of [false, true]) {
      const { app, net } = await start({ json: answer() }); await app.trading.overview(); expect(app.trading.orderHealth.get().value).toEqual(answer()); if (every) all(net, reply); else net.routes[ORDERS] = reply;
      await app.trading.overview(true).catch(() => {}); expect(app.trading.orderHealth.get().value).toBeNull();
    }
  });
  it.each<[string, Reply]>([['answer', { json: answer([entrant({ contestant: 'former' })]) }], ['refusal', DISABLED], ['failure', { status: 503 }]])('ignores a late %s to an earlier read, also after a project change', async (_name, late) => {
    for (const change of [() => {}, (app: Awaited<ReturnType<typeof start>>['app']) => app.workspace.select({ id: 'proj2', name: 'Other' } as never)]) {
      const waiting: ((reply: Reply) => void)[] = []; const { app } = await start(() => new Promise<Reply>(resolve => { waiting.push(resolve); }));
      const first = app.trading.overview(true).catch(() => {}); await vi.waitFor(() => expect(waiting).toHaveLength(1)); change(app);
      const second = app.trading.overview(true); await vi.waitFor(() => expect(waiting).toHaveLength(2));
      waiting[1]!({ json: answer() }); await second; waiting[0]!(late); await first; expect(app.trading.orderHealth.get()).toMatchObject({ value: answer(), error: null, loading: false });
    }
  });
  it('shows nothing of a former session, also when its answer is late', async () => {
    const waiting: ((reply: Reply) => void)[] = []; const { app, net } = await start({ json: answer() }); await app.trading.overview(); expect(app.trading.orderHealth.get().value).toEqual(answer());
    net.routes[ORDERS] = () => new Promise<Reply>(resolve => { waiting.push(resolve); }); const read = app.trading.overview(true).catch(() => {}); await vi.waitFor(() => expect(waiting).toHaveLength(1));
    app.session.lock(); expect(app.trading.orderHealth.get().value).toBeNull(); waiting[0]!({ json: answer() }); await read; expect(app.trading.orderHealth.get()).toMatchObject({ value: null, error: null });
  });
  it('is not read while the module does not answer', async () => { const { app, net } = await signedIn({ routes: { [SUMMARY]: DISABLED, [STATUS]: DISABLED } }); await app.trading.overview(); expect(net.sent(ORDERS)).toHaveLength(0); });
});

describe('Paper performance & drawdown', () => {
  const PERFORMANCE = 'GET /trading/diagnostics/performance';
  const runner = (changes = {}) => ({ contestant_id: 'c1', contestant: 'alpha', state: 'recorded', problem: null, problem_session: null, paper_days: 7, paper_days_truncated: false, budget_reached: false, last_session: '2030-01-08', marked_session: '2030-01-09', unfinished_session: null, synthetic: false,
    starting_equity: 100000, latest_equity: 104000, cumulative_return_pct: 4, max_drawdown_pct: 25, winning_days: 3, losing_days: 3, flat_days: 1, record_digest: 'abc', ...changes });
  const answer = (contestants: unknown[] = [runner()], season = {}, changes = {}) => ({ mode: 'paper', live_execution: { status: 'disabled' }, generated_at: '2030-01-03T22:00:00Z', posture: { state: 'paper' },
    latest_paper_season: { state: 'ok', problem: null, season_id: 'spring', last_recorded_at: '2030-01-03T14:00:00Z', unreadable_seasons: 0, truncated: false, contestants_total: contestants.length, contestants_truncated: false, contestants, ...season }, ...changes });
  const noCurve = { cumulative_return_pct: null, max_drawdown_pct: null, winning_days: null, losing_days: null, flat_days: null };
  const nothing = { ...noCurve, last_session: null, marked_session: null, synthetic: null, starting_equity: null, latest_equity: null, record_digest: null };
  const unstarted = { ...nothing, state: 'no_paper_days', paper_days: 0 }; const unread = { ...nothing, state: 'not_read', last_session: '2030-01-08', paper_days_truncated: true, budget_reached: true };
  const missing = { ...nothing, state: 'day_missing', paper_days: 2, last_session: '2030-01-03', missing_session: '2030-01-04' }; const gone = runner({ ...missing, paper_days: 0, last_session: null, unfinished_session: '2030-01-05' });
  const none = runner({ ...unstarted, unfinished_session: '2030-01-04' }); const one = { paper_days: 1, winning_days: 1, losing_days: 0, flat_days: 0 };
  const damaged = (problem: unknown, session: unknown = '2030-01-04') => runner({ ...nothing, state: 'damaged', problem, problem_session: session, paper_days: null });
  const partial = { ...noCurve, paper_days: 401, paper_days_truncated: true }; const gaps = runner({ starting_equity: null, latest_equity: null, marked_session: null, record_digest: null });
  const short = answer([runner({ ...partial, budget_reached: true, synthetic: true, unfinished_session: '2030-01-10' })], { contestants_total: 25, contestants_truncated: true, unreadable_seasons: 1, truncated: true });
  const malformed: unknown[] = [undefined, null, [], 'x', {}, { mode: 'paper' }, answer([], {}, { mode: 'live' }), answer([], {}, { mode: null }), ...[null, {}, { status: 'enabled' }].map(live => answer([], {}, { live_execution: live })), answer([], {}, { posture: null }), answer([], {}, { latest_paper_season: [] }),
    answer([], { contestants: null }), answer([], { contestants_total: 2 }), answer([runner()], { contestants_total: null }), answer([runner()], { contestants_total: 0 }),
    ...[null, 'x', ...[{ state: 'other' }, { state: 'constructor' }, { paper_days: null }, { paper_days: 0 }, { paper_days: 8 }, { paper_days_truncated: null }, { paper_days_truncated: true }, { budget_reached: null }, { budget_reached: true }, { last_session: null }, { marked_session: 5 }, { starting_equity: '1' }, { latest_equity: {} },
      noCurve, { cumulative_return_pct: null }, { cumulative_return_pct: '4' }, { max_drawdown_pct: null }, { max_drawdown_pct: -1 }, { winning_days: null }, { winning_days: 4 }, { flat_days: 1.5 }, { ...partial, paper_days: 1 }, { ...partial, max_drawdown_pct: 0 },
      { ...unstarted, paper_days: 1 }, { ...unstarted, paper_days_truncated: true }, { ...unread, paper_days: 0 }, { ...unread, budget_reached: false }, { ...unread, last_session: null },
      { missing_session: '2030-01-10' }, { ...unstarted, missing_session: '2030-01-10' }, { ...missing, missing_session: null }, { ...missing, last_session: null }, { ...missing, latest_equity: 104000 }, { ...missing, cumulative_return_pct: 20 }, { ...missing, paper_days_truncated: true }].map(runner)].map(item => answer([item]))];
  const start = (reply: Reply | Handler) => signedIn({ routes: { [SUMMARY]: { json: summary }, [STATUS]: { json: {} }, 'GET /modules': { status: 403 }, [PERFORMANCE]: reply } });
  const all = (net: Awaited<ReturnType<typeof start>>['net'], reply: Reply) => { for (const route of [SUMMARY, STATUS, 'GET /modules', ...['risk-regime', 'promotion-readiness', 'paper-activity', 'risk-limits', 'policy-history', 'exposure', 'order-health', 'performance'].map(name => `GET /trading/diagnostics/${name}`)]) net.routes[route] = reply; };
  it('labels every figure of a contestant, as percentages and simulated amounts', () => {
    expect(tradingPerformance(answer())).toEqual({ message: null, notes: [], rows: [['Mode', 'Paper, with a locked Trading plan'], ['Live execution', 'Disabled'], ['Season', 'spring'], ['Last recorded', '2030-01-03T14:00:00Z'], ['Contestants', '1']],
      contestants: [{ title: 'alpha: 4% return, 7 paper days', message: null, notes: [],
        rows: [['Paper days', '7'], ['Last session', '2030-01-08'], ['Marked in session', '2030-01-09'], ['Starting equity', '100,000'], ['Latest equity', '104,000'], ['Cumulative return', '4%'], ['Maximum drawdown', '25%'],
          ['Winning days', '3'], ['Losing days', '3'], ['Flat days', '1'], ['Newest record digest', 'abc']] }] });
  });
  it('says so for a missing figure, never 0, and has the digest for the owner only', () => {
    const [view, some] = tradingPerformance(answer([gaps, runner(partial)]))!.contestants; const rows = Object.fromEntries(view!.rows); const rest = Object.fromEntries(some!.rows);
    for (const name of ['Marked in session', 'Starting equity', 'Latest equity']) expect(rows[name]).toBe('Not recorded'); expect(rows).not.toHaveProperty('Newest record digest');
    for (const name of ['Cumulative return', 'Maximum drawdown', 'Winning days', 'Losing days', 'Flat days']) expect(rest[name]).toBe('Not shown'); expect(rest['Latest equity']).toBe('104,000');
    expect(some).toMatchObject({ title: 'alpha: Return not shown, 401 paper days', notes: ['Only the newest of 401 paper days was read, because there are more paper days than one answer reads. The return, the drawdown and the winning, losing and flat days need every day, so they are not shown.'] });
  });
  it('names a contestant without days, with unread days or with a damaged day, and gives them no figures', () => {
    const list = tradingPerformance(answer([none, runner(unread), damaged('day_chain_broken'), damaged('day_folder_unreadable', null)]))!.contestants;
    expect(list[0]).toEqual({ title: 'alpha: No paper days', message: 'No completed paper day is recorded for this contestant yet.', rows: [], notes: ['A later paper day (2030-01-04) was started but is not finished.'] });
    expect(list[1]).toEqual({ title: 'alpha: Paper days not read', message: 'This contestant has 7 completed paper days, but none was read, because one answer reads a limited amount of data. No figure is shown.', rows: [['Paper days', '7'], ['Last session', '2030-01-08']], notes: [] });
    expect(list[2]).toEqual({ title: 'alpha: Damaged record', message: 'The paper day of 2030-01-04 cannot be used: it does not follow the paper day recorded before it, so a day file is missing or was replaced. No figure is shown, because one without it would be wrong.', rows: [], notes: [] });
    expect(list[3]!.message).toMatch(/^The record of paper days cannot be used: its folder cannot be read\./);
  });
  it('says plainly that the newest paper day has no file, and shows no older figure', () => {
    const [some, all] = tradingPerformance(answer([runner(missing), gone]))!.contestants;
    const message = "The season's ledger has an entry for 2030-01-04, but there is no paper day file for it: the file is missing, or that day was not run as a paper day. So the latest equity is not known, and no figure is shown.";
    expect(some).toEqual({ title: 'alpha: Paper day missing', message, rows: [['Paper days', '2'], ['Last session', '2030-01-03']], notes: [] });
    expect(all).toEqual({ title: 'alpha: Paper day missing', message, rows: [], notes: ['A later paper day (2030-01-05) was started but is not finished.'] });
  });
  it('notes what was left out, synthetic prices and an unfinished day', () => {
    const view = tradingPerformance(short)!;
    expect(view.contestants[0]!.notes).toEqual(['The prices of the newest paper day are synthetic.', 'Only the newest of 401 paper days was read, because one answer reads a limited amount of data. The return, the drawdown and the winning, losing and flat days need every day, so they are not shown.',
      'A later paper day (2030-01-10) was started but is not finished. It is not counted.']);
    expect(view.notes).toEqual(['Showing the first 1 of 25 contestants.', 'Paper seasons that could not be read: 1. One of them could be newer than this one.', 'There are more paper seasons than were checked, so a newer one could exist.']);
  });
  it('names one day in the singular and other counts in the plural', () => {
    const [first, second, third, fourth] = tradingPerformance(answer([runner(one), runner({ ...one, paper_days: 2, flat_days: 1 }), runner({ ...unread, paper_days: 1 }), runner({ ...unread, paper_days: 2 })]))!.contestants;
    expect(first!.title).toBe('alpha: 4% return, 1 paper day'); expect(second!.title).toBe('alpha: 4% return, 2 paper days'); expect(third!.message).toContain('has 1 completed paper day, but it was not read'); expect(fourth!.message).toContain('has 2 completed paper days, but none was read');
  });
  it('has no card for a malformed or contradictory answer', () => { for (const value of malformed) expect(tradingPerformance(value), JSON.stringify(value)).toBeNull(); });
  it.runIf(hasDesktop)('says the same as the desktop', async () => {
    const terms = await desktop('trading-terms.mjs'); expect(PERFORMANCE_NOTE).toBe(terms.PERFORMANCE_NOTE);
    const problems = ['day_folder_unreadable', 'day_folder_too_large', 'day_file_unreadable', 'day_file_too_large', 'day_record_damaged', 'day_record_foreign', 'day_not_committed', 'day_chain_broken', 'book_invalid', 'some_new_problem', 'constructor', null];
    const sizes = [-20, 5.004, 1234.567, 0.00123, 0, -0, -2e-13, 1e21].map(size => runner({ cumulative_return_pct: size, max_drawdown_pct: Math.abs(size), latest_equity: size }));
    for (const value of [...malformed, answer(), answer([]), short, answer([none, gaps, runner(missing), gone, runner(one), runner(unread), runner({ ...unread, paper_days: 1 }), runner(partial), ...sizes, ...problems.map(problem => damaged(problem)), damaged('day_folder_unreadable', null)]),
      answer([runner({ contestant: null }), runner({ contestant: '', contestant_id: null })]), ...['data_only', 'not_determined', null].map(state => answer([], {}, { posture: { state } })),
      ...['no_paper_runs', 'data_not_configured', 'config_invalid', 'not_installed', 'refused', 'other'].map(state => answer([], { state, problem: 'ledger_tampered', contestants_total: null }))]) expect(tradingPerformance(value), JSON.stringify(value)).toEqual(terms.tradingPerformance(value));
  });
  it('explains an older server, both codes of a disabled module and contradictory figures without failing the screen', async () => {
    const { app, net } = await start(refusal(404)); await app.trading.overview(); expect(app.trading.performance.get()).toMatchObject({ value: null, error: 'Paper performance & drawdown are unavailable: this server does not provide them.' });
    for (const code of ['trading_module_disabled', 'module_disabled_on_server']) {
      net.routes[PERFORMANCE] = { json: answer() }; await app.trading.overview(true); expect(app.trading.performance.get().value).toEqual(answer()); net.routes[PERFORMANCE] = refusal(409, code); await app.trading.overview(true);
      expect(app.trading.performance.get()).toMatchObject({ value: null, error: 'Paper performance & drawdown are unavailable. The Trading module is installed but not enabled on this instance.' });
    }
    net.routes[PERFORMANCE] = { json: answer([runner({ winning_days: 4 })]) }; await app.trading.overview(true); expect(app.trading.performance.get()).toMatchObject({ value: null, error: 'The control plane did not return a matching paper performance record.' });
    expect(app.trading.status.get().value).toMatchObject({ state: 'available' });
  });
  it('changes nothing when the read is cancelled', async () => {
    const { app, net } = await start({ json: answer() }); await app.trading.overview(); const before = app.trading.performance.get(); expect(before.value).toEqual(answer());
    const waiting: unknown[] = []; net.routes[PERFORMANCE] = () => new Promise<Reply>(() => { waiting.push(null); }); const controller = new AbortController();
    const read = app.trading.overview(true, controller.signal).catch(() => {}); await vi.waitFor(() => expect(waiting).toHaveLength(1)); controller.abort(); await read;
    expect(app.trading.performance.get()).toMatchObject({ value: answer(), error: null, retry: null, loading: false });
  });
  it.each([503, 500, 429, 408])('keeps the last answer, marked as old, when this read or every read fails with %s', async status => {
    const old = { value: answer(), error: expect.stringMatching(/^Paper performance & drawdown are unavailable\. /), retry: expect.any(Function) };
    const { app, net } = await start({ json: answer() }); await app.trading.overview(); net.routes[PERFORMANCE] = { status }; await app.trading.overview(true); expect(app.trading.performance.get()).toMatchObject(old);
    await app.trading.performance.get().retry!().catch(() => {}); expect(app.trading.performance.get()).toMatchObject(old);
    all(net, { status }); await app.trading.overview(true); expect(app.trading.status.get().value).toMatchObject({ state: 'unavailable', transient: true }); expect(app.trading.performance.get()).toMatchObject(old);
    net.routes[SUMMARY] = { json: summary }; net.routes[PERFORMANCE] = { json: answer() }; await app.trading.performance.get().retry!(); expect(app.trading.performance.get()).toMatchObject({ value: answer(), error: null });
  });
  it.each<[string, Reply]>([['disabled', DISABLED], ['not installed', refusal(404)], ['forbidden', refusal(403)], ['signed out', { status: 401 }]])('drops the last answer once the module is %s', async (_name, reply) => {
    for (const every of [false, true]) {
      const { app, net } = await start({ json: answer() }); await app.trading.overview(); expect(app.trading.performance.get().value).toEqual(answer()); if (every) all(net, reply); else net.routes[PERFORMANCE] = reply;
      await app.trading.overview(true).catch(() => {}); expect(app.trading.performance.get().value).toBeNull();
    }
  });
  it.each<[string, Reply]>([['answer', { json: answer([runner({ contestant: 'former' })]) }], ['refusal', DISABLED], ['failure', { status: 503 }]])('ignores a late %s to an earlier read, also after a project change', async (_name, late) => {
    for (const change of [() => {}, (app: Awaited<ReturnType<typeof start>>['app']) => app.workspace.select({ id: 'proj2', name: 'Other' } as never)]) {
      const waiting: ((reply: Reply) => void)[] = []; const { app } = await start(() => new Promise<Reply>(resolve => { waiting.push(resolve); }));
      const first = app.trading.overview(true).catch(() => {}); await vi.waitFor(() => expect(waiting).toHaveLength(1)); change(app);
      const second = app.trading.overview(true); await vi.waitFor(() => expect(waiting).toHaveLength(2));
      waiting[1]!({ json: answer() }); await second; waiting[0]!(late); await first; expect(app.trading.performance.get()).toMatchObject({ value: answer(), error: null, loading: false });
    }
  });
  it('shows nothing of a former session, also when its answer is late', async () => {
    const waiting: ((reply: Reply) => void)[] = []; const { app, net } = await start({ json: answer() }); await app.trading.overview(); expect(app.trading.performance.get().value).toEqual(answer());
    net.routes[PERFORMANCE] = () => new Promise<Reply>(resolve => { waiting.push(resolve); }); const read = app.trading.overview(true).catch(() => {}); await vi.waitFor(() => expect(waiting).toHaveLength(1));
    app.session.lock(); expect(app.trading.performance.get().value).toBeNull(); waiting[0]!({ json: answer() }); await read; expect(app.trading.performance.get()).toMatchObject({ value: null, error: null });
  });
  it('is not read while the module does not answer', async () => { const { app, net } = await signedIn({ routes: { [SUMMARY]: DISABLED, [STATUS]: DISABLED } }); await app.trading.overview(); expect(net.sent(PERFORMANCE)).toHaveLength(0); });
});

describe('Paper contestants & promotion readiness', () => {
  const CONTESTANTS = 'GET /trading/diagnostics/contestants'; const liveOff = { state: 'disabled', detail: 'Live promotion is disabled.' };
  const gatesWith = (states: Record<string, string> = {}) => ['primary_comparison', 'coverage', 'scored_sessions', 'drawdown', 'stop_monitors', 'planned_test'].map(gate => ({ gate, state: states[gate] ?? 'passed', detail: `Detail of ${gate}.`, value: null, required: null, recorded_at: null }));
  const because = (code: string, effect = 'blocks', detail: string | null = `Detail of ${code}.`) => ({ effect, code, detail });
  const eligible = { state: 'eligible', reasons: [] as unknown[], gates: gatesWith(), live_promotion: liveOff };
  const held = { state: 'blocked', reasons: [because('coverage'), because('drawdown', 'unknown')], gates: gatesWith({ coverage: 'failed', drawdown: 'not_recorded' }), live_promotion: liveOff };
  const undecided = { state: 'not_determined', reasons: [because('drawdown', 'unknown')], gates: gatesWith({ drawdown: 'not_recorded' }), live_promotion: liveOff };
  const capped = { ...eligible, state: 'blocked', reasons: [because('data_only', 'blocks', 'The module runs data only.')] };
  const member = (changes = {}) => ({ contestant_id: 'c1', contestant: 'alpha', state: 'active', problem: null, problem_session: null, completed_days: 7, abandoned_days: 1, pending_days: 0, missing_days: 0, last_session: '2030-01-08', last_abandoned_session: '2030-01-03', unfinished_session: null, missing_session: null,
    last_entry_session: '2030-01-08', last_entry_at: '2030-01-08T14:00:00Z', days_verified: 8, verification_truncated: false, budget_reached: false, record_digest: 'abc', promotion: held as unknown, ...changes });
  const noDays = { completed_days: 0, abandoned_days: 0, last_session: null, last_abandoned_session: null, days_verified: 0, record_digest: null };
  const fresh = { ...noDays, state: 'waiting_on_paper_day', last_entry_session: null, last_entry_at: null }; const waitingDay = { state: 'waiting_on_paper_day', pending_days: 1, unfinished_session: '2030-01-09' };
  const missing = { state: 'day_missing', missing_days: 2, missing_session: '2030-01-09', days_verified: 0, verification_truncated: true, record_digest: null };
  const givenUp = { state: 'abandoned', last_abandoned_session: '2030-01-09' }; const unread = { state: 'not_read', days_verified: 0, verification_truncated: true, budget_reached: true, record_digest: null };
  const damaged = (problem: unknown, session: unknown = '2030-01-04') => ({ state: 'damaged', problem, problem_session: session, completed_days: null, abandoned_days: null, pending_days: null, missing_days: null, last_session: null, last_abandoned_session: null, days_verified: null, record_digest: null });
  const one = { completed_days: 1, abandoned_days: 0, last_abandoned_session: null, days_verified: 1 };
  /** The overall posture and counts follow from the contestants, unless `promotion` changes them. */
  const answer = (contestants: unknown[] = [member()], season = {}, changes = {}, promotion = {}) => {
    const counted = (name: string) => contestants.filter(item => (item as { promotion?: { state?: string } } | null)?.promotion?.state === name).length; const ready = counted('eligible') > 0;
    return { mode: 'paper', live_execution: { status: 'disabled' }, generated_at: '2030-01-03T22:00:00Z', posture: { state: 'paper' }, live_approval: { state: 'none' },
      promotion: { state: ready ? 'eligible' : 'blocked', summary: 'The plain summary. Live promotion is disabled.', reasons: ready ? [] : [because('every_contestant_blocked')], contestants_eligible: counted('eligible'), contestants_blocked: counted('blocked'), contestants_not_determined: counted('not_determined'), live_promotion: liveOff, ...promotion },
      latest_paper_season: { state: 'ok', problem: null, season_id: 'spring', last_recorded_at: '2030-01-03T14:00:00Z', unreadable_seasons: 0, truncated: false, contestants_total: contestants.length, contestants_truncated: false, contestants, ...season }, ...changes };
  };
  const nobody = { contestants_eligible: null, contestants_blocked: null, contestants_not_determined: null };
  const unusable = ['no_paper_runs', 'data_not_configured', 'config_invalid', 'not_installed', 'refused', 'other'].map(state => answer([], { state, problem: 'ledger_tampered', contestants_total: null }, {}, { ...nobody, reasons: [because(state)] }));
  const short = answer([member()], { contestants_total: 25, contestants_truncated: true, unreadable_seasons: 1, truncated: true }, {}, { contestants_blocked: 25 });
  const posture = (base: object, changes: object) => ({ promotion: { ...base, ...changes } });
  const malformed: unknown[] = [undefined, null, [], 'x', {}, { mode: 'paper' }, answer([], {}, { mode: 'live' }), ...[null, {}, { status: 'enabled' }].map(live => answer([], {}, { live_execution: live })), ...[null, {}, { state: 'granted' }].map(approval => answer([], {}, { live_approval: approval })), answer([], {}, { posture: null }), answer([], {}, { promotion: null }), answer([], {}, { latest_paper_season: [] }),
    ...[{ state: 'other' }, { state: 'constructor' }, { summary: null }, { live_promotion: null }, { live_promotion: { state: 'enabled' } }, { reasons: null }, { reasons: [] }, { reasons: [null] }, { reasons: [because('x', 'other')] }, { reasons: [because('x', 'unknown')] }, { state: 'not_determined' }, { state: 'eligible', reasons: [] },
      { contestants_blocked: null }, { contestants_blocked: '1' }, { contestants_blocked: 2 }, { contestants_blocked: 0, contestants_not_determined: 1 }].map(changes => answer([member()], {}, {}, changes)),
    answer([member({ promotion: eligible })], {}, { posture: { state: 'data_only' } }), answer([member({ promotion: eligible })], { unreadable_seasons: 1 }), answer([member({ promotion: eligible })], { truncated: true }),
    answer([], { contestants: null }), answer([], { contestants_total: 2 }, {}, { contestants_blocked: 2 }), answer([member()], { contestants_total: null }), answer([member()], { contestants_total: 0 }),
    ...[null, 'x', ...[{ state: 'other' }, { state: 'constructor' }, { completed_days: null }, { completed_days: '7' }, { completed_days: 1.5 }, { completed_days: -1 }, { abandoned_days: null }, { pending_days: null }, { missing_days: null }, { pending_days: 1 }, { missing_days: 1, missing_session: '2030-01-09' }, { last_session: null }, { last_session: 5 }, { last_entry_at: 5 }, { record_digest: 5 },
      { days_verified: null }, { days_verified: 9 }, { days_verified: 7 }, { days_verified: 0, verification_truncated: true, budget_reached: true }, { verification_truncated: null }, { verification_truncated: true }, { budget_reached: null }, { budget_reached: true },
      noDays, { ...waitingDay, pending_days: 0, unfinished_session: null }, { ...missing, missing_days: 0, missing_session: null }, { ...missing, missing_session: null }, { ...givenUp, abandoned_days: 0, last_abandoned_session: null, days_verified: 7 }, { ...unread, budget_reached: false }, { ...damaged('day_record_damaged'), completed_days: 0 }, { ...damaged('day_record_damaged'), last_session: '2030-01-08' },
      { promotion: null }, posture(held, { state: 'eligible' }), posture(held, { state: 'not_determined' }), posture(held, { live_promotion: { state: 'enabled' } }), posture(held, { reasons: [] }), posture(held, { gates: null }), posture(held, { gates: held.gates.slice(1) }), posture(held, { gates: [...held.gates.slice(1), held.gates[1]] }), posture(held, { gates: gatesWith({ coverage: 'other' }) }), posture(eligible, { gates: gatesWith({ drawdown: 'not_recorded' }) })].map(member)].map(item => answer([item]))];
  const start = (reply: Reply | Handler) => signedIn({ routes: { [SUMMARY]: { json: summary }, [STATUS]: { json: {} }, 'GET /modules': { status: 403 }, [CONTESTANTS]: reply } });
  const all = (net: Awaited<ReturnType<typeof start>>['net'], reply: Reply) => { for (const route of [SUMMARY, STATUS, 'GET /modules', ...['risk-regime', 'promotion-readiness', 'paper-activity', 'risk-limits', 'policy-history', 'exposure', 'order-health', 'performance', 'contestants'].map(name => `GET /trading/diagnostics/${name}`)]) net.routes[route] = reply; };
  it('labels the paper days and the promotion posture of a contestant', () => {
    expect(tradingContestants(answer())).toEqual({ summary: 'The plain summary. Live promotion is disabled.', reasons: ['Detail of every_contestant_blocked.'], message: null, notes: [],
      rows: [['Mode', 'Paper, with a locked Trading plan'], ['Live execution', 'Disabled'], ['Live promotion', 'Disabled'], ['Promotion readiness', 'Blocked'], ['Season', 'spring'], ['Last recorded', '2030-01-03T14:00:00Z'], ['Contestants', '1'], ['Promotion by contestant', '1 contestant: 0 eligible on paper record, 1 blocked, 0 not determined']],
      contestants: [{ title: 'alpha: Active, 7 completed paper days. Promotion: Blocked', message: null, notes: [], reasons: ['Coverage: Detail of coverage.', 'Drawdown: Detail of drawdown.'],
        rows: [['Completed paper days', '7'], ['Abandoned paper days', '1'], ['Pending paper days', '0'], ['Missing paper days', '0'], ['Latest completed session', '2030-01-08'], ['Latest ledger entry', '2030-01-08'], ['Ledger entry recorded', '2030-01-08T14:00:00Z'], ['Paper-day files verified', '8 of 8'],
          ['Promotion posture', 'Blocked'], ['Promotion gates passed', '4 of 6'], ['Live promotion', 'Disabled'], ['Newest record digest', 'abc']] }] });
  });
  it('names every status, and never shows an unknown count as 0', () => {
    const list = tradingContestants(answer([member(), fresh, waitingDay, missing, givenUp, unread, damaged('day_chain_broken')].map(member)))!.contestants;
    expect(list.map(({ title }) => title.replace(/^alpha: |[,.].*$/g, ''))).toEqual(['Active', 'Waiting on paper day', 'Waiting on paper day', 'Paper day missing', 'Abandoned', 'Paper days not read', 'Damaged record']);
    const rows = Object.fromEntries(list[6]!.rows); for (const name of ['Completed paper days', 'Abandoned paper days', 'Pending paper days', 'Missing paper days', 'Latest completed session', 'Paper-day files verified']) expect(rows[name]).toBe('Not shown');
    expect(rows['Latest ledger entry']).toBe('2030-01-08'); expect(rows).not.toHaveProperty('Newest record digest'); expect(Object.fromEntries(list[1]!.rows)).toMatchObject({ 'Completed paper days': '0', 'Latest completed session': 'Not recorded', 'Latest ledger entry': 'Not recorded' });
    expect(list[6]!.message).toMatch(/^The paper day of 2030-01-04 cannot be used: it does not follow/); expect(list[3]!.notes).toEqual(['No paper-day file was read, because a paper day is missing.']);
  });
  it('shows a posture that differs from the paper days beside them, and says what it is judged by', () => {
    const view = tradingContestants(answer([member({ ...damaged('day_record_damaged'), promotion: eligible }), member({ promotion: undecided })]))!;
    expect(view.contestants[0]).toMatchObject({ title: 'alpha: Damaged record. Promotion: Eligible on paper record', notes: ['Eligible is judged by the season ledger only. It does not mean that the paper-day files are in order.'] }); expect(view.contestants[1]!.title).toContain('Promotion: Not determined');
    expect(Object.fromEntries(view.rows)).toMatchObject({ 'Live promotion': 'Disabled', 'Promotion by contestant': '2 contestants: 1 eligible on paper record, 0 blocked, 1 not determined' });
  });
  it('names one day in the singular and other counts in the plural', () => {
    const [first, second, third, fourth] = tradingContestants(answer([one, { ...one, completed_days: 2, days_verified: 2 }, { ...one, ...unread }, unread].map(member)))!.contestants;
    expect(first!.title).toContain('1 completed paper day.'); expect(second!.title).toContain('2 completed paper days.'); expect(third!.message).toContain('has 1 completed or abandoned paper day, but it was not read'); expect(fourth!.message).toContain('has 8 completed or abandoned paper days, but none was read');
  });
  it('notes what was left out', () => {
    expect(tradingContestants(short)!.notes).toEqual(['Showing the first 1 of 25 contestants.', 'Paper seasons that could not be read: 1. One of them could be newer than this one.', 'There are more paper seasons than were checked, so a newer one could exist.']);
  });
  it('has no card for a malformed or contradictory answer', () => { for (const value of malformed) expect(tradingContestants(value), JSON.stringify(value)).toBeNull(); });
  it.runIf(hasDesktop)('says the same as the desktop', async () => {
    const terms = await desktop('trading-terms.mjs'); expect(CONTESTANTS_NOTE).toBe(terms.CONTESTANTS_NOTE);
    const problems = ['day_folder_unreadable', 'day_folder_too_large', 'day_file_unreadable', 'day_file_too_large', 'day_record_damaged', 'day_record_foreign', 'day_not_committed', 'day_chain_broken', 'some_new_problem', 'constructor', null];
    const partial = { days_verified: 1, verification_truncated: true };
    const sound = [answer(), answer([]), short, ...unusable, answer([one, fresh, waitingDay, missing, givenUp, { ...givenUp, pending_days: 1, unfinished_session: '2030-01-08' }, unread, { ...one, ...unread }, partial, { ...partial, budget_reached: true }, { days_verified: 2, verification_truncated: true }, { promotion: undecided }, { promotion: capped }, { record_digest: null }, { completed_days: 1234, days_verified: 1235 },
      { contestant: null }, { contestant: '', contestant_id: null }, posture(undecided, { reasons: [because('drawdown', 'unknown', null), because('some_code', 'unknown', null)] }), ...problems.map(problem => damaged(problem)), damaged('day_folder_unreadable', null)].map(member)),
      answer([missing, unread, damaged('day_record_damaged'), {}].map(changes => member({ ...changes, promotion: eligible }))), ...['data_only', 'not_determined', null].map(state => answer([], {}, { posture: { state } }))];
    for (const value of sound) expect(tradingContestants(value), JSON.stringify(value)).not.toBeNull();
    for (const value of [...malformed, ...sound]) expect(tradingContestants(value), JSON.stringify(value)).toEqual(terms.tradingContestants(value));
  });
  it('explains an older server, both codes of a disabled module and a contradictory answer without failing the screen', async () => {
    const { app, net } = await start(refusal(404)); await app.trading.overview(); expect(app.trading.contestants.get()).toMatchObject({ value: null, error: 'Paper contestants & promotion readiness are unavailable: this server does not provide them.' });
    for (const code of ['trading_module_disabled', 'module_disabled_on_server']) {
      net.routes[CONTESTANTS] = { json: answer() }; await app.trading.overview(true); expect(app.trading.contestants.get().value).toEqual(answer()); net.routes[CONTESTANTS] = refusal(409, code); await app.trading.overview(true);
      expect(app.trading.contestants.get()).toMatchObject({ value: null, error: 'Paper contestants & promotion readiness are unavailable. The Trading module is installed but not enabled on this instance.' });
    }
    net.routes[CONTESTANTS] = { json: answer([member({ days_verified: 9 })]) }; await app.trading.overview(true); expect(app.trading.contestants.get()).toMatchObject({ value: null, error: 'The control plane did not return a matching paper contestants record.' });
    expect(app.trading.status.get().value).toMatchObject({ state: 'available' });
  });
  it('changes nothing when the read is cancelled', async () => {
    const { app, net } = await start({ json: answer() }); await app.trading.overview(); expect(app.trading.contestants.get().value).toEqual(answer());
    const waiting: unknown[] = []; net.routes[CONTESTANTS] = () => new Promise<Reply>(() => { waiting.push(null); }); const controller = new AbortController();
    const read = app.trading.overview(true, controller.signal).catch(() => {}); await vi.waitFor(() => expect(waiting).toHaveLength(1)); controller.abort(); await read;
    expect(app.trading.contestants.get()).toMatchObject({ value: answer(), error: null, retry: null, loading: false });
  });
  it.each([503, 500, 429, 408])('keeps the last answer, marked as old, when this read or every read fails with %s', async status => {
    const old = { value: answer(), error: expect.stringMatching(/^Paper contestants & promotion readiness are unavailable\. /), retry: expect.any(Function) };
    const { app, net } = await start({ json: answer() }); await app.trading.overview(); net.routes[CONTESTANTS] = { status }; await app.trading.overview(true); expect(app.trading.contestants.get()).toMatchObject(old);
    await app.trading.contestants.get().retry!().catch(() => {}); expect(app.trading.contestants.get()).toMatchObject(old);
    all(net, { status }); await app.trading.overview(true); expect(app.trading.status.get().value).toMatchObject({ state: 'unavailable', transient: true }); expect(app.trading.contestants.get()).toMatchObject(old);
    net.routes[SUMMARY] = { json: summary }; net.routes[CONTESTANTS] = { json: answer() }; await app.trading.contestants.get().retry!(); expect(app.trading.contestants.get()).toMatchObject({ value: answer(), error: null });
  });
  it.each<[string, Reply]>([['disabled', DISABLED], ['not installed', refusal(404)], ['forbidden', refusal(403)], ['signed out', { status: 401 }]])('drops the last answer once the module is %s', async (_name, reply) => {
    for (const every of [false, true]) {
      const { app, net } = await start({ json: answer() }); await app.trading.overview(); expect(app.trading.contestants.get().value).toEqual(answer()); if (every) all(net, reply); else net.routes[CONTESTANTS] = reply;
      await app.trading.overview(true).catch(() => {}); expect(app.trading.contestants.get().value).toBeNull();
    }
  });
  it.each<[string, Reply]>([['answer', { json: answer([member({ contestant: 'former' })]) }], ['refusal', DISABLED], ['failure', { status: 503 }]])('ignores a late %s to an earlier read, also after a project change', async (_name, late) => {
    for (const change of [() => {}, (app: Awaited<ReturnType<typeof start>>['app']) => app.workspace.select({ id: 'proj2', name: 'Other' } as never)]) {
      const waiting: ((reply: Reply) => void)[] = []; const { app } = await start(() => new Promise<Reply>(resolve => { waiting.push(resolve); }));
      const first = app.trading.overview(true).catch(() => {}); await vi.waitFor(() => expect(waiting).toHaveLength(1)); change(app);
      const second = app.trading.overview(true); await vi.waitFor(() => expect(waiting).toHaveLength(2));
      waiting[1]!({ json: answer() }); await second; waiting[0]!(late); await first; expect(app.trading.contestants.get()).toMatchObject({ value: answer(), error: null, loading: false });
    }
  });
  it('shows nothing of a former session, also when its answer is late', async () => {
    const waiting: ((reply: Reply) => void)[] = []; const { app, net } = await start({ json: answer() }); await app.trading.overview(); expect(app.trading.contestants.get().value).toEqual(answer());
    net.routes[CONTESTANTS] = () => new Promise<Reply>(resolve => { waiting.push(resolve); }); const read = app.trading.overview(true).catch(() => {}); await vi.waitFor(() => expect(waiting).toHaveLength(1));
    app.session.lock(); expect(app.trading.contestants.get().value).toBeNull(); waiting[0]!({ json: answer() }); await read; expect(app.trading.contestants.get()).toMatchObject({ value: null, error: null });
  });
  it('is not read while the module does not answer', async () => { const { app, net } = await signedIn({ routes: { [SUMMARY]: DISABLED, [STATUS]: DISABLED } }); await app.trading.overview(); expect(net.sent(CONTESTANTS)).toHaveLength(0); });
});

import { describe, expect, it } from 'vitest';
import type { TradingSurface } from '../../src/features/trading/controller';
import { TRADING_TEXT, type TradingState } from '../../src/features/trading/detect';
import { DATA_SETUP, tradingDataProblem, tradingIssues, tradingSetup } from '../../src/features/trading/setup';
import { pageView, studyProblem, tableOf } from '../../src/features/trading/model';
import { INSPECTIONS, POSTURE, PREVIEW_SCENARIOS, RANKINGS, TRADING_REFUSAL_CODES, tradingRefusalText } from '../../src/features/trading/terms';
import { desktop, hasDesktop } from '../desktop';
import { signedIn, type Reply } from '../fakes';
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
  it.skipIf(!hasDesktop)('judges the setup exactly as the desktop does', async () => {
    const terms = await desktop('trading-terms.mjs'); const sources = [{ connector_id: 'trading.vendor', configured: true }];
    for (const [code, text] of Object.entries(DATA_SETUP)) expect(text, code).toEqual(terms.DATA_SETUP[code]);
    const issues = ['data_not_configured', 'data_invalid', 'plan_none', 'plan_no_trading_extension', 'plan_unreadable', 'kill_switch_not_configured', 'kill_switch_unknown', 'kill_switch_engaged', 'plugin_failed', 'connector_unavailable', 'archive_missing', 'archive_unreadable', 'archive_manifest_missing', 'custody_new', 'A b']
      .map((code, index) => ({ severity: index % 2 ? 'info' : 'warning', code, subject: index % 3 ? 'vendor_data' : 'trading.vendor' }));
    for (const config of ['configured', 'not_configured', 'invalid', 'other']) for (const plan of ['locked', 'none', 'no_trading_extension', 'unreadable', 'other']) for (const state of ['engaged', 'disengaged', 'not_configured', 'other']) for (const listed of [sources, []]) {
      const value = { health: 'ok', issues, vendor_data: { config, sources: listed }, posture: { plan }, kill_switch: { state } };
      expect(tradingSetup(value)).toEqual(terms.tradingSetup(value)); expect(tradingDataProblem(value)).toBe(terms.tradingDataProblem(value));
      expect(tradingSetup(value).ready).toBe(config === 'configured' && plan === 'locked' && listed.length > 0);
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

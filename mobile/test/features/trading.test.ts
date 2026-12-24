import { describe, expect, it } from 'vitest';
import { TRADING_TEXT, type TradingState } from '../../src/features/trading/detect';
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
    const calls = net.calls.slice(before); expect(calls).toHaveLength(11); for (const call of calls) { expect(call.method).toBe('GET'); expect(call.path).toMatch(/^\/(modules$|trading\/data\/secmaster\/(status|audit|review|policies|proposals|universe|resolve|securities))/); } expect(net.sent(ARCHIVE)).toHaveLength(0);
  });
  it('explains refusals in fixed sentences', async () => { const { app, net } = await setup({ json: {} }); const reply = (code: string) => ({ status: 409, json: { code, detail: 'internal path' } }); net.routes[ARCHIVE] = reply('archive_status_busy'); await expect(app.trading.readArchive()).rejects.toThrow('Another archive status read'); net.routes['GET /trading/data/secmaster/universe'] = reply('sealed_window_refused'); await expect(app.trading.universe('2026-01-02')).rejects.toThrow('sealed evaluation window'); expect(app.trading.view.get().error).not.toContain('internal path'); });
  it('allows the archive read two minutes', async () => { const { app, net, clock } = await setup({ json: {} }); net.routes[ARCHIVE] = () => new Promise(() => {}); const outcome = expect(app.trading.readArchive()).rejects.toThrow('could not be read'); await clock.advance(119999); expect(net.sent(ARCHIVE)[0]!.signal.aborted).toBe(false); await clock.advance(1); await outcome; });
});

it('refuses an empty optional argument instead of sending it', async () => {
  const { app, net } = await signedIn(); const { trading } = app.session.api; const before = net.calls.length; const security = `sm_${'0'.repeat(16)}`;
  for (const read of [() => trading.audit(''), () => trading.review(''), () => trading.universe('2026-01-02', ''), () => trading.resolve('ABC', '2026-01-02', ''), () => trading.security(security, ''),
    () => trading.finalReturn(security, { asOf: '' }), () => trading.finalReturn(security, { policyRef: '' }), () => trading.finalReturn(security, { planPinDigest: '' })]) await expect((async () => read())()).rejects.toMatchObject({ kind: 'invalid' });
  expect(net.calls).toHaveLength(before);
});

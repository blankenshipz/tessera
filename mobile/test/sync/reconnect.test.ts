import { describe, expect, it, vi } from 'vitest';
import { ApiError } from '../../src/core/errors';
import { EXPIRED } from '../../src/session/session';
import { signedIn, tick, type Reply } from '../fakes';

const UP: Reply = { json: { recovery_hold: false, state: 'active' } };
const DOWN: Reply = { status: 503 };

/** A signed-in app that has just gone offline, with one screen task that never repeats by itself. */
async function offline() {
  const made = await signedIn(); const { app, net, clock } = made;
  await app.start(); await app.settings.update({ pollSeconds: 0 });
  const screen = vi.fn(async () => {}); app.polling.register({ key: 'screen', everyMs: null, focused: () => true, run: screen }); await tick(); screen.mockClear();
  const drop = async () => { net.routes['GET /recovery'] = DOWN; await expect(app.session.refreshRecovery()).rejects.toThrow(); };
  const started = clock.now(); await drop();
  const before = net.calls.length; const probes = () => net.calls.length - before;
  /** Seconds after the outage at which each probe is sent. */
  const at: number[] = []; net.routes['GET /recovery'] = () => { at.push((clock.now() - started) / 1000); return DOWN; };
  return { ...made, screen, probes, at, drop };
}

describe('offline checks', () => {
  it('waits 5, 10, 20 and then 30 seconds, with polling off, and sends only small reads', async () => {
    const { net, clock, at, probes, screen } = await offline(); await clock.advance(125000);
    expect(at).toEqual([5, 15, 35, 65, 95, 125]); expect(probes()).toBe(6); expect(screen).not.toHaveBeenCalled();
    expect(net.calls.slice(-6).every(call => call.method === 'GET' && call.path === '/recovery')).toBe(true);
  });
  it('reloads the screen exactly once on recovery, resumes halted tasks and then stops', async () => {
    const { app, net, clock, screen } = await offline(); screen.mockRejectedValueOnce(new ApiError('not_found', 'no')); await expect(app.polling.refresh()).rejects.toThrow(); screen.mockClear();
    const last = app.session.state.get().lastOnlineAt; await clock.advance(5000); expect(app.session.state.get().lastOnlineAt).toBe(last);
    net.routes['GET /recovery'] = UP; await clock.advance(10000); expect(app.session.online()).toBe(true); expect(app.session.state.get().lastOnlineAt).toBe(clock.now()); expect(screen).toHaveBeenCalledTimes(1);
    const count = net.calls.length; await clock.advance(600000); expect(net.calls).toHaveLength(count); expect(screen).toHaveBeenCalledTimes(1); expect(clock.pending()).toBe(0);
  });
  it('runs one check at a time, and “Retry now” joins it', async () => {
    const { app, net, clock, probes, screen } = await offline(); let answer!: (reply: Reply) => void; net.routes['GET /recovery'] = () => new Promise<Reply>(resolve => { answer = resolve; });
    await clock.advance(5000); expect(probes()).toBe(1); const retry = app.retryNow(); await clock.advance(9000); expect(probes()).toBe(1);
    answer(UP); await retry; await tick(); expect(app.session.online()).toBe(true); expect(screen).toHaveBeenCalledTimes(1);
  });
  it('pauses in the background, cancels a check on its way, and checks at once on return', async () => {
    const { net, clock, phase, probes, app } = await offline(); net.routes['GET /recovery'] = () => new Promise(() => {}); await clock.advance(5000); expect(probes()).toBe(1);
    phase('background'); expect(net.calls.at(-1)!.signal.aborted).toBe(true); await clock.advance(240000); expect(probes()).toBe(1); expect(app.session.online()).toBe(false);
    net.routes['GET /recovery'] = UP; phase('active'); await tick(40); expect(probes()).toBe(2); expect(app.session.online()).toBe(true);
  });
  it('reloads on return when the connection came back while the app was inactive', async () => {
    const { app, net, clock, phase, screen } = await offline(); let answer!: (reply: Reply) => void; net.routes['GET /recovery'] = () => new Promise<Reply>(resolve => { answer = resolve; });
    await clock.advance(5000); phase('inactive'); answer(UP); await tick(40); expect(app.session.online()).toBe(true); expect(screen).not.toHaveBeenCalled();
    phase('active'); await tick(); expect(screen).toHaveBeenCalledTimes(1);
  });
  it('does not check after auto-lock on return', async () => {
    const { app, clock, phase, probes } = await offline(); phase('background'); await clock.advance(5 * 60000 + 1); phase('active'); await clock.advance(600000);
    expect(app.session.status()).toBeNull(); expect(probes()).toBe(0); expect(clock.pending()).toBe(0);
  });
  it.each(['lock', 'signOut'] as const)('stops on %s', async end => { const { app, clock, probes } = await offline(); await app.session[end](); await clock.advance(600000); expect(probes()).toBe(0); expect(clock.pending()).toBe(0); });
  it('a 401 ends the session', async () => {
    const { app, net, clock, probes, screen } = await offline(); net.routes['GET /recovery'] = { status: 401 }; await clock.advance(600000);
    expect(app.session.state.get()).toMatchObject({ status: null, endedReason: EXPIRED }); expect(probes()).toBe(1); expect(screen).not.toHaveBeenCalled(); expect(clock.pending()).toBe(0);
  });
  it('keeps the longer delay when the connection drops again soon, and not later', async () => {
    const { net, clock, drop, probes } = await offline(); net.routes['GET /recovery'] = UP; await clock.advance(5000); await drop(); const soon = probes();
    await clock.advance(9999); expect(probes()).toBe(soon); net.routes['GET /recovery'] = UP; await clock.advance(1); expect(probes()).toBe(soon + 1);
    await clock.advance(60000); await drop(); const later = probes(); await clock.advance(5000); expect(probes()).toBe(later + 1);
  });
});

describe('“Retry now”', () => {
  it('reloads the screen even if the check fails, and reports the first failure', async () => {
    const { app, screen, clock, probes } = await offline(); await clock.advance(35000); screen.mockRejectedValueOnce(new ApiError('conflict', 'second')); const count = probes();
    await expect(app.retryNow()).rejects.toMatchObject({ kind: 'unavailable', status: 503 }); expect(screen).toHaveBeenCalledTimes(1); expect(app.reconnect.manual.get()).toBe('failed');
    // Automatic checks start again from the shortest delay.
    await clock.advance(5000); expect(probes()).toBe(count + 2);
  });
  it.each<[string, Reply | (() => never)]>([['not ready', DOWN], ['behind a proxy error', { status: 502 }], ['unreachable', () => { throw new Error('network'); }]])(
    'reports nothing when the check finds the server %s and the reload finds it back', async (_name, down) => {
      const { app, net, screen, clock, probes } = await offline(); net.routes['GET /recovery'] = down; const count = probes();
      screen.mockImplementationOnce(async () => { net.routes['GET /recovery'] = UP; await app.session.refreshRecovery(); });
      await expect(app.retryNow()).resolves.toBeUndefined(); expect(app.session.online()).toBe(true); expect(app.reconnect.manual.get()).toBe('idle');
      expect(probes()).toBe(count + 2); expect(clock.pending()).toBe(0);
    });
  it('reports what the reload found, not the outage before it, once the server is back', async () => {
    const { app, net, screen } = await offline(); net.routes['GET /recovery'] = DOWN;
    screen.mockImplementationOnce(async () => { net.routes['GET /recovery'] = UP; await app.session.refreshRecovery(); throw new ApiError('not_found', 'gone'); });
    await expect(app.retryNow()).rejects.toMatchObject({ kind: 'not_found' }); expect(app.reconnect.manual.get()).toBe('idle');
  });
  it.each<[string, Reply, object]>([['an unreadable reply', { bytes: new TextEncoder().encode('<html>') }, { kind: 'protocol' }], ['a server error', { status: 500 }, { status: 500 }]])(
    'still reports %s to the check when the reload succeeds', async (_name, reply, expected) => {
      const { app, net, screen } = await offline(); net.routes['GET /recovery'] = reply; net.routes['GET /projects'] = { json: { projects: [] } };
      screen.mockImplementationOnce(async () => { await app.session.api.projects(); });
      await expect(app.retryNow()).rejects.toMatchObject(expected); expect(app.session.online()).toBe(true);
    });
  it('does not claim a result when leaving the app cancelled the check', async () => {
    const { app, net, phase } = await offline(); net.routes['GET /recovery'] = () => new Promise(() => {}); const retry = app.retryNow().catch((error: unknown) => error); await tick(); phase('background');
    expect(await retry).toMatchObject({ kind: 'stale' }); expect(app.reconnect.manual.get()).toBe('idle');
  });
  it('forgets the check when the session ends', async () => {
    const { app, net } = await offline(); net.routes['GET /recovery'] = () => new Promise(() => {}); const retry = app.retryNow().catch(() => {}); expect(app.reconnect.manual.get()).toBe('checking');
    app.session.lock(); await retry; expect(app.reconnect.manual.get()).toBe('idle');
  });
});

import { describe, expect, it, vi } from 'vitest';
import { ApiError, statusKind, type ApiErrorKind } from '../../src/core/errors';
import { PollingManager, type PollTask } from '../../src/sync/polling';
import { harness, fakeClock, signedIn, tick } from '../fakes';

function setup() {
  const clock = fakeClock(); const state = { unlocked: true, focused: true };
  const polling = new PollingManager({ clock, random: () => 0.5, unlocked: () => state.unlocked });
  const add = (run: PollTask['run'], everyMs: PollTask['everyMs'] = 1000, key = 'a') => polling.register({ key, run, everyMs, focused: () => state.focused });
  return { clock, state, polling, add };
}
const fail = (kind: ApiErrorKind) => async () => { throw new ApiError(kind, 'no'); };
/** Rejects on abort, as a request does. */
const hanging = (signals: AbortSignal[]) => (signal: AbortSignal) => { signals.push(signal); return new Promise<void>((_resolve, reject) => { signal.addEventListener('abort', () => reject(new ApiError('stale', 'cancelled'))); }); };

describe('PollingManager', () => {
  it('runs at once and then at the interval, until removed', async () => {
    const { clock, add } = setup(); const run = vi.fn(async () => {}); const remove = add(run); await tick(); expect(run).toHaveBeenCalledTimes(1);
    await clock.advance(999); expect(run).toHaveBeenCalledTimes(1); await clock.advance(1); expect(run).toHaveBeenCalledTimes(2); await clock.advance(3000); expect(run).toHaveBeenCalledTimes(5);
    remove(); await clock.advance(9000); expect(run).toHaveBeenCalledTimes(5); expect(clock.pending()).toBe(0);
  });
  it('never overlaps a pending run', async () => {
    const { clock, polling, add } = setup(); let finish!: () => void; const run = vi.fn(() => new Promise<void>(resolve => { finish = resolve; })); add(run);
    await clock.advance(5000); void polling.refresh(); expect(run).toHaveBeenCalledTimes(1); finish(); await tick(); await clock.advance(1000); expect(run).toHaveBeenCalledTimes(2);
  });
  it('stops in the background, aborts reads, and refreshes stale tasks on return', async () => {
    const { clock, polling, add } = setup(); const run = vi.fn(async () => {}); const signals: AbortSignal[] = []; add(run); add(hanging(signals), 1000, 'slow'); await tick();
    polling.setActive(false, { abortReads: true }); expect(signals[0]!.aborted).toBe(true); await clock.advance(5000); expect(run).toHaveBeenCalledTimes(1);
    polling.setActive(true); expect(run).toHaveBeenCalledTimes(2); expect(signals).toHaveLength(2);
  });
  it('waits out the interval when the data is still fresh on return', async () => {
    const { clock, polling, add } = setup(); const run = vi.fn(async () => {}); add(run); await clock.advance(400);
    polling.setActive(false); await clock.advance(100); polling.setActive(true); expect(run).toHaveBeenCalledTimes(1); await clock.advance(1000); expect(run).toHaveBeenCalledTimes(2);
  });
  it('repeats a first load that the background interrupted, even without an interval', async () => {
    const { polling, add } = setup(); const signals: AbortSignal[] = []; add(hanging(signals), null); await tick();
    polling.setActive(false, { abortReads: true }); await tick(); polling.setActive(true); expect(signals).toHaveLength(2);
  });
  it('backs off on outages and returns to the interval after a success', async () => {
    const { clock, add } = setup(); const at: number[] = []; const start = clock.now(); let broken = true;
    add(async () => { at.push(clock.now() - start); if (broken) throw new ApiError('network', 'down'); }); await tick();
    await clock.advance(14000); expect(at).toEqual([0, 2000, 6000, 14000]);
    broken = false; await clock.advance(16000); expect(at.at(-1)).toBe(30000); await clock.advance(1000); expect(at.at(-1)).toBe(31000);
  });
  it.each<ApiErrorKind>(['timeout', 'unavailable', 'rate_limited'])('keeps trying after %s', async kind => { const { clock, add } = setup(); const run = vi.fn(fail(kind)); add(run); await tick(); await clock.advance(2000); expect(run).toHaveBeenCalledTimes(2); });
  it('keeps trying after a 408, with backoff, but stops after other refused statuses', async () => {
    for (const [status, runs] of [[408, 3], [400, 1], [401, 1], [403, 1], [404, 1], [409, 1], [422, 1]] as const) {
      const { clock, add } = setup(); const run = vi.fn(async () => { throw new ApiError(statusKind(status), 'no', { status }); }); add(run); await tick();
      await clock.advance(6000); expect(run, String(status)).toHaveBeenCalledTimes(runs);
    }
  });
  it.each<ApiErrorKind>(['forbidden', 'not_found', 'conflict', 'invalid'])('stops after %s until a manual refresh', async kind => {
    const { clock, polling, add } = setup(); const run = vi.fn<PollTask['run']>(fail(kind)); add(run); await clock.advance(600000); expect(run).toHaveBeenCalledTimes(1);
    polling.setActive(false); polling.setActive(true); await tick(); expect(run).toHaveBeenCalledTimes(1);
    run.mockImplementation(async () => {}); await polling.refresh('a'); await clock.advance(1000); expect(run).toHaveBeenCalledTimes(3);
  });
  it('refreshes the named tasks only, and every task without a name', async () => {
    const { polling, add } = setup(); const runs = ['a', 'b', 'c'].map(key => { const run = vi.fn(async () => {}); add(run, null, key); return run; }); await tick(); const counts = () => runs.map(run => run.mock.calls.length);
    await polling.refresh('a', 'c'); expect(counts()).toEqual([2, 1, 2]); await polling.refresh('none'); expect(counts()).toEqual([2, 1, 2]); await polling.refresh(); expect(counts()).toEqual([3, 2, 3]);
  });
  it('reports a manual refresh that fails', async () => { const { polling, add } = setup(); add(fail('forbidden')); await tick(); await expect(polling.refresh()).rejects.toMatchObject({ kind: 'forbidden' }); });
  it('stopAll aborts and leaves nothing behind', async () => {
    const { clock, polling, add } = setup(); const signals: AbortSignal[] = []; const run = vi.fn(async () => {}); add(hanging(signals)); add(run, 1000, 'b'); await tick();
    polling.stopAll(); await tick(); expect(signals[0]!.aborted).toBe(true); expect(clock.pending()).toBe(0);
    await clock.advance(60000); polling.setActive(true); await polling.refresh(); expect(run).toHaveBeenCalledTimes(1); expect(signals).toHaveLength(1);
  });
  it('does not run while locked, unfocused or switched off', async () => {
    const { clock, state, polling, add } = setup(); const run = vi.fn(async () => {}); state.focused = false; add(run); await clock.advance(5000); expect(run).not.toHaveBeenCalled();
    state.unlocked = false; state.focused = true; await polling.refresh(); expect(run).not.toHaveBeenCalled();
    state.unlocked = true; const off = vi.fn(async () => {}); add(off, () => null, 'off'); await clock.advance(600000); expect(off).toHaveBeenCalledTimes(1);
  });
});

describe('with the app', () => {
  it('locks after the configured time in the background and not before', async () => {
    const { app, phase, clock } = await signedIn(); await app.start();
    phase('inactive'); phase('background'); await clock.advance(5 * 60000); phase('active'); expect(app.session.status()).not.toBeNull();
    phase('background'); await clock.advance(5 * 60000 + 1); expect(app.session.status()).not.toBeNull(); phase('active');
    expect(app.session.state.get()).toMatchObject({ status: null, endedReason: 'Locked after time in the background.' });
  });
  it('still locks when stored preferences and profiles cannot be read at launch', async () => {
    const { app, connect, kv, phase, clock } = harness(); const read = kv.get; kv.get = async () => { throw new Error('disk'); };
    const stop = await app.start(); kv.get = read; await connect();
    phase('background'); await clock.advance(5 * 60000 + 1); phase('active');
    expect(app.session.state.get()).toMatchObject({ status: null, endedReason: 'Locked after time in the background.' });
    await connect(); stop(); phase('background'); await clock.advance(5 * 60000 + 1); phase('active'); expect(app.session.status()).not.toBeNull();
  });
  it('follows the app phase before storage has answered', async () => {
    const { app, connect, kv, phase, clock } = harness(); await connect(); kv.get = () => new Promise(() => {}); void app.start();
    phase('background'); await clock.advance(5 * 60000 + 1); phase('active'); expect(app.session.status()).toBeNull();
  });
  it('never locks when that is switched off', async () => { const { app, phase, clock } = await signedIn(); await app.start(); await app.settings.update({ autoLockMinutes: 0 }); phase('background'); await clock.advance(86400000); phase('active'); expect(app.session.status()).not.toBeNull(); });
  it('does not abort a command when the app goes to the background', async () => {
    const { app, phase, net } = await signedIn({ routes: { 'POST /projects': () => new Promise(() => {}), 'GET /projects': () => new Promise(() => {}) } }); await app.start();
    app.polling.register({ key: 'projects', everyMs: null, focused: () => true, run: signal => app.projects.projects.refresh(signal) });
    void app.workspace.command('project', {}, key => app.session.api.createProject({ name: 'A' }, key)).catch(() => {}); await tick(); phase('background');
    expect([net.sent('GET /projects')[0]!.signal.aborted, net.sent('POST /projects')[0]!.signal.aborted]).toEqual([true, false]);
  });
  it('a 401 stops every task', async () => {
    const { app, clock, net } = await signedIn({ routes: { 'GET /projects': { status: 401 }, 'GET /projects/proj1/tasks': { json: { tasks: [] } } } });
    app.polling.register({ key: 'tasks', everyMs: 1000, focused: () => true, run: signal => app.plans.tasks.refresh(signal) }); app.polling.register({ key: 'projects', everyMs: 1000, focused: () => true, run: signal => app.projects.projects.refresh(signal) });
    await tick(40); const count = net.calls.length; await clock.advance(600000); expect(net.calls).toHaveLength(count); expect(clock.pending()).toBe(0);
  });
});

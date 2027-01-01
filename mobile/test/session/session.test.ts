import { describe, expect, it, vi } from 'vitest';
import { MESSAGES } from '../../src/core/errors';
import { PROFILES_KEY } from '../../src/session/profiles';
import { EXPIRED } from '../../src/session/session';
import { harness, HUMAN, makeToken, ORIGIN, PROJECT, signedIn, tick, type Reply } from '../fakes';

const input = (change: Record<string, unknown> = {}) => ({ name: 'Lab', url: ORIGIN, allowInsecureHttp: false, token: makeToken(), ...change });

describe('connecting', () => {
  it('probes, stores, then reads the recovery state', async () => {
    const { app, net, secure, kv } = harness(); const steps: string[] = [];
    const stored = secure.set; secure.set = async (...args) => { steps.push('store token'); await stored(...args); };
    const listed = kv.set; kv.set = async (...args) => { steps.push('store profile'); await listed(...args); };
    for (const path of ['/me', '/recovery']) { const reply = net.routes[`GET ${path}`] as Reply; net.routes[`GET ${path}`] = () => { steps.push(path); return reply; }; }
    const status = await app.session.connect(input({ url: `${ORIGIN}/` }));
    expect(steps).toEqual(['/me', 'store profile', 'store token', '/recovery']);
    expect(status).toMatchObject({ name: 'Lab', endpoint: ORIGIN, principalId: 'person1', organizationId: 'org1', role: 'human', kind: 'human_session', health: 'online' });
    expect(app.session.canMutate()).toBe(true); expect(app.nav.get().tabs.workspace).toEqual([{ name: 'projects' }]);
    expect(JSON.stringify([app.session.state.get(), app.nav.get(), [...kv.items]])).not.toContain(makeToken());
  });
  it('sends nothing for invalid input and keeps the current session', async () => {
    const { app, net, connect } = harness(); await connect(); const before = net.calls.length;
    for (const change of [{ name: ' ' }, { name: 'x'.repeat(201) }, { url: 'http://control.example.test' }, { url: `${ORIGIN}/api` }, { token: 'short' }, { token: `sk-${makeToken()}` }, { url: 'http://127.0.0.1:1', allowInsecureHttp: true }]) {
      await expect(app.session.connect(input(change))).rejects.toThrow();
    }
    expect(net.calls).toHaveLength(before); expect(app.session.status()).not.toBeNull();
  });
  it('allows tailnet HTTP only in a cleartext build', async () => {
    const { app } = harness({ cleartextBuild: true });
    expect((await app.session.connect(input({ url: 'http://100.64.0.1:8765', allowInsecureHttp: true }))).endpoint).toBe('http://100.64.0.1:8765');
    await expect(app.session.connect(input({ url: 'http://100.64.0.1:8765' }))).rejects.toThrow('Allow HTTP');
  });
  it.each<[string, Reply]>([['a refused credential', { status: 401 }], ['no identity', { json: {} }], ['a partial identity', { json: { principal_id: 'x' } }], ['a null identity', { json: null }], ['an unready server', { status: 503 }]])(
    'stores nothing and leaves no session after %s', async (_name, me) => {
      const { app, secure, kv, connect, net } = harness(); await connect(); const stored = [...secure.items]; const listed = kv.items.get(PROFILES_KEY);
      net.routes['GET /me'] = me;
      await expect(app.session.connect(input({ url: 'https://other.example.test', token: makeToken('B') }))).rejects.toThrow();
      expect(app.session.status()).toBeNull(); expect([...secure.items]).toEqual(stored); expect(kv.items.get(PROFILES_KEY)).toBe(listed);
      await expect(async () => app.session.api.projects()).rejects.toMatchObject({ kind: 'stale' });
    });
  it('hints at trusted hosts on 400', async () => {
    const { app } = harness({ routes: { 'GET /me': { status: 400 } } });
    await expect(app.session.connect(input())).rejects.toThrow('--trusted-host');
  });
  it('drops an attempt that a newer one replaced', async () => {
    const { app, net, secure } = harness(); const me = net.routes['GET /me']!; let release!: (reply: Reply) => void;
    net.routes['GET /me'] = () => new Promise<Reply>(resolve => { release = resolve; });
    const first = app.session.connect(input({ name: 'First', token: makeToken('B') })); const outcome = expect(first).rejects.toMatchObject({ kind: 'stale' });
    await tick(); net.routes['GET /me'] = me; await app.session.connect(input({ name: 'Second' })); release({ json: HUMAN }); await outcome;
    expect(app.session.status()!.name).toBe('Second'); expect([...secure.items.values()]).toEqual([makeToken()]);
  });
});

describe('recovery hold', () => {
  it('blocks every command', async () => {
    const { app, net } = await signedIn({ routes: { 'GET /recovery': { json: { recovery_hold: true, state: 'held_restore' } } } });
    expect([app.session.online(), app.session.held(), app.session.canMutate()]).toEqual([true, true, false]);
    await expect(app.workspace.command('x', {}, key => app.session.api.createProject({ name: 'A' }, key))).rejects.toThrow(MESSAGES.held);
    expect(net.calls.every(call => call.method === 'GET')).toBe(true);
  });
  it.each([{}, { recovery_hold: false, state: 'held_restore' }, { recovery_hold: 'no', state: 'active' }, null])('refuses an unsupported state %j', async json => {
    const { app, connect } = harness({ routes: { 'GET /recovery': { json } } });
    await expect(connect()).rejects.toThrow('supported recovery state'); expect(app.session.status()).toBeNull();
  });
  it('follows a hold placed later, and fails closed on an unreadable one', async () => {
    const { app, net } = await signedIn();
    net.routes['GET /recovery'] = { json: { recovery_hold: true, state: 'held_restore' } }; await app.session.refreshRecovery(); expect(app.session.canMutate()).toBe(false);
    net.routes['GET /recovery'] = { json: { recovery_hold: false, state: 'active' } }; await app.session.refreshRecovery(); expect(app.session.canMutate()).toBe(true);
    net.routes['GET /recovery'] = { json: {} }; await expect(app.session.refreshRecovery()).rejects.toThrow(); expect(app.session.canMutate()).toBe(false);
  });
});

describe('ending a session', () => {
  it('locks: aborts requests, clears loaded data and resets navigation', async () => {
    const { app, net } = await signedIn({ routes: { 'GET /projects': { json: { projects: [PROJECT] } }, 'GET /projects/proj1/tasks': () => new Promise(() => {}) } });
    await app.projects.projects.refresh(); app.dispatch({ type: 'push', route: { name: 'plans' } });
    const pending = app.plans.tasks.refresh(); await tick(); app.session.lock(); await pending;
    expect(net.calls.at(-1)!.signal.aborted).toBe(true); expect(app.projects.projects.state.get().items).toEqual([]); expect(app.workspace.project.get()).toBeNull();
    expect(app.nav.get().tabs.workspace).toEqual([{ name: 'profiles' }]); expect(app.session.status()).toBeNull();
  });
  it('unlocks with a new probe, and asks for a missing credential', async () => {
    const { app, net, secure, connect } = harness(); const { profileId } = await connect(); app.session.lock(); const before = net.sent('GET /me').length;
    await app.session.unlock(profileId); expect(net.sent('GET /me')).toHaveLength(before + 1); expect(app.session.canMutate()).toBe(true);
    app.session.lock(); secure.state.locked = true; await expect(app.session.unlock(profileId)).rejects.toThrow('could not be unlocked');
    secure.state.locked = false; secure.items.clear(); await expect(app.session.unlock(profileId)).rejects.toThrow('Credential needed'); await expect(app.session.unlock('nope')).rejects.toThrow('no longer exists');
  });
  it('ends on 401 but keeps the stored credential', async () => {
    const { app, secure } = await signedIn({ routes: { 'GET /projects/proj1/tasks': { status: 401 } } });
    const ended = vi.fn(); app.session.onEnd(ended); const generation = app.session.generation();
    await app.plans.tasks.refresh();
    expect(app.session.state.get()).toMatchObject({ status: null, endedReason: EXPIRED }); expect(ended).toHaveBeenCalledTimes(1); expect(app.session.generation()).toBe(generation + 1);
    expect([...secure.items.values()]).toEqual([makeToken()]);
  });
  it('survives 403, unlike the desktop', async () => {
    const { app } = await signedIn({ routes: { 'GET /projects/proj1/tasks': { status: 403 } } }); const generation = app.session.generation();
    await expect(app.plans.tasks.refresh()).rejects.toMatchObject({ kind: 'forbidden' });
    expect(app.session.generation()).toBe(generation); expect(app.session.canMutate()).toBe(true); expect(app.workspace.project.get()).toEqual(PROJECT);
  });
  it('forgets the credential on sign-out and keeps the profile', async () => {
    const { app, secure } = await signedIn(); await app.session.signOut();
    expect(secure.items.size).toBe(0); expect(app.profiles.list.get()).toMatchObject([{ name: 'Lab', needsCredential: true }]); expect(app.session.status()).toBeNull();
  });
  it('goes offline on an outage and online again on the next answer', async () => {
    const { app, net, clock } = await signedIn({ routes: { 'GET /projects/proj1/tasks': { status: 503 } } }); const seen = app.session.state.get().lastOnlineAt;
    await clock.advance(60000); await expect(app.plans.tasks.refresh()).rejects.toThrow();
    expect([app.session.online(), app.session.canMutate(), app.session.state.get().lastOnlineAt]).toEqual([false, false, seen]);
    net.routes['GET /projects/proj1/tasks'] = { json: { tasks: [] } }; await app.plans.tasks.refresh(); expect(app.session.canMutate()).toBe(true);
  });
});

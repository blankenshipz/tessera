import { existsSync, readFileSync } from 'node:fs';
import { afterAll, describe, expect, it } from 'vitest';
import { errorText, MESSAGES, statusMessage, type ApiError, type ApiErrorKind } from '../../src/core/errors';
import { EXPIRED } from '../../src/session/session';
import { harness, makeToken, tick, type Reply } from '../fakes';

/** Replies of the real servers, recorded and kept current by
 * tests/test_web_mobile_contract_fixtures.py. Like the desktop sources, they need this
 * repository's checkout; elsewhere these tests are reported as skipped. */
interface Recorded { server: 'control' | 'web'; requests: string[]; status: number; headers: Record<string, string>; json?: unknown; text?: string }
const file = new URL('../../../web/test/fixtures/control-responses.json', import.meta.url);
const responses: Record<string, Recorded> = existsSync(file) ? JSON.parse(readFileSync(file, 'utf8')).responses : {};
const replayed = new Set<string>();

const recorded = (name: string): Recorded => { const found = responses[name]; if (!found) throw new Error(`not recorded: ${name}`); return found; };
/** The requests that got this reply, as the app sends them. The app never talks to the web server:
 * its 502 stands for the one of any proxy in front of a control plane, for the same request. */
const lines = (name: string) => recorded(name).requests.map(request => request.replace(' /web/api/', ' /'));
const line = (name: string) => lines(name)[0]!;
const detail = (name: string) => (recorded(name).json as { detail: string }).detail;
function reply(name: string): Reply {
  const { status, headers, json, text } = recorded(name);
  replayed.add(name);
  return { status, headers, stream: true, ...(text === undefined ? { json } : { bytes: new TextEncoder().encode(text) }) };
}
/** The app in front of the recorded control plane. Each reply answers only a request that really got it. */
function phone() {
  const made = harness({ routes: Object.fromEntries(['me', 'recovery', 'projects_empty', 'project_created'].map(name => [line(name), reply(name)])) });
  const on = (request: string, name: string) => { if (!lines(name).includes(request)) throw new Error(`${name} was not recorded for ${request}`); made.net.routes[request] = reply(name); };
  return { ...made, on, health: () => made.app.session.status()?.health ?? 'ended' };
}
async function unlocked() { const made = phone(); await made.connect(); made.net.calls.length = 0; return made; }
const failure = (work: Promise<unknown>): Promise<ApiError> => work.then(() => { throw new Error('must be refused'); }, (error: ApiError) => error);

describe.skipIf(!existsSync(file))('recorded server replies', () => {
  it('connects as the recorded identity and shows an empty list as empty', async () => {
    const { app, on, connect, net } = phone(); const status = await connect();
    expect(status).toMatchObject({ principalId: 'principal_0001', organizationId: 'org_local', role: 'human', kind: 'local_owner', projectId: null, expiresAt: null, health: 'online' });
    expect(app.session.canMutate()).toBe(true); const { projects } = app.projects;
    await projects.refresh(); expect(projects.state.get()).toMatchObject({ items: [], more: false, loading: false, error: null, retry: null }); expect(projects.state.get().loadedAt).not.toBeNull();
    on(line('projects'), 'projects'); on(line('tasks_empty'), 'tasks_empty');
    await projects.refresh(); const [project] = projects.state.get().items; expect(project).toMatchObject({ id: 'project_0001', name: 'A' });
    expect(await app.session.api.tasks(project!.id)).toEqual({ tasks: [] });
    expect(await app.session.api.createProject({ name: 'A' }, 'key-1')).toEqual(project);
    expect(net.calls.map(call => `${call.method} ${call.path}`)).toEqual(['me', 'recovery', 'projects_empty', 'projects', 'tasks_empty', 'project_created'].map(line));
  });

  it.each<[string, ApiErrorKind | undefined, string]>([
    ['missing_bearer', 'unauthorized', statusMessage(401)], ['bad_bearer', 'unauthorized', statusMessage(401)],
    ['browser_origin', 'origin_rejected', MESSAGES.originRejected], ['untrusted_host', undefined, '--trusted-host'],
    ['not_ready', 'unavailable', statusMessage(503)], ['web_unavailable', 'unavailable', statusMessage(502)],
    ['web_is_not_control', 'not_found', statusMessage(404)],
  ])('stores nothing when connecting gets %s', async (name, kind, message) => {
    const { app, on, connect, secure } = phone(); on(line('me'), name);
    const error = await failure(connect()); expect(error.kind).toBe(kind); expect(error.message).toContain(message);
    expect(app.session.status()).toBeNull(); expect(secure.items.size).toBe(0);
  });

  it('matches the origin refusal by the sentence that the server sends', () => {
    expect(detail('browser_origin')).toBe('Browser origins are not accepted.');
    // Matched by status alone, so only the recording says that this is what a 503 is.
    expect(detail('not_ready')).toBe('Control plane is not ready.');
  });

  it.each(['not_ready', 'web_unavailable'])('a read that gets %s keeps the session and the loaded list', async name => {
    const made = await unlocked(); const { app, on } = made; const { projects } = app.projects;
    on(line('projects'), 'projects'); await projects.refresh(); on(line('projects'), name);
    const error = await failure(projects.refresh()); const { status } = recorded(name);
    expect(error).toMatchObject({ kind: 'unavailable', status }); expect(made.health()).toBe('offline');
    const state = projects.state.get(); expect(state.error).toBe(statusMessage(status)); expect(state.items).toHaveLength(1);
    expect(state.retry).not.toBeNull(); expect(state.error).not.toContain(detail(name));
  });

  it('a refused read keeps the session, and offers another try only if that can help', async () => {
    const made = await unlocked(); const { app, on } = made; on(line('unknown_project'), 'unknown_project'); on(line('forbidden'), 'forbidden');
    app.workspace.select({ id: 'project_missing', name: 'Gone' });
    expect(await failure(app.plans.tasks.refresh())).toMatchObject({ kind: 'not_found', status: 404 });
    const list = app.plans.tasks.state.get(); expect(list.error).toBe(statusMessage(404)); expect(list.retry).not.toBeNull(); expect(list.error).not.toContain(detail('unknown_project'));
    // Recorded for an agent, which the app never lets ask; an owner stands in to reach the route.
    expect(await failure(app.health.load())).toMatchObject({ kind: 'forbidden', status: 403 });
    const record = app.health.health.get(); expect(record.error).toBe(statusMessage(403)); expect(record.retry).toBeNull(); expect(record.error).not.toContain(detail('forbidden'));
    expect(made.health()).toBe('online');
  });

  it('a revoked credential ends the session and stays stored', async () => {
    const made = await unlocked(); const { app, on, secure } = made; on(line('revoked'), 'revoked');
    expect(await failure(app.session.refreshRecovery())).toMatchObject({ kind: 'unauthorized', status: 401 });
    expect(made.health()).toBe('ended'); expect(app.session.state.get().endedReason).toBe(EXPIRED); expect([...secure.items.values()]).toEqual([makeToken()]);
  });

  it.each<[string, ApiErrorKind, 'online' | 'offline', string | null]>([
    ['conflict', 'conflict', 'online', null], ['invalid', 'invalid', 'online', null], ['forbidden_command', 'forbidden', 'online', 'owner_route_denied'],
    ['not_ready', 'unavailable', 'offline', null], ['web_unavailable', 'unavailable', 'offline', null],
  ])('a command refused with %s says what the status means, and is sent once', async (name, kind, health, code) => {
    const made = await unlocked(); const { app, on, net } = made; on(line('project_created'), name);
    const error = await failure(app.session.api.createProject({ name: 'A' }, 'key-1')); const { status } = recorded(name);
    expect(error).toMatchObject({ kind, status, code }); expect(errorText(error)).toBe(statusMessage(status));
    expect(made.health()).toBe(health); expect(net.calls).toHaveLength(1);
  });

  it('a control plane that becomes ready again is noticed without a tap', async () => {
    const made = await unlocked(); const { app, on, clock } = made; on(line('recovery'), 'not_ready');
    await failure(app.session.refreshRecovery()); expect(made.health()).toBe('offline'); expect(app.session.canMutate()).toBe(false);
    on(line('recovery'), 'recovery'); await clock.advance(5000); await tick();
    expect(made.health()).toBe('online'); expect(app.session.canMutate()).toBe(true);
  });

  it('Diagnose tells a control plane from another server', async () => {
    const { app, on, net } = phone(); const address = 'https://control.example.test'; on(line('live'), 'live');
    expect(await app.connection.diagnose(address, false)).toMatch(/^The control plane is reachable\./);
    on(line('live'), 'untrusted_host'); expect(await app.connection.diagnose(address, false)).toContain('--trusted-host');
    on(line('live'), 'web_is_not_control'); expect(await app.connection.diagnose(address, false)).toContain('not a healthy Tessera control plane');
    expect(net.calls.every(call => !('Authorization' in call.headers))).toBe(true);
  });

  afterAll(() => {
    // A new control-plane reply must be given an expected behaviour here.
    expect(Object.keys(responses).filter(name => recorded(name).server === 'control' && !replayed.has(name))).toEqual([]);
  });
});

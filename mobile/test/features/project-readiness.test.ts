import { describe, expect, it } from 'vitest';
import { ApiError, statusKind } from '../../src/core/errors';
import { activityLines, READINESS_ATTRIBUTED, READINESS_CAMPAIGNS, READINESS_TEXT as TEXT, READINESS_TITLE, readinessAttributed, readinessCampaignModule, readinessCampaigns, readinessFinish, readinessModules, readinessRows, readinessServer, readinessStart, readinessUnattributed, readinessView, summarizeCampaigns, type Answer, type ReadinessCard } from '../../src/features/projects/readiness';
import { desktop, hasDesktop } from '../desktop';
import { PROJECT, signedIn, tick, type Handler, type Reply } from '../fakes';

const USED = 'GET /projects/proj1/modules'; const SERVER = 'GET /modules'; const CAMPAIGNS = 'GET /projects/proj1/campaigns';
const AT = '2026-01-02T03:04:05Z'; const formatTime = (value: string) => `<${value}>`;
const used = (name: string, state = {}) => ({ module_id: `tessera.${name}`, installed: true, enabled: true, revision: 1, activated_at: AT, ...state });
const listed = (name: string, state = {}) => ({ module_id: `tessera.${name}`, installed: true, enabled: true, active: true, activation_problem: null, ...state });
const campaign = (id: string, status: string) => ({ id, status, created_at: AT });
const modules = (...items: unknown[]) => ({ modules: items });
const failure = (status: number): Answer => ({ error: new ApiError(statusKind(status), 'Fixed words.', { status }) });
const start = (routes: Record<string, Reply | Handler> = {}) => signedIn({ routes: { [USED]: { json: modules(used('robotics')) }, [SERVER]: { json: modules(listed('robotics')) }, [CAMPAIGNS]: { json: { campaigns: [campaign('c1', 'running')] } }, ...routes } });
type App = Awaited<ReturnType<typeof start>>['app'];
const load = (app: App) => app.projects.readiness.load();
const shown = (app: App) => { const card = app.projects.readiness.card.get(); return card && readinessView(card, { formatTime }); };
const state = (app: App) => shown(app)?.rows[0]?.state;
function deferred() { let resolve!: (reply: Reply) => void; const reply = new Promise<Reply>(done => { resolve = done; }); return { handler: () => reply, resolve }; }

describe('module readiness rules', () => {
  it('calls a module ready only when the server confirms that it is active', () => {
    const of = (server: unknown, item = used('robotics'), serverOld = false) => readinessRows(modules(item), server, { serverOld })[0]!.state;
    expect(of(modules(listed('robotics')))).toBe('ready');
    for (const server of [null, {}, modules(), modules(listed('robotics', { active: undefined })), modules(listed('robotics', { active: 'yes' })), modules(listed('materials'))]) expect(of(server)).toBe('unconfirmed');
    expect(of(modules(listed('robotics')), used('robotics'), true)).toBe('unconfirmed'); expect(of(modules(listed('robotics', { active: false })))).toBe('inactive');
    expect(of(modules(listed('robotics')), used('robotics', { enabled: false }))).toBe('notEnabled'); expect(of(modules(listed('robotics')), used('robotics', { installed: false }))).toBe('notInstalled');
  });
  it('lists required checks and makes hidden characters visible', () => {
    const [row] = readinessRows(modules(used('robotics')), modules(listed('robotics', { required_checks: ['safety', 'x\u202ey', 7], required_check_status: { safety: 'unverifiable' } })), { formatTime });
    expect(row!.details).toEqual([`Active on this project since: <${AT}>`, 'Required checks: safety (this server cannot verify it), x\\u202Ey.']);
  });
  it('says that the counts are of the whole project and of the newest 50 only', () => {
    const lines = activityLines(summarizeCampaigns({ campaigns: Array.from({ length: READINESS_CAMPAIGNS }, (_, index) => campaign(`c${index}`, index ? 'succeeded' : 'running')) }), { formatTime });
    expect(lines).toEqual(['Campaigns in this project: at least 50 (only the newest 50 were read)', TEXT.truncated, 'Overview: 1 active · 49 completed', 'By status: 1 running · 49 succeeded', `Latest activity: <${AT}> (running)`, `Newest campaign: running, submitted <${AT}>`, TEXT.scope]);
    expect(activityLines(summarizeCampaigns({ campaigns: [] }))).toEqual([TEXT.empty, TEXT.guidance]);
  });
});

const asDesktop = (answer: Answer) => ('error' in answer ? { error: { httpStatus: (answer.error as ApiError).status } } : answer);
describe.skipIf(!hasDesktop)('parity with the desktop card', () => {
  const NAMES = ['materials', 'robotics', 'worldsim'];
  const FACTS = [{}, ...['installed', 'enabled', 'active'].flatMap(key => [true, false, undefined, 'x'].map(value => ({ [key]: value })))];
  const PROBLEMS = ['not_installed', 'digest_mismatch', 'registered_digest_mismatch', 'config_invalid', 'config_digest_mismatch', 'constructor', 'new\nproblem', '', null, 7];
  const REPLIES: unknown[] = [null, {}, { modules: 'x' }, modules(null, {}, 'x'), ...FACTS.map(facts => modules(...NAMES.map(name => listed(name, facts)))), ...PROBLEMS.map(problem => modules(listed('robotics', { active: false, activation_problem: problem }))),
    ...[[], 'x', ['a', '', 7, 'b\u202e'], ['constructor']].map(checks => modules(listed('robotics', { required_checks: checks, required_check_status: { a: 'unverifiable', b: 'ok' } }))), modules(listed('robotics', { required_checks: ['a'], required_check_status: ['x'] }))];
  const STATUSES = ['submitted', 'running', 'paused_delegation_lapsed', 'stopping', 'cancel_requested', 'blocked', 'succeeded', 'stopped', 'failed', 'cancelled', 'later', 'constructor', 'a\nb'];
  const PAGES: unknown[] = [null, {}, { campaigns: 'x' }, { campaigns: [] }, { campaigns: [null, 'x', { id: 7 }, { id: 'c', status: '' }] }, { campaigns: [...STATUSES].reverse().map((status, index) => campaign(`c${index}`, status)) },
    { campaigns: [{ id: 'c1', status: 'running', created_at: 'never' }, null] }, { campaigns: Array.from({ length: 50 }, (_, index) => campaign(`c${index}`, 'failed')) },
    { campaigns: [campaign('c1', 'running')], next_offset: 1 }, { campaigns: [campaign('c1', 'running')], next_offset: null }, ...['2026-01-09T23:59:30Z', '2026-01-09T23:59:00Z', '2026-01-09T12:00:00Z', '2026-01-08T00:00:00+00:00', '2026-01-11T00:00:00Z', 'soon', null, 7].map(updated_at => ({ campaigns: [{ ...campaign('c2', 'submitted'), spec_digest: '' }, { ...campaign('c1', 'running'), spec_digest: 'd1', updated_at }] }))];

  it('uses the same words and covers the same modules', async () => {
    const theirs = await desktop('physical-ai-overview.mjs'); expect(READINESS_CAMPAIGNS).toBe(theirs.PHYSICAL_AI_CAMPAIGNS); expect(READINESS_ATTRIBUTED).toBe(theirs.PHYSICAL_AI_ATTRIBUTED);
    // The phone's tab is called Campaigns.
    expect(TEXT).toEqual({ ...theirs.PHYSICAL_AI_TEXT, guidance: theirs.PHYSICAL_AI_TEXT.guidance.replace('Campaigns & approvals', 'Campaigns') });
    for (const reply of [...REPLIES, modules(used('worldsim'), used('trading'), used('materials'))]) expect(readinessModules(reply)).toEqual(theirs.physicalAiModules(reply));
    const { readFileSync } = await import('node:fs'); expect(readFileSync(new URL('../../../desktop/index.html', import.meta.url), 'utf8')).toContain(`>${READINESS_TITLE.replace('&', '&amp;')}</h2>`);
  });
  it('shows the same rows and activity', async () => {
    const theirs = await desktop('physical-ai-overview.mjs');
    for (const facts of FACTS) for (const server of REPLIES) for (const serverOld of [false, true]) for (const serverNewer of [false, true]) {
      const list = modules(...NAMES.map(name => used(name, facts))); const options = { formatTime, serverOld, serverNewer };
      expect(readinessRows(list, server, options)).toEqual(theirs.physicalAiRows(list, server, options));
    }
    for (const page of PAGES) {
      const read = '2026-01-10T00:00:00Z'; const mine = summarizeCampaigns(page, 50, read); const other = theirs.summarizeCampaigns(page, 50, read);
      expect(mine).toEqual(other); const lines: string[] = theirs.activityLines(other, { formatTime });
      expect(activityLines(mine, { formatTime })).toEqual(lines.map(line => (line === theirs.PHYSICAL_AI_TEXT.guidance ? TEXT.guidance : line)));
    }
  });
  it('goes through the same states for every order of answers and failures', async () => {
    const theirs = await desktop('physical-ai-overview.mjs'); const list = modules(used('robotics'));
    // A 409 is left out: the phone also drops what it contradicts, as its Trading cards do.
    const failures = [401, 403, 404, 408, 429, 500, 503].map(failure);
    const same = (mine: ReadinessCard | null, other: unknown) => { expect(mine === null).toBe(other === null); if (mine) expect(readinessView(mine, { formatTime })).toEqual(theirs.physicalAiView(other, { formatTime })); };
    for (const first of [{ value: list }, ...failures]) for (const server of [{ value: modules(listed('robotics')) }, { value: {} }, ...failures]) for (const campaigns of [{ value: { campaigns: [campaign('c1', 'running')] } }, { value: {} }, ...failures]) {
      let mine: ReadinessCard | null = null; let other: unknown = null;
      for (const [usedAnswer, serverAnswer, campaignsAnswer] of [[{ value: list }, { value: modules(listed('robotics')) }, { value: { campaigns: [campaign('c0', 'failed')] } }], [first, server, campaigns], [{ value: list }, server, campaigns]] as [Answer, Answer, Answer][]) {
        mine = readinessStart(mine, usedAnswer); other = theirs.physicalAiStart(other, 'value' in usedAnswer ? usedAnswer.value : null, 'error' in usedAnswer ? { httpStatus: (usedAnswer.error as ApiError).status } : null); same(mine, other);
        if (!mine?.reading) continue;
        mine = readinessFinish(readinessCampaigns(readinessServer(mine, serverAnswer), campaignsAnswer, AT), AT); other = theirs.physicalAiFinish(other, asDesktop(serverAnswer), asDesktop(campaignsAnswer), AT); same(mine, other);
      }
    }
  });
  it('gives the same campaigns to each module, whatever a campaign read answers', async () => {
    const theirs = await desktop('physical-ai-overview.mjs'); const list = modules(...NAMES.map(name => used(name))); const server = { value: modules(...NAMES.map(name => listed(name))) };
    const pages = [[], [null], [4, 3, 2, 1], Array.from({ length: 12 }, (_, index) => 12 - index), Array.from({ length: 50 }, (_, index) => 50 - index)]
      .map(page => ({ campaigns: page.map(index => index && { ...campaign(`c${index}`, STATUSES[index % STATUSES.length]!), spec_digest: `d${index % 7}`, updated_at: `2026-01-0${1 + index % 9}T00:00:00Z` }) }));
    const answers = (id: string, spec: string): Answer[] => [...['tessera.robotics', 'tessera.worldsim', 'tessera.trading', null, undefined, '', 7].map(module_id => ({ value: { id, project_id: 'p1', spec_digest: spec, spec: { module_id } } })),
      { value: null }, { value: { id, project_id: 'p1', spec_digest: spec } }, { value: { id: 'other', project_id: 'p1', spec_digest: spec, spec: {} } }, { value: { id, project_id: 'p2', spec_digest: spec, spec: {} } }, { value: { id, project_id: 'p1', spec_digest: 'x', spec: {} } },
      ...[401, 403, 404, 408, 503].map(failure)];
    for (const page of pages) for (let offset = 0; offset < 17; offset++) {
      let mine = readinessFinish(readinessCampaigns(readinessServer(readinessStart(null, { value: list })!, server), { value: page }, AT), AT); let other = theirs.physicalAiFinish(theirs.physicalAiStart(null, list), server, { value: page }, AT);
      const same = () => { expect(readinessView(mine, { formatTime }).rows).toEqual(theirs.physicalAiView(other, { formatTime }).rows); expect(readinessUnattributed(mine)).toEqual(theirs.physicalAiUnattributed(other)); expect(mine.attributing).toBe(other.attributing); };
      same();
      for (const [index, item] of readinessUnattributed(mine).entries()) {
        const all = answers(item.id, item.spec); const answer = all[(index * 5 + offset) % all.length]!;
        mine = readinessCampaignModule(mine, item, 'p1', answer); other = theirs.physicalAiCampaignModule(other, item, 'p1', asDesktop(answer)); same();
      }
      mine = readinessAttributed(mine); other = theirs.physicalAiAttributed(other); same();
    }
  });
});

describe('module readiness reads', () => {
  it('reads one page of 50 campaigns and the server list for a covered project', async () => {
    const { app, net } = await start(); net.calls.length = 0; await load(app);
    expect(net.calls.map(call => `${call.method} ${call.path}`).sort()).toEqual([SERVER, `${CAMPAIGNS}?offset=0&limit=50`, USED, 'GET /campaigns/c1'].sort());
    expect(state(app)).toBe('ready'); expect(shown(app)!.status).toMatch(/^Last complete read: /);
  });
  it.each<[string, Reply]>([['uses only Trading', { json: modules(used('trading')) }], ['uses no module', { json: modules() }], ['cannot be read', { status: 408 }], ['is refused', { status: 403 }]])('shows no card and reads nothing more when the project %s', async (_name, reply) => {
    const { app, net } = await start({ [USED]: reply }); net.calls.length = 0; await load(app);
    expect(shown(app)).toBeNull(); expect(net.calls.map(call => call.path)).toEqual(['/projects/proj1/modules']);
  });
  it('is not ready before the server answers, and shows the activity meanwhile', async () => {
    const slow = deferred(); const { app } = await start({ [SERVER]: slow.handler }); const work = load(app); await tick(60);
    expect(state(app)).toBe('unconfirmed'); expect(shown(app)!.status).toBe(TEXT.reading); expect(shown(app)!.activity).toContain('By status: 1 running');
    slow.resolve({ json: modules(listed('robotics')) }); await work; expect(state(app)).toBe('ready');
  });
  it.each([408, 429, 500, 503])('keeps the last values, marked as old, after a %i', async status => {
    const { app, net } = await start(); await load(app); const before = shown(app)!; net.routes[SERVER] = net.routes[CAMPAIGNS] = { status }; await load(app);
    expect(shown(app)!.activity).toEqual(before.activity); expect(shown(app)!.status).toContain(TEXT.serverOld); expect(shown(app)!.status).toContain(TEXT.activityOld); expect(state(app)).toBe('unconfirmed');
    net.routes[USED] = { status }; await load(app); expect(shown(app)!.activity).toEqual(before.activity); expect(shown(app)!.status).toContain(TEXT.modulesOld); expect(state(app)).toBe('unconfirmed');
  });
  it.each([403, 404, 409])('drops the last values when the reads are refused with %i, whatever the code', async status => {
    for (const code of ['module_disabled_on_server', 'other']) {
      const { app, net } = await start(); await load(app); net.routes[SERVER] = net.routes[CAMPAIGNS] = { status, json: { code } }; await load(app);
      expect(app.projects.readiness.card.get()).toMatchObject({ server: null, activity: null }); expect(shown(app)!.status).toContain(TEXT.serverMissing); expect(shown(app)!.activity).toEqual([TEXT.activityMissing]); expect(state(app)).toBe('unconfirmed');
    }
  });
  it('drops the card when the project list is refused or the session ends', async () => {
    const { app, net } = await start(); await load(app); net.routes[USED] = { status: 403 }; await load(app); expect(shown(app)).toBeNull();
    net.routes[USED] = { json: modules(used('robotics')) }; await load(app); expect(shown(app)).not.toBeNull(); app.session.lock(); expect(shown(app)).toBeNull();
  });
  it('ignores answers for the project that was left', async () => {
    const [server, campaigns] = [deferred(), deferred()]; const { app } = await start({ [SERVER]: server.handler, [CAMPAIGNS]: campaigns.handler }); const work = load(app); await tick(60); expect(shown(app)).not.toBeNull();
    app.workspace.select({ id: 'proj2', name: 'Other' }); expect(shown(app)).toBeNull(); server.resolve({ json: modules(listed('robotics')) }); campaigns.resolve({ json: { campaigns: [] } }); await work; expect(shown(app)).toBeNull();
  });
  it('makes no more reads when the project changes during the first one', async () => {
    const slow = deferred(); const { app, net } = await start({ [USED]: slow.handler }); net.calls.length = 0; const work = load(app); await tick();
    app.workspace.select({ id: 'proj2', name: 'Other' }); slow.resolve({ json: modules(used('robotics')) }); await work; expect(shown(app)).toBeNull(); expect(net.calls).toHaveLength(1);
  });
  it('ignores an older answer that arrives after a newer one', async () => {
    const slow = deferred(); const { app, net } = await start({ [SERVER]: slow.handler }); const first = load(app); await tick(60);
    net.routes[SERVER] = { json: modules(listed('robotics', { active: false })) }; await load(app); expect(state(app)).toBe('inactive');
    slow.resolve({ json: modules(listed('robotics')) }); await first; expect(state(app)).toBe('inactive');
  });
  it('ignores answers after the screen closed and confirms Ready again on the next visit', async () => {
    const { app, net } = await start(); await load(app); const slow = deferred(); net.routes[SERVER] = slow.handler; const work = load(app); await tick(60);
    app.projects.readiness.leave(); expect(state(app)).toBe('unconfirmed'); slow.resolve({ json: modules(listed('robotics')) }); await work; expect(state(app)).toBe('unconfirmed'); expect(shown(app)!.activity).toContain('By status: 1 running');
    net.routes[SERVER] = { json: modules(listed('robotics')) }; await load(app); expect(state(app)).toBe('ready');
  });
  it('drops the card after a confirmed removal although the list cannot be read again', async () => {
    const { app, net } = await start({ 'DELETE /projects/proj1/modules/tessera.robotics': { json: {} } }); await load(app); net.routes[USED] = { status: 408 };
    await app.projects.modules.change({ id: 'tessera.robotics', label: 'Robotics', description: '', available: true, note: '', active: true, revision: 1 }); await load(app); expect(shown(app)).toBeNull();
  });
  it('asks again when a change replaced its read of the project list', async () => {
    const slow = deferred(); const { app, net } = await start({ [USED]: slow.handler }); const work = load(app); await tick();
    net.routes[USED] = { json: modules(used('robotics')) }; await app.projects.modules.loadUsed(); slow.resolve({ json: modules() }); await work;
    expect(app.workspace.project.get()).toEqual(PROJECT); expect(state(app)).toBe('ready');
  });
});

/** A server that never answers: only cancelling ends the request. */
const silent: Handler = () => new Promise<Reply>(() => {});
const OK: Record<string, Reply> = { [USED]: { json: modules(used('robotics')) }, [SERVER]: { json: modules(listed('robotics')) }, [CAMPAIGNS]: { json: { campaigns: [campaign('c1', 'running')] } } };

describe('cancelled module readiness reads', () => {
  const interrupted = async (app: App) => { const background = new AbortController(); const work = app.projects.readiness.load(background.signal); await tick(60); background.abort(); await work; };
  it.each([['the project list', [USED]], ['the server list', [SERVER]], ['the campaigns', [CAMPAIGNS]], ['both later reads', [SERVER, CAMPAIGNS]]])('keep the confirmed card when %s is cut short', async (_name, keys) => {
    const { app, net } = await start(); await load(app); const before = shown(app); expect(before!.rows[0]!.state).toBe('ready');
    for (const key of keys) net.routes[key] = silent;
    await interrupted(app); expect(shown(app)).toEqual(before);
    Object.assign(net.routes, OK); await load(app); expect(state(app)).toBe('ready');
  });
  it.each([['the project list', [USED]], ['the server list', [SERVER]], ['the campaigns', [CAMPAIGNS]], ['both later reads', [SERVER, CAMPAIGNS]]])('show no card when %s is cut short on the first load', async (_name, keys) => {
    const { app, net } = await start(Object.fromEntries(keys.map(key => [key, silent])));
    await interrupted(app); expect(shown(app)).toBeNull();
    Object.assign(net.routes, OK); await load(app); expect(state(app)).toBe('ready');
  });
  it('still apply what did answer: a failure, a refusal or a new state', async () => {
    const { app, net } = await start(); await load(app); const { activity } = shown(app)!;
    net.routes[CAMPAIGNS] = silent; net.routes[SERVER] = { status: 503 }; await interrupted(app);
    expect(state(app)).toBe('unconfirmed'); expect(shown(app)!.status).toContain(TEXT.serverOld); expect(shown(app)!.status).not.toContain(TEXT.activityOld); expect(shown(app)!.activity).toEqual(activity);
    net.routes[SERVER] = { json: modules(listed('robotics', { active: false })) }; await interrupted(app); expect(state(app)).toBe('inactive');
    net.routes[SERVER] = silent; net.routes[CAMPAIGNS] = { status: 403 }; await interrupted(app); expect(shown(app)!.activity).toEqual([TEXT.activityMissing]); expect(state(app)).toBe('inactive');
  });
  it('do not withdraw an earlier warning', async () => {
    const { app, net } = await start(); await load(app); net.routes[USED] = { status: 408 }; await load(app); expect(shown(app)!.status).toContain(TEXT.modulesOld);
    net.routes[USED] = silent; await interrupted(app); expect(shown(app)!.status).toContain(TEXT.modulesOld);
    net.routes[USED] = OK[USED]!; net.routes[SERVER] = net.routes[CAMPAIGNS] = silent; await interrupted(app);
    expect(state(app)).toBe('unconfirmed'); expect(shown(app)!.status).toContain(TEXT.serverOld); expect(shown(app)!.status).toContain(TEXT.activityOld); expect(shown(app)!.status).not.toContain(TEXT.reading);
  });
  it('do not touch the card of the project selected meanwhile', async () => {
    const { app } = await start({ [SERVER]: silent }); const background = new AbortController(); const work = app.projects.readiness.load(background.signal); await tick(60);
    app.workspace.select({ id: 'proj2', name: 'Other' }); background.abort(); await work; expect(shown(app)).toBeNull();
  });
});

describe('a project module list refused on another screen', () => {
  const elsewhere = (app: App) => app.projects.modules.load().catch(() => {});
  it.each([401, 403, 404])('removes the card at once on a %i, also for a later 408', async status => {
    const { app, net } = await start(); await load(app); app.projects.readiness.leave(); expect(shown(app)).not.toBeNull();
    net.routes[USED] = { status }; await elsewhere(app); expect(shown(app)).toBeNull();
    if (status === 401) return; // This also ended the session.
    const slow = deferred(); net.routes[USED] = slow.handler; const work = load(app); await tick(60); expect(shown(app)).toBeNull();
    slow.resolve({ status: 408 }); await work; expect(shown(app)).toBeNull();
    net.routes[USED] = OK[USED]!; await load(app); expect(state(app)).toBe('ready');
  });
  it('keeps the card on a transient failure', async () => {
    const { app, net } = await start(); await load(app); net.routes[USED] = { status: 408 }; await elsewhere(app); expect(shown(app)).not.toBeNull();
  });
  it('removes the card when the refusal answers a repeated read', async () => {
    const { app, net } = await start(); await load(app); net.routes[USED] = { status: 503 }; await elsewhere(app); const { retry } = app.projects.modules.used.get();
    net.routes[USED] = { status: 403 }; await retry!().catch(() => {}); expect(shown(app)).toBeNull(); expect(app.projects.modules.used.get().value).toBeNull();
  });
  it('is not undone by answers that were still on their way', async () => {
    const [server, campaigns] = [deferred(), deferred()]; const { app, net } = await start(); await load(app); net.routes[SERVER] = server.handler; net.routes[CAMPAIGNS] = campaigns.handler;
    const work = load(app); await tick(60); net.routes[USED] = { status: 403 }; await app.projects.modules.loadUsed().catch(() => {}); expect(shown(app)).toBeNull();
    server.resolve(OK[SERVER]!); campaigns.resolve(OK[CAMPAIGNS]!); await work; expect(shown(app)).toBeNull();
  });
  it('is not undone by an older answer to the same question', async () => {
    const slow = deferred(); const { app, net } = await start(); await load(app); net.routes[USED] = slow.handler; const work = load(app); await tick(60);
    net.routes[USED] = { status: 403 }; await app.projects.modules.loadUsed().catch(() => {}); slow.resolve(OK[USED]!); await work; expect(shown(app)).toBeNull();
  });
  it('counts although a newer read replaced it, unless that one has answered', async () => {
    const [old, newer] = [deferred(), deferred()]; const { app, net } = await start(); await load(app);
    net.routes[USED] = old.handler; const first = app.projects.modules.loadUsed().catch(() => {}); await tick(60);
    net.routes[USED] = newer.handler; const second = app.projects.modules.loadUsed().catch(() => {}); await tick(60);
    old.resolve({ status: 403 }); await first; expect(shown(app)).toBeNull(); newer.resolve({ status: 408 }); await second; expect(app.projects.modules.used.get().value).toBeNull();
    const late = deferred(); net.routes[USED] = late.handler; const third = app.projects.modules.loadUsed().catch(() => {}); await tick(60);
    net.routes[USED] = OK[USED]!; await load(app); late.resolve({ status: 403 }); await third; expect(state(app)).toBe('ready');
  });
  it('does not touch the project selected meanwhile', async () => {
    const slow = deferred(); const { app, net } = await start({ 'GET /projects/proj2/modules': OK[USED]!, 'GET /projects/proj2/campaigns': OK[CAMPAIGNS]! }); net.routes[USED] = slow.handler; const old = elsewhere(app); await tick(60);
    app.workspace.select({ id: 'proj2', name: 'Other' }); await load(app); slow.resolve({ status: 403 }); await old; expect(state(app)).toBe('ready');
  });
});

describe('the campaigns of one module', () => {
  const recorded = (index: number, status = 'running', fields = {}) => ({ ...campaign(`c${index}`, status), spec_digest: `d${index}`, updated_at: AT, ...fields });
  const detail = (index: number, module_id: unknown = 'tessera.robotics', fields = {}): Reply => ({ json: { id: `c${index}`, project_id: 'proj1', spec_digest: `d${index}`, spec: { module_id }, ...fields } });
  const details = (...indexes: number[]) => Object.fromEntries(indexes.map(index => [`GET /campaigns/c${index}`, detail(index)]));
  const page = (...campaigns: unknown[]): Reply => ({ json: { campaigns } });
  const reads = (net: Awaited<ReturnType<typeof start>>['net']) => net.calls.filter(call => call.path.startsWith('/campaigns/')).map(call => call.path.slice('/campaigns/'.length));
  const own = (app: App) => shown(app)!.rows[0]!.campaigns;
  const attributing = (app: App) => app.projects.readiness.card.get()!.attributing;
  const FOUR = page(...[4, 3, 2, 1].map(index => recorded(index)));

  it('counts only campaigns whose spec names it, and reads each spec once', async () => {
    const { app, net } = await start({ [CAMPAIGNS]: page(recorded(3), recorded(2, 'failed', { updated_at: '2026-01-05T00:00:00Z' }), recorded(1)), ...details(3, 2), 'GET /campaigns/c1': detail(1, null) }); await load(app);
    expect(reads(net)).toEqual(['c3', 'c2', 'c1']); expect(own(app).slice(0, 2)).toEqual(['Campaigns that use this module: 2', 'Overview: 1 active · 1 failed or blocked']); expect(own(app)[2]).toMatch(/^Latest activity: <2026-01-05T00:00:00Z>, \d+ days before this was read \(failed\)$/);
    expect(shown(app)!.rows[0]!.latestCampaign).toBe('c2'); expect(attributing(app)).toBe(false);
    net.routes[CAMPAIGNS] = page(recorded(4), recorded(3), recorded(2, 'failed'), recorded(1)); Object.assign(net.routes, details(4)); await load(app);
    expect(reads(net)).toEqual(['c3', 'c2', 'c1', 'c4']); expect(own(app)[0]).toBe('Campaigns that use this module: 3');
  });
  it('reads one campaign after the other and says meanwhile that it is reading', async () => {
    const slow = deferred(); const { app, net } = await start({ [CAMPAIGNS]: page(recorded(2), recorded(1)), ...details(1), 'GET /campaigns/c2': slow.handler }); const work = load(app); await tick(80);
    expect(reads(net)).toEqual(['c2']); expect(own(app)).toEqual([TEXT.moduleReading]); expect(state(app)).toBe('ready'); slow.resolve(detail(2)); await work; expect(own(app)[0]).toBe('Campaigns that use this module: 2');
  });
  it('does not call a new campaign unreadable while the server list is still on its way', async () => {
    const { app, net } = await start({ [CAMPAIGNS]: page(recorded(1)), ...details(1, 2) }); await load(app); const slow = deferred(); net.routes[SERVER] = slow.handler; net.routes[CAMPAIGNS] = page(recorded(2), recorded(1));
    const work = load(app); await tick(60); expect(own(app)).toContain(TEXT.moduleReading); slow.resolve(OK[SERVER]!); await work; expect(own(app)[0]).toBe('Campaigns that use this module: 2');
  });
  it.each([408, 429, 500, 503])('keeps what it knew and stops at the second %i', async status => {
    const { app, net } = await start({ [CAMPAIGNS]: FOUR, ...details(4), ...Object.fromEntries([3, 2, 1].map(index => [`GET /campaigns/c${index}`, { status }])) }); await load(app);
    expect(reads(net)).toEqual(['c4', 'c3', 'c2']); expect(own(app)).toContain('Campaigns that use this module: 1 of the 1 recent campaign checked'); expect(own(app)).toContain('The module of 3 recent campaigns could not be read.'); expect(state(app)).toBe('ready');
    Object.assign(net.routes, details(3, 2, 1)); await load(app); expect(own(app)[0]).toBe('Campaigns that use this module: 4');
  });
  it.each([403, 404, 409])('removes what it knew and stops at a %i', async status => {
    const { app, net } = await start({ [CAMPAIGNS]: FOUR, ...details(4, 2, 1), 'GET /campaigns/c3': { status } }); await load(app);
    expect(reads(net)).toEqual(['c4', 'c3']); expect(own(app)).toEqual(['The module of 4 recent campaigns could not be read.']); expect(shown(app)!.rows[0]!.latestCampaign).toBeNull(); expect(state(app)).toBe('ready');
  });
  it('removes what it knew when the campaign list is refused, and the card when the session ends', async () => {
    const { app, net } = await start({ [CAMPAIGNS]: page(recorded(2), recorded(1)), ...details(1, 2) }); await load(app); net.routes[CAMPAIGNS] = { status: 403 }; await load(app);
    expect(own(app)).toEqual([]); expect(app.projects.readiness.card.get()!.modules.size).toBe(0);
    net.routes[CAMPAIGNS] = page(recorded(1)); net.routes['GET /campaigns/c1'] = { status: 401 }; await load(app); expect(shown(app)).toBeNull();
  });
  it('keeps the answers before a cancelled read, is not left reading and does not call it a failure', async () => {
    const { app, net } = await start({ [CAMPAIGNS]: page(recorded(3), recorded(2), recorded(1)), ...details(3, 1), 'GET /campaigns/c2': silent });
    const background = new AbortController(); const work = app.projects.readiness.load(background.signal); await tick(120); expect(own(app)).toContain(TEXT.moduleReading); background.abort(); await work;
    expect(reads(net)).toEqual(['c3', 'c2']); expect(attributing(app)).toBe(false); expect(state(app)).toBe('ready'); expect(shown(app)!.status).toMatch(/^Last complete read: /);
    expect(own(app)).toContain('Campaigns that use this module: 1 of the 1 recent campaign checked'); expect(own(app)).toContain('The module of 2 recent campaigns has not been read yet.');
    Object.assign(net.routes, details(2)); await load(app); expect(reads(net)).toEqual(['c3', 'c2', 'c2', 'c1']); expect(own(app)[0]).toBe('Campaigns that use this module: 3');
  });
  it('is not left reading when the server list is cancelled after new campaigns answered', async () => {
    const { app, net } = await start({ [CAMPAIGNS]: page(recorded(1)), ...details(1, 2) }); await load(app); net.routes[SERVER] = silent; net.routes[CAMPAIGNS] = page(recorded(2), recorded(1));
    const background = new AbortController(); const work = app.projects.readiness.load(background.signal); await tick(60); background.abort(); await work;
    expect(attributing(app)).toBe(false); expect(own(app)).toContain('The module of 1 recent campaign has not been read yet.'); expect(own(app)).not.toContain(TEXT.moduleReading);
  });
  it('is not left reading when a newer read took over and was cancelled', async () => {
    const slow = deferred(); const { app, net } = await start({ [CAMPAIGNS]: page(recorded(2), recorded(1)), ...details(1), 'GET /campaigns/c2': slow.handler }); const first = load(app); await tick(80); expect(attributing(app)).toBe(true);
    net.routes[USED] = silent; const background = new AbortController(); const second = app.projects.readiness.load(background.signal); await tick(60); background.abort(); await second;
    slow.resolve(detail(2)); await first; expect(reads(net)).toEqual(['c2']); expect(attributing(app)).toBe(false); expect(own(app)).toEqual(['The module of 2 recent campaigns has not been read yet.']);
  });
  it('reads no further after another project, a closed screen or a refusal elsewhere', async () => {
    const ends: [string, (app: App, net: Awaited<ReturnType<typeof start>>['net']) => unknown][] = [['project', app => app.workspace.select({ id: 'proj2', name: 'Other' })], ['screen', app => app.projects.readiness.leave()],
      ['refusal', async (app, net) => { net.routes[USED] = { status: 403 }; await app.projects.modules.load().catch(() => {}); }]];
    for (const [name, end] of ends) {
      const slow = deferred(); const { app, net } = await start({ [CAMPAIGNS]: page(recorded(2), recorded(1)), ...details(1), 'GET /campaigns/c2': slow.handler }); const work = load(app); await tick(80); expect(reads(net), name).toEqual(['c2']);
      await end(app, net); slow.resolve(detail(2)); await work; expect(reads(net), name).toEqual(['c2']);
      if (name === 'screen') { expect(attributing(app)).toBe(false); expect(app.projects.readiness.card.get()!.modules.size).toBe(0); } else expect(shown(app), name).toBeNull();
    }
  });
  it('uses no answer about another campaign, project or spec', async () => {
    for (const fields of [{ id: 'c9' }, { project_id: 'proj2' }, { spec_digest: 'd9' }, { spec: null }, { spec: { module_id: 7 } }]) {
      const { app } = await start({ [CAMPAIGNS]: page(recorded(1)), 'GET /campaigns/c1': detail(1, 'tessera.robotics', fields) }); await load(app); expect(own(app)).toEqual(['The module of 1 recent campaign could not be read.']);
    }
  });
});

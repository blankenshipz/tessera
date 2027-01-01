import { readFileSync } from 'node:fs';
import { describe, expect, it } from 'vitest';
import { summarizeLevel, summarizePostures } from '../../src/features/agents/autonomy';
import { GLANCE_CONNECTIONS, GLANCE_TEXT as TEXT, GLANCE_TITLE, glanceLabel, glanceParts, glanceShown, glanceView, mergeGlance, summarizeConnectors, summarizeModules, summarizeWaiting, type GlanceAnswers, type GlancePart } from '../../src/features/projects/glance';
import { desktop, hasDesktop } from '../desktop';
import { AGENT, HUMAN, OWNER, PROJECT, signedIn, tick, type Handler, type Reply } from '../fakes';

const NOW = Date.UTC(2030, 0, 1); const AT = '2030-01-01T00:00:00.000Z'; const LATER = '2030-01-01T01:00:00.000Z';
const time = (value: string) => `<${value}>`;
const ALL: GlancePart[] = ['level', 'modules', 'inbox', 'agents', 'connectors'];
const LEVEL = 'GET /projects/proj1/involvement'; const USED = 'GET /projects/proj1/modules'; const INBOX = 'GET /projects/proj1/inbox'; const AGENTS = 'GET /projects/proj1/agents'; const LINKS = 'GET /mcp-connections';
const PATHS = [LEVEL, USED, INBOX, AGENTS, LINKS];

const level = (effective = 'escalation', configured: string | null = effective) => ({ project_id: 'proj1', configured_level: configured, effective_level: effective, downgrades: [], scopes: [] });
const module = (name: string, changes = {}) => ({ module_id: `tessera.${name}`, installed: true, enabled: true, ...changes });
const inbox = (total: unknown, sources: unknown[] = []) => ({ items: [], next_cursor: null, counts: { total, overdue: 0 }, sources_unavailable: sources });
const agent = (state: string, changes = {}) => ({ agent: 'agent-private', paused: false, killed: false, reported_at: AT, state, ...changes });
const link = (state = 'active', changes = {}) => ({ connection_id: 'link-private', connector_id: 'hub-private', state, external_account_label: 'label-private', ...changes });
const links = (connections: unknown, next_offset: unknown = null) => ({ connections, next_offset });
const many = (count: number) => Array.from({ length: count }, () => link());

const full = (changes: Partial<GlanceAnswers> = {}): GlanceAnswers => ({ level: summarizeLevel(level(), 'proj1'), modules: summarizeModules({ modules: [module('trading')] }), inbox: summarizeWaiting(inbox(2)),
  agents: summarizePostures({ agents: [agent('running'), agent('idle')] }, NOW), connectors: summarizeConnectors(links([link()])), ...changes });
const none = (): GlanceAnswers => ({ level: null, modules: null, inbox: null, agents: null, connectors: null });
const nothing = () => full({ modules: summarizeModules({ modules: [] }), inbox: summarizeWaiting(inbox(0)), agents: summarizePostures({ agents: [] }, NOW), connectors: summarizeConnectors(links([])) });
const shown = (changes: Partial<GlanceAnswers> = {}) => glanceView(mergeGlance(null, full(changes), AT), ALL, time);
const tile = (name: GlancePart, changes: Partial<GlanceAnswers> = {}) => shown(changes).tiles.find(found => found.name === name)!;

describe('glance strip rules', () => {
  it('says each part in plain words, and names where three of them lead', () => {
    expect(shown().tiles.map(({ title, value, target }) => [title, value, target])).toEqual([['Involvement level', 'Escalation', null], ['Domain modules', 'Trading', null], ['Open escalations', '2 waiting', 'Inbox & involvement'],
      ['Hosted agents', '1 running of 2', 'Hosted agents'], ['External connectors', '1 active', 'MCP connectors']]);
    expect(shown().status).toBe(`Read at <${AT}>.`); expect(glanceLabel(tile('inbox'))).toBe('Open escalations: 2 waiting. Open Inbox & involvement.'); expect(glanceLabel(tile('modules'))).toBe('Domain modules: Trading.');
  });
  it('names the three levels, says when one was lowered, and never shows an unknown one', () => {
    const of = (...args: Parameters<typeof level>) => tile('level', { level: summarizeLevel(level(...args), 'proj1') });
    expect(['hands_on', 'escalation', 'autonomous'].map(name => of(name).value)).toEqual(['Hands-on', 'Escalation', 'Autonomous']);
    expect(of('hands_on', 'autonomous')).toMatchObject({ value: 'Hands-on', note: 'Set to Autonomous, but lowered.' }); expect(of('private').value).toBe('Not recognized');
  });
  it('names known modules in a fixed order and only counts another one', () => {
    const modules = summarizeModules({ modules: [module('worldsim'), module('robotics', { enabled: false }), module('trading'), module('materials'), { module_id: 'private.thing' }] });
    expect(tile('modules', { modules })).toMatchObject({ value: 'Trading, Materials science, Robotics, World simulation, 1 other', note: '1 cannot be used on this server now.', attention: true });
    for (const odd of [null, {}, { modules: 'x' }, { modules: [null] }]) expect(() => summarizeModules(odd)).toThrow('modules of this project');
  });
  it('points out agents and connections that need attention', () => {
    const agents = summarizePostures({ agents: [agent('waiting_outcome'), agent('idle', { reported_at: null })] }, NOW);
    expect(agents).toMatchObject({ waiting: 1, stale: 1 }); expect(tile('agents', { agents })).toMatchObject({ value: '0 running of 2', note: '1 waiting on an unknown outcome. 1 not reporting lately.', attention: true });
    const connectors = summarizeConnectors(links([link(), link('reauth_required'), link('active', { pending_flow: {} }), link('revoked')])); expect(tile('connectors', { connectors })).toMatchObject({ value: '2 active · 2 need attention', attention: true });
  });
  it('says at least when more records exist or may exist', () => {
    expect(tile('inbox', { inbox: summarizeWaiting(inbox(4, [{ source: 'gates' }])) })).toMatchObject({ value: 'at least 4 waiting', note: TEXT.sources });
    expect(tile('agents', { agents: summarizePostures({ agents: Array.from({ length: 200 }, () => agent('running')) }, NOW) }).value).toBe('at least 200 running of at least 200');
    expect(tile('connectors', { connectors: summarizeConnectors(links(many(2), 2)) }).value).toBe('at least 2 active'); expect(tile('connectors', { connectors: summarizeConnectors(links([link(), null])) }).value).toBe('at least 1 active');
    expect(summarizeConnectors(links(many(GLANCE_CONNECTIONS))).partial).toBe(false); expect(summarizeConnectors({ connections: many(GLANCE_CONNECTIONS) }).partial).toBe(true); expect(() => summarizeConnectors({})).toThrow('MCP connections');
    for (const odd of [null, {}, inbox('4'), inbox(-1)]) expect(() => summarizeWaiting(odd)).toThrow('inbox count');
  });
  it('says when a project is empty, but not when a count may be too low', () => {
    expect(shown(nothing()).status).toBe(`${TEXT.empty} Read at <${AT}>.`); expect(shown(nothing()).tiles.map(found => found.value)).toEqual(['Escalation', 'None', 'Nothing waiting', 'None', 'None']);
    const unsure = { ...nothing(), inbox: summarizeWaiting(inbox(0, [{}])) }; expect(tile('inbox', unsure).value).toBe('None found'); expect(shown(unsure).status).toBe(`Read at <${AT}>.`);
  });
  it('lets no name, label or identifier leave a record', () => { expect(JSON.stringify(full())).not.toContain('private'); expect(JSON.stringify(shown())).not.toContain('private'); });
  it('gives the owner and enrolled people every tile, and anyone else only the modules', () => {
    for (const person of [OWNER, HUMAN]) expect(glanceParts(person)).toEqual(ALL);
    // The MCP routes need to know that this is the owner or an enrolled person.
    expect(glanceParts({ role: 'human', kind: null })).toEqual(['level', 'modules', 'inbox', 'agents']);
    for (const other of [AGENT, { role: 'agent', kind: 'local_owner' }, null]) expect(glanceParts(other)).toEqual(['modules']);
  });
});

describe.skipIf(!hasDesktop)('parity with the desktop strip', () => {
  const LEVELS = [level(), level('hands_on', 'autonomous'), level('hands_on', null), level('odd', 'autonomous'), level('hands_on', 'odd'), level('constructor')];
  const MODULES = [[], [module('trading')], [module('worldsim'), module('materials', { installed: false }), module('robotics', { enabled: false }), { module_id: 'other' }, module('trading'), module('trading')], [null], 'x'];
  const WAITING = [inbox(0), inbox(3), inbox(0, [{}]), inbox(3, [{}]), inbox('3'), inbox(-1), inbox(1.5), {}];
  const HOSTED = [[], [agent('running')], [agent('waiting_outcome'), agent('idle', { reported_at: null }), agent('stopped')], [null, agent('running')], Array.from({ length: 200 }, () => agent('running'))];
  const CONNECTIONS = [[], [link()], [link('pending')], [link(), link('reauth_required', { pending_flow: {} }), link('active', { pending_flow: {} }), link('revoked', { pending_flow: {} })], [null, {}, link('constructor'), link()], many(GLANCE_CONNECTIONS), 'x'];
  const attempt = (work: () => unknown) => { try { return work(); } catch { return 'failed'; } };

  it('uses the same words and bound', async () => {
    const theirs = await desktop('project-glance.mjs'); expect(TEXT).toEqual(theirs.GLANCE_TEXT); expect(GLANCE_CONNECTIONS).toBe(theirs.GLANCE_CONNECTIONS);
    expect(readFileSync(new URL('../../../desktop/index.html', import.meta.url), 'utf8')).toContain(`>${GLANCE_TITLE}</h2>`);
    for (const identity of [OWNER, HUMAN, AGENT, { role: 'human', kind: 'other' }, { role: 'human', kind: null }, { role: null, kind: 'local_owner' }, null]) expect(glanceParts(identity)).toEqual(theirs.glanceParts(identity));
  });
  it('shows the same summaries, tiles and status', async () => {
    const theirs = await desktop('project-glance.mjs'); const answers: GlanceAnswers[] = [full(), nothing(), none()];
    const compare = <P extends GlancePart>(name: P, mine: () => GlanceAnswers[P], other: () => unknown) => {
      const found = attempt(mine); expect(found).toEqual(attempt(other)); if (found !== 'failed') for (const base of [full(), nothing()]) answers.push({ ...base, [name]: found });
    };
    for (const modules of MODULES) compare('modules', () => summarizeModules({ modules }), () => theirs.summarizeModules({ modules }));
    for (const page of WAITING) compare('inbox', () => summarizeWaiting(page), () => theirs.summarizeWaiting(page));
    for (const list of CONNECTIONS) for (const next of [null, undefined, 200]) { const reply = { connections: list, next_offset: next }; compare('connectors', () => summarizeConnectors(reply), () => theirs.summarizeConnectors(reply)); }
    for (const view of LEVELS) answers.push(full({ level: summarizeLevel(view, 'proj1') }));
    for (const agents of HOSTED) answers.push(full({ agents: summarizePostures({ agents }, NOW) }));
    for (let mask = 0; mask < 32; mask++) answers.push(Object.fromEntries(ALL.map((name, index) => [name, mask & (1 << index) ? full()[name] : null])) as unknown as GlanceAnswers);
    // Only the capital letters of one screen title differ.
    const same = (view: unknown) => JSON.parse(JSON.stringify(view).replaceAll('MCP Connectors', 'MCP connectors'));
    for (const fresh of answers) for (const before of [null, mergeGlance(null, full(), AT)]) {
      const mine = mergeGlance(before, fresh, LATER); expect(mine).toEqual(theirs.mergeGlance(before, fresh, LATER));
      for (const names of [ALL, ['modules'] as GlancePart[]]) expect(glanceView(mine, names, time)).toEqual(same(theirs.glanceView(mine, names, { formatTime: time })));
    }
  });
});

const good = (): Record<string, Reply | Handler> => ({ [LEVEL]: { json: level() }, [USED]: { json: { modules: [module('trading')] } }, [INBOX]: { json: inbox(2) }, [AGENTS]: { json: { agents: [agent('running'), agent('idle')] } }, [LINKS]: { json: links([link()]) } });
const start = (routes: Record<string, Reply | Handler> = {}, identity?: Record<string, unknown>) => signedIn({ routes: { ...good(), ...routes }, ...(identity ? { identity } : {}) });
type App = Awaited<ReturnType<typeof start>>['app'];
/** As the workspace screen does it. */
const load = (app: App, signal?: AbortSignal) => { const counted = app.workspace.isHuman() ? app.inbox.loadCount(signal) : null; counted?.catch(() => {}); return app.projects.loadCards(counted, signal); };
const state = (app: App) => app.projects.glance.state.get();
const view = (app: App) => glanceShown(state(app), app.projects.glance.names(), time);
const values = (app: App) => Object.fromEntries(view(app).tiles.map(found => [found.name, found.value]));
const silent: Handler = () => new Promise<Reply>(() => {});
function deferred() { let resolve!: (reply: Reply) => void; const reply = new Promise<Reply>(done => { resolve = done; }); return { handler: () => reply, resolve }; }
const interrupted = async (app: App) => { const background = new AbortController(); const work = load(app, background.signal); await tick(60); background.abort(); await work; };
const GOOD = { level: 'Escalation', modules: 'Trading', inbox: '2 waiting', agents: '1 running of 2', connectors: '1 active' };
const READING = { status: TEXT.reading, tiles: [] }; const REFUSED = { status: TEXT.refused, tiles: [] };

describe('glance strip reads', () => {
  it.each([['the owner', OWNER], ['an enrolled person', HUMAN]])('sends five existing reads once for %s', async (_name, identity) => {
    const { app, net } = await start({}, identity); net.calls.length = 0; expect(view(app)).toEqual(READING); await load(app);
    expect(net.calls.map(call => `${call.method} ${call.path}`).sort()).toEqual([LEVEL, USED, `${INBOX}?include_snoozed=false&limit=1`, AGENTS, `${LINKS}?offset=0&limit=200`].sort());
    expect(values(app)).toEqual(GOOD); expect(view(app).status).toBe(`Read at <${AT}>.`);
  });
  it('reads and shows only the modules for a credential that is not a person’s', async () => {
    const { app, net } = await start({}, AGENT); net.calls.length = 0; await load(app); expect(net.calls.map(call => `${call.method} ${call.path}`)).toEqual([USED]); expect(values(app)).toEqual({ modules: 'Trading' }); expect(view(app).status).toBe(`Read at <${AT}>.`);
  });
  it('waits for every part before the first one is shown', async () => {
    const slow = deferred(); const { app } = await start({ [AGENTS]: slow.handler }); const work = load(app); await tick(60); expect(view(app)).toEqual(READING); slow.resolve({ json: { agents: [] } }); await work; expect(values(app)).toEqual({ ...GOOD, agents: 'None' });
  });
  it.each([408, 429, 500, 503])('keeps the last values, marked as possibly out of date, after a %i', async status => {
    const { app, net } = await start(); await load(app);
    for (const path of PATHS) { Object.assign(net.routes, good()); net.routes[path] = { status }; await load(app); expect(values(app)).toEqual(GOOD); expect(view(app).status).toBe(TEXT.partial); expect(view(app).tiles.filter(found => found.note.includes('may be out of date'))).toHaveLength(1); }
    for (const path of PATHS) net.routes[path] = { status }; await load(app); expect(view(app).tiles.every(found => found.note.startsWith(`Read at <${AT}>; may be out of date.`) && found.attention)).toBe(true);
    Object.assign(net.routes, good()); await load(app); expect(view(app).status).toBe(`Read at <${AT}>.`);
  });
  it('marks a part that was never read, and says when nothing could be read', async () => {
    const { app } = await start({ [AGENTS]: { status: 408 } }); await load(app); expect(view(app).tiles.find(found => found.name === 'agents')).toMatchObject({ value: 'Not known', note: TEXT.missing }); expect(values(app)).toEqual({ ...GOOD, agents: 'Not known' });
    const other = await start(Object.fromEntries(PATHS.map(path => [path, { status: 503 }]))); await load(other.app); expect(view(other.app)).toEqual({ status: TEXT.failed, tiles: [] });
  });
  it('treats an unusable reply as a failed part', async () => {
    const { app } = await start({ [LEVEL]: { json: { ...level(), project_id: 'proj2' } }, [LINKS]: { json: {} }, [INBOX]: { json: { ...inbox(1), counts: {} } } }); await load(app); expect(values(app)).toEqual({ ...GOOD, level: 'Not known', inbox: 'Not known', connectors: 'Not known' });
  });
  it.each(PATHS.flatMap(path => [403, 404].map((status): [string, number] => [path, status])))('clears the strip when %s is refused with %i, until a later read', async (path, status) => {
    const { app, net } = await start(); await load(app); const slow = deferred(); const other = path === LEVEL ? AGENTS : LEVEL;
    net.routes[path] = { status }; net.routes[other] = slow.handler; const work = load(app); await tick(60); expect(view(app)).toEqual(REFUSED);
    slow.resolve(good()[other] as Reply); await work; expect(view(app)).toEqual(REFUSED); Object.assign(net.routes, good()); await load(app); expect(values(app)).toEqual(GOOD);
  });
  it('drops everything when the session ends with a 401', async () => { const { app, net } = await start(); await load(app); net.routes[AGENTS] = { status: 401 }; await load(app); expect(view(app).tiles).toEqual([]); expect(app.session.status()).toBeNull(); });
  it.each([...PATHS.map(path => [path, [path]] as [string, string[]]), ['every read', PATHS]])('changes nothing when %s is cancelled, not even the parts that answered', async (_name, paths) => {
    const { app, net } = await start(); await load(app); const before = state(app);
    Object.assign(net.routes, { [LEVEL]: { json: level('autonomous') }, [USED]: { json: { modules: [] } }, [INBOX]: { status: 503 }, [AGENTS]: { json: { agents: [] } }, [LINKS]: { status: 408 } }); for (const path of paths) net.routes[path] = silent;
    await interrupted(app); expect(state(app)).toBe(before); Object.assign(net.routes, good()); await load(app); expect(values(app)).toEqual(GOOD);
  });
  it('is still reading after the first read was cancelled', async () => { const { app } = await start({ [LINKS]: silent }); await interrupted(app); expect(view(app)).toEqual(READING); });
  it('keeps a refusal that arrived before the cancel', async () => { const { app, net } = await start(); await load(app); Object.assign(net.routes, { [LINKS]: silent, [INBOX]: { status: 403 } }); await interrupted(app); expect(view(app)).toEqual(REFUSED); });
  it.each(PATHS)('ignores an answer of %s for the project that was left', async path => {
    const slow = deferred(); const { app, net } = await start(); await load(app); net.routes[path] = slow.handler; const work = load(app); await tick(60);
    app.workspace.select({ id: 'proj2', name: 'Other' }); expect(view(app)).toEqual(READING); slow.resolve({ status: 403 }); await work; expect(view(app)).toEqual(READING);
    Object.assign(net.routes, good()); app.workspace.select(PROJECT); await load(app); expect(values(app)).toEqual(GOOD);
  });
  it('ignores an older answer that arrives after a newer one', async () => {
    const slow = deferred(); const { app, net } = await start({ [AGENTS]: slow.handler }); const first = load(app); await tick(60); net.routes[AGENTS] = { json: { agents: [] } }; await load(app); slow.resolve(good()[AGENTS] as Reply); await first; expect(values(app).agents).toBe('None');
  });
  it('asks for the modules once more when a change of them replaced the read', async () => {
    const slow = deferred(); const { app, net } = await start({ [USED]: slow.handler }); const work = load(app); await tick(60); net.routes[USED] = { json: { modules: [module('materials')] } }; await app.projects.modules.loadUsed(); slow.resolve(good()[USED] as Reply); await work; expect(values(app)).toEqual({ ...GOOD, modules: 'Materials science' });
  });
  it('is cleared when another screen finds that the modules are refused', async () => {
    const { app, net } = await start(); await load(app); app.projects.glance.leave(); net.routes[USED] = { status: 403 }; await app.projects.modules.load().catch(() => {}); expect(view(app)).toEqual(REFUSED);
  });
  it('says that it reads again after the screen was closed, until a full read confirms it', async () => {
    const { app, net } = await start(); await load(app); app.projects.glance.leave(); expect(view(app).status).toBe(TEXT.refreshing); expect(values(app)).toEqual(GOOD);
    net.routes[LINKS] = silent; await interrupted(app); expect(view(app).status).toBe(TEXT.refreshing); Object.assign(net.routes, good()); await load(app); expect(view(app).status).toBe(`Read at <${AT}>.`);
  });
});

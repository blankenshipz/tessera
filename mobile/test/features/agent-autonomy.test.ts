import { readFileSync } from 'node:fs';
import { describe, expect, it } from 'vitest';
import { ApiError, statusKind } from '../../src/core/errors';
import { AUTONOMY_AGENTS, AUTONOMY_GRANTS, AUTONOMY_INBOX_PAGE, AUTONOMY_INBOX_PAGES, AUTONOMY_INTRO, AUTONOMY_PARTS, AUTONOMY_TEXT as TEXT, AUTONOMY_TITLE, autonomyRefusal, autonomyRows, autonomyState, autonomyStatus, autonomyView,
  mergeAutonomy, readInboxPages, summarizeEscalations, summarizeLevel, summarizePostures, summarizeProjectGrants, type AutonomyAnswers, type AutonomyPart } from '../../src/features/agents/autonomy';
import type { InboxPage } from '../../src/features/inbox/model';
import { desktop, hasDesktop } from '../desktop';
import { AGENT, OWNER, PROJECT, signedIn, tick, type Handler, type Reply } from '../fakes';

const NOW = Date.UTC(2030, 0, 1); const AT = '2030-01-01T00:00:00Z';
const LEVEL = 'GET /projects/proj1/involvement'; const AGENTS = 'GET /projects/proj1/agents'; const INBOX = 'GET /projects/proj1/inbox'; const GRANTS = 'GET /projects/proj1/mcp-grants';
const PATHS = [LEVEL, AGENTS, INBOX, GRANTS];
const level = (changes = {}) => ({ project_id: 'proj1', configured_level: 'escalation', effective_level: 'escalation', downgrades: [], scopes: [], ...changes });
const agent = (changes = {}) => ({ agent: 'scout', paused: false, killed: false, reported_at: AT, state: 'idle', ...changes });
const item = (id: string, changes = {}) => ({ item_id: id, project_id: 'proj1', state: 'open', overdue: false, ...changes });
const page = (items: unknown[], changes = {}) => ({ items, next_cursor: null, sources_unavailable: [], ...changes }) as unknown as InboxPage;
const grant = (changes = {}) => ({ grant_id: 'g', connection_id: 'link1', status: 'active', expired: false, expires_at: '2030-07-01T00:00:00Z', ...changes });
const postures = (agents: unknown) => summarizePostures({ agents }, NOW);
const inbox = (items: unknown[], more = false) => summarizeEscalations({ pages: [page(items)], more }, 'proj1');
const grants = (list: unknown, changes = {}) => summarizeProjectGrants({ grants: list, next_offset: null, ...changes }, NOW);
const none = () => ({ level: summarizeLevel(level(), 'proj1'), agents: postures([]), escalations: inbox([]), grants: grants([]) });
const some = () => ({ ...none(), agents: postures([agent()]) });
const rowOf = (answers: Partial<AutonomyAnswers>, name: AutonomyPart) => { const row = autonomyRows(mergeAutonomy(null, { ...some(), ...answers })).find(found => found.name === name)!; return [row.value, ...row.details].join(' '); };

describe('autonomy card rules', () => {
  it('names the level in plain words, and why it was lowered', () => {
    const text = (changes: object) => rowOf({ level: summarizeLevel(level(changes), 'proj1') }, 'level');
    expect(text({})).toMatch(/^Escalation Escalation: a signed delegation/); expect(text({})).not.toContain('lowered');
    expect(text({ configured_level: 'autonomous', effective_level: 'autonomous' })).toMatch(/^Autonomous /);
    expect(text({ configured_level: 'autonomous', effective_level: 'hands_on', downgrades: ['no_valid_delegation'] })).toMatch(/^Hands-on \(set to Autonomous, lowered because no delegation is usable/);
    expect(text({ configured_level: 'autonomous', effective_level: 'hands_on' })).toContain('Why it was lowered was not reported.');
    expect(text({ configured_level: null, effective_level: 'hands_on' })).toContain('No level is set for this project.');
    expect(text({ effective_level: 'x\u202ey\nz' })).not.toMatch(/[\u202e\n]/);
  });
  it('treats a level of another project, or none, as a failed read', () => { for (const view of [null, [], {}, level({ project_id: 'p2' }), level({ effective_level: null })]) expect(() => summarizeLevel(view, 'proj1')).toThrow('involvement level'); });
  it('counts overlapping postures, with the kill before the pause and the stop', () => {
    const found = postures([agent({ state: 'running', paused: true }), agent({ state: 'stopped' }), agent({ paused: true, killed: true, state: 'stopped' }), agent({ state: 'killed' }), agent({ paused: true, parked_runs: [{ state: 'waiting_outcome' }, {}] }),
      agent({ parked_runs: [{ state: 'new_state' }] }), agent({ health: { code: 'tick_failed' } }), agent({ reported_at: null })]);
    expect(found).toEqual({ total: 8, running: 1, paused: 2, stopped: 1, killed: 2, waiting: 1, mayWait: 2, stale: 1, malformed: 0, capped: false, partial: false });
    const text = rowOf({ agents: found }, 'agents'); for (const part of ['8 in this project', 'Running: 1.', 'Paused: 2.', 'Stopped: 1.', 'Killed: 2.', 'Waiting on an unknown outcome: 1.', 'May be waiting on an unknown outcome: 2 more.', TEXT.overlap]) expect(text).toContain(part);
  });
  it('says at least when agents are malformed or the list is full', () => {
    expect(rowOf({ agents: postures([agent(), null, agent({ killed: 'no' })]) }, 'agents')).toMatch(/^at least 1 in this project.*2 agent record\(s\) could not be recognized/);
    expect(postures(Array.from({ length: AUTONOMY_AGENTS }, () => agent()))).toMatchObject({ capped: true, partial: true });
  });
  it('counts new and seen items of this project once, without snoozed ones', () => {
    const found = inbox([item('a'), item('a'), item('b', { state: 'acknowledged', overdue: true }), item('c', { state: 'snoozed' }), item('d', { state: 'closed' }), item('e', { project_id: 'p2' })]);
    expect(found).toMatchObject({ open: 2, overdue: 1, foreign: 1, malformed: 0, partial: false }); expect(rowOf({ escalations: found }, 'escalations')).toMatch(/^2 waiting for you Overdue: 1\./);
  });
  it('reads the inbox up to a bound and then says at least', async () => {
    let reads = 0; const long = await readInboxPages(async () => page([item(`i${++reads}`)], { next_cursor: `c${reads}` })); expect(reads).toBe(AUTONOMY_INBOX_PAGES);
    expect(rowOf({ escalations: summarizeEscalations(long, 'proj1') }, 'escalations')).toMatch(/^at least 5 waiting for you/);
  });
  it('tells expired grants apart, follows next_offset and shows only counts', () => {
    const secret = { agent_principal_id: 'secret', external_account_label: 'secret', token: 'secret', connection_id: 'secret', arguments: 'secret' };
    const found = grants([grant(secret), grant({ ...secret, expired: true }), grant({ expires_at: '2029-12-31T00:00:00Z' })]); expect(found).toEqual({ active: 1, expired: 2, malformed: 0, more: false, partial: false });
    expect(rowOf({ grants: found }, 'grants')).toMatch(/^1 Expired but still listed: 2\./); expect(rowOf({ grants: found }, 'grants')).not.toContain('secret');
    const full = Array.from({ length: AUTONOMY_GRANTS }, () => grant()); expect(grants(full).more).toBe(false); expect(rowOf({ grants: grants(full, { next_offset: 200 }) }, 'grants')).toMatch(/^at least 200 /);
    expect(grants(full, { next_offset: undefined }).more).toBe(true);
  });
  it('calls only 401, 403 and 404 a refusal', () => {
    for (const status of [401, 403, 404]) expect(autonomyRefusal(new ApiError(statusKind(status), 'x', { status }))).toBe(true);
    for (const error of [null, new Error('403'), new ApiError('network', 'x'), ...[408, 409, 429, 500, 503].map(status => new ApiError(statusKind(status), 'x', { status }))]) expect(autonomyRefusal(error)).toBe(false);
  });
  it('marks a failed part as old until it is read again', () => {
    const first = mergeAutonomy(null, some()); const next = mergeAutonomy(first, { ...some(), agents: null });
    expect(next).toEqual({ ...first, agents: { ...first.agents, old: true } }); expect(mergeAutonomy(next, some())).toEqual(first);
  });
});

describe.skipIf(!hasDesktop)('parity with the desktop autonomy card', () => {
  const STATES = ['idle', 'running', 'paused', 'stopped', 'killed', 'waiting_outcome', 'waiting_owner', 'constructor', undefined, null, 7];
  const AGENTS_FOUND: unknown[][] = [[], [null], [{}], [agent({ agent: '' })], [agent({ paused: 1 })], ...STATES.flatMap(state => [false, true].flatMap(paused => [false, true].map(killed => [agent({ state, paused, killed })]))),
    ...[{ parked_runs: [{ state: 'waiting_outcome' }, null] }, { parked_runs: 'x' }, { health: { code: 'tick_failed' } }, { health: { parked_since: 1 } }, { status: { state: 'running' }, state: undefined }, { reported_at: null }, { reported_at: '2029-12-31T00:00:00Z' }].map(changes => [agent(changes)]), Array.from({ length: 200 }, () => agent())];
  const ITEMS = [[], [item('a')], [item('a'), item('a'), item('b', { state: 'acknowledged', overdue: true })], [item('c', { state: 'snoozed' }), item('d', { state: 'closed' })], [item('e', { project_id: 'p2' }), item('f', { project_id: undefined })], [null, 'x', item(''), item('g', { state: 'constructor' }), item('h', { state: ['open'] })]];
  const GRANTS_FOUND = [[], [grant()], [grant({ expired: true })], [grant({ expires_at: AT }), grant({ expires_at: 'never' }), grant({ expires_at: undefined }), grant({ expires_at: null })], [null, {}, grant({ status: 'revoked' }), grant({ status: undefined })], Array.from({ length: 200 }, () => grant())];
  const LEVELS = [level(), level({ configured_level: null }), level({ configured_level: 'autonomous', effective_level: 'hands_on' }), level({ effective_level: 'new_level' }), level({ downgrades: 'x' }), ...['no_valid_delegation', 'creator_credential_changed', 'delegation_budget_reached', 'involvement_unknown', 'constructor', 'new_reason', 'a\nb', 7].map(code => level({ configured_level: 'autonomous', effective_level: 'hands_on', downgrades: [code] }))];

  it('uses the same words and bounds', async () => {
    const theirs = await desktop('agent-autonomy-overview.mjs'); const hub = await desktop('mcp-hub-health.mjs');
    expect(TEXT).toEqual(theirs.AUTONOMY_TEXT); expect(AUTONOMY_PARTS).toEqual(theirs.AUTONOMY_PARTS);
    expect([AUTONOMY_INBOX_PAGE, AUTONOMY_INBOX_PAGES, AUTONOMY_GRANTS, AUTONOMY_AGENTS]).toEqual([theirs.AUTONOMY_INBOX_PAGE, theirs.AUTONOMY_INBOX_PAGES, theirs.AUTONOMY_GRANTS, hub.HUB_AGENTS]);
    const html = readFileSync(new URL('../../../desktop/index.html', import.meta.url), 'utf8'); expect(html).toContain(`>${AUTONOMY_TITLE.replace('&', '&amp;')}</h2><p class="muted">${AUTONOMY_INTRO}</p>`);
  });
  it('shows the same summaries, rows and status', async () => {
    const theirs = await desktop('agent-autonomy-overview.mjs');
    const answers: AutonomyAnswers[] = [none(), some()];
    for (const view of LEVELS) { const found = summarizeLevel(view, 'proj1'); expect(found).toEqual(theirs.summarizeLevel(view, 'proj1')); answers.push({ ...some(), level: found }); }
    for (const agents of AGENTS_FOUND) { const found = postures(agents); expect(found).toEqual(theirs.summarizePostures({ agents }, NOW)); answers.push({ ...none(), agents: found }); }
    for (const items of ITEMS) for (const more of [false, true]) for (const sources of [[], [{ source: 'gates' }]]) { const pages = { pages: [page(items, { sources_unavailable: sources })], more }; const found = summarizeEscalations(pages, 'proj1'); expect(found).toEqual(theirs.summarizeEscalations(pages, 'proj1')); answers.push({ ...none(), escalations: found }); }
    for (const list of GRANTS_FOUND) for (const next_offset of [null, undefined, 200]) { const found = grants(list, { next_offset }); expect(found).toEqual(theirs.summarizeProjectGrants({ grants: list, next_offset }, NOW)); answers.push({ ...none(), grants: found }); }
    for (let mask = 0; mask < 16; mask++) answers.push(Object.fromEntries(AUTONOMY_PARTS.map((name, index) => [name, mask & (1 << index) ? some()[name] : null])) as unknown as AutonomyAnswers);
    for (const fresh of answers) for (const before of [null, mergeAutonomy(null, some())]) {
      const mine = mergeAutonomy(before, fresh); const other = theirs.mergeAutonomy(before, fresh); expect(mine).toEqual(other);
      expect(autonomyState(mine)).toBe(theirs.autonomyState(other)); expect(autonomyStatus(mine)).toBe(theirs.autonomyStatus(other)); expect(autonomyRows(mine)).toEqual(theirs.autonomyRows(other));
    }
  });
});

const good = (): Record<string, Reply | Handler> => ({ [LEVEL]: { json: level() }, [AGENTS]: { json: { agents: [agent({ state: 'running' })] } }, [INBOX]: { json: page([item('a')]) }, [GRANTS]: { json: { grants: [grant()], next_offset: null } }, 'GET /projects/proj1/agent-questions': { json: { questions: [] } } });
const start = (routes: Record<string, Reply | Handler> = {}, identity?: Record<string, unknown>) => signedIn({ routes: { ...good(), ...routes }, ...(identity ? { identity } : {}) });
type App = Awaited<ReturnType<typeof start>>['app'];
const load = (app: App, signal?: AbortSignal) => app.agents.autonomy.load(signal);
const view = (app: App) => autonomyView(app.agents.autonomy.state.get());
const row = (app: App, name: AutonomyPart) => view(app).rows.find(found => found.name === name);
const silent: Handler = () => new Promise<Reply>(() => {});
function deferred() { let resolve!: (reply: Reply) => void; const reply = new Promise<Reply>(done => { resolve = done; }); return { handler: () => reply, resolve }; }
const interrupted = async (app: App) => { const background = new AbortController(); const work = load(app, background.signal); await tick(60); background.abort(); await work; };

describe('autonomy card reads', () => {
  it.each([['the owner', OWNER], ['an enrolled person', undefined]])('composes four existing reads for %s', async (_name, identity) => {
    const { app, net } = await start({}, identity); net.calls.length = 0; expect(view(app)).toEqual({ status: TEXT.reading, rows: [] }); await load(app);
    expect(net.calls.map(call => `${call.method} ${call.path}`).sort()).toEqual([LEVEL, AGENTS, `${INBOX}?include_snoozed=false&limit=200`, `${GRANTS}?offset=0&limit=200&status=active`].sort());
    expect(view(app).status).toBe(TEXT.ready); expect(row(app, 'escalations')!.value).toBe('1 waiting for you'); expect(row(app, 'grants')!.value).toBe('1');
  });
  it('reads nothing for an agent credential', async () => { const { app, net } = await start({}, AGENT); net.calls.length = 0; await load(app); expect(net.calls).toHaveLength(0); expect(app.agents.autonomy.allowed()).toBe(false); });
  it('shares one agents request with the list, and asks again on the next refresh', async () => {
    const { app, net } = await start(); const { signal } = new AbortController();
    for (const times of [1, 2]) { await Promise.all([app.agents.load(signal), load(app, signal)]); expect(net.sent(AGENTS)).toHaveLength(times); }
    expect(row(app, 'agents')!.details).toContain('Running: 1. The host last reported a run at work; a pause does not stop it.'); expect(app.agents.agents.state.get().items).toHaveLength(1);
  });
  it('follows the cursor of the inbox', async () => {
    const { app, net } = await start({ [INBOX]: call => ({ json: call.path.includes('cursor=c1') ? page([item('b')]) : page([item('a')], { next_cursor: 'c1' }) }) });
    await load(app); expect(net.sent(INBOX)).toHaveLength(2); expect(row(app, 'escalations')!.value).toBe('2 waiting for you');
  });
  it('says when a project is empty', async () => {
    const { app } = await start({ [AGENTS]: { json: { agents: [] } }, [INBOX]: { json: page([]) }, [GRANTS]: { json: { grants: [], next_offset: null } } }); await load(app);
    expect(view(app).status).toBe(TEXT.empty); expect(view(app).rows.map(found => found.name)).toEqual(['level', 'grants']); expect(row(app, 'grants')!.details.join()).toContain('An enrolled person sees only the grants they gave.');
  });
  it.each([408, 429, 500, 503])('keeps the last values, marked as old, after a %i', async status => {
    const { app, net } = await start(); await load(app); net.routes[INBOX] = { status }; await load(app);
    expect(view(app).status).toContain('Could not be read again: Open escalations.'); expect(row(app, 'escalations')).toMatchObject({ value: '1 waiting for you', warning: TEXT.old }); expect(row(app, 'level')!.warning).toBeNull();
    for (const path of PATHS) net.routes[path] = { status }; await load(app); expect(view(app).rows.map(found => found.warning)).toEqual(Array(4).fill(TEXT.old));
    Object.assign(net.routes, good()); await load(app); expect(view(app).status).toBe(TEXT.ready);
  });
  it('names a part that was never read, and says when nothing could be read', async () => {
    const { app, net } = await start({ [GRANTS]: { status: 408 } }); await load(app); expect(row(app, 'grants')).toMatchObject({ value: 'Not known', warning: TEXT.missing });
    const other = await start(Object.fromEntries(PATHS.map(path => [path, { status: 503 }]))); await load(other.app); expect(view(other.app)).toEqual({ status: TEXT.failed, rows: [] }); expect(net.sent(GRANTS)).toHaveLength(1);
  });
  it.each(PATHS.flatMap(path => [403, 404].map((status): [string, number] => [path, status])))('clears the whole card at once when %s is refused with %i', async (path, status) => {
    const { app, net } = await start(); await load(app); const slow = deferred(); const other = path === LEVEL ? GRANTS : LEVEL;
    net.routes[path] = { status }; net.routes[other] = slow.handler; const work = load(app); await tick(60); expect(view(app)).toEqual({ status: TEXT.refused, rows: [] });
    slow.resolve(good()[other] as Reply); await work; expect(view(app)).toEqual({ status: TEXT.refused, rows: [] });
    net.routes[other] = { status: 408 }; net.routes[path] = good()[path]!; await load(app); expect(row(app, other === LEVEL ? 'level' : 'grants')!.value).toBe('Not known');
  });
  it('drops everything when the session ends with a 401', async () => {
    const { app, net } = await start(); await load(app); net.routes[LEVEL] = { status: 401 }; await load(app); expect(view(app).rows).toEqual([]); expect(app.session.status()).toBeNull();
  });
  it.each([...PATHS.map(path => [path, [path]] as [string, string[]]), ['every read', PATHS]])('keeps the confirmed card when %s is cancelled', async (_name, paths) => {
    const { app, net } = await start(); await load(app); const before = view(app); for (const path of paths) net.routes[path] = silent;
    await interrupted(app); expect(view(app)).toEqual(before); Object.assign(net.routes, good()); await load(app); expect(view(app).status).toBe(TEXT.ready);
  });
  it.each<[string, Reply]>([['a failure', { status: 503 }], ['a new value', { json: page([item('a'), item('b')]) }]])('applies nothing of a cancelled read, neither new values nor %s', async (_name, reply) => {
    const { app, net } = await start(); await load(app); const before = app.agents.autonomy.state.get(); net.routes[GRANTS] = silent; net.routes[INBOX] = reply;
    net.routes[AGENTS] = { json: { agents: [agent(), agent({ agent: 'b' })] } }; net.routes[LEVEL] = { json: level({ configured_level: 'autonomous', effective_level: 'autonomous' }) };
    await interrupted(app); expect(app.agents.autonomy.state.get()).toBe(before); expect(view(app).status).toBe(TEXT.ready);
    net.routes[GRANTS] = good()[GRANTS]!; await load(app); expect(row(app, 'agents')!.value).toBe('2 in this project'); expect(row(app, 'level')!.value).toBe('Autonomous');
  });
  it('keeps the marks of an earlier failure through a cancelled read', async () => {
    const { app, net } = await start(); await load(app); net.routes[INBOX] = { status: 503 }; await load(app); const before = app.agents.autonomy.state.get(); expect(row(app, 'escalations')!.warning).toBe(TEXT.old);
    net.routes[INBOX] = good()[INBOX]!; net.routes[GRANTS] = silent; await interrupted(app); expect(app.agents.autonomy.state.get()).toBe(before);
  });
  it('still clears the card for a refusal that arrived before the cancel, and a cancelled read does not lift it', async () => {
    const { app, net } = await start(); await load(app); net.routes[GRANTS] = silent; net.routes[INBOX] = { status: 403 }; await interrupted(app); expect(view(app)).toEqual({ status: TEXT.refused, rows: [] });
    net.routes[INBOX] = silent; await interrupted(app); expect(view(app).status).toBe(TEXT.refused);
  });
  it('shows no half card when the first read is cancelled', async () => { const { app } = await start({ [GRANTS]: silent }); await interrupted(app); expect(view(app)).toEqual({ status: TEXT.reading, rows: [] }); });
  it('ignores answers for the project that was left', async () => {
    const slow = deferred(); const { app } = await start(); await load(app); const before = app.agents.autonomy.state.get(); expect(before.card).not.toBeNull();
    app.workspace.select({ id: 'proj2', name: 'Other' }); expect(view(app)).toEqual({ status: TEXT.reading, rows: [] });
    app.workspace.select(PROJECT); const other = await start({ [LEVEL]: slow.handler }); const work = load(other.app); await tick(60); other.app.workspace.select({ id: 'proj2', name: 'Other' }); slow.resolve({ status: 403 }); await work;
    expect(view(other.app)).toEqual({ status: TEXT.reading, rows: [] });
  });
  it('ignores an older answer that arrives after a newer one', async () => {
    const slow = deferred(); const { app, net } = await start({ [LEVEL]: slow.handler }); const first = load(app); await tick(60);
    net.routes[LEVEL] = { json: level({ configured_level: 'autonomous', effective_level: 'autonomous' }) }; await load(app); slow.resolve({ json: level({ effective_level: 'hands_on' }) }); await first; expect(row(app, 'level')!.value).toBe('Autonomous');
  });
  it('marks the card as read earlier after the screen closed, until a full read confirms it', async () => {
    const { app, net } = await start(); await load(app); app.agents.autonomy.leave(); expect(view(app).status).toBe(TEXT.refreshing); expect(view(app).rows).toHaveLength(4);
    net.routes[GRANTS] = silent; await interrupted(app); expect(view(app).status).toBe(TEXT.refreshing); Object.assign(net.routes, good()); await load(app); expect(view(app).status).toBe(TEXT.ready);
  });
});

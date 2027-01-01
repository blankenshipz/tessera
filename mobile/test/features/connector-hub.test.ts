import { describe, expect, it } from 'vitest';
import type { McpConnection } from '../../src/api/types';
import { ApiError, statusKind } from '../../src/core/errors';
import { attentionLabel, attentionText, connectionNeed, connectorNeed, HUB_AGENTS, HUB_CALLS, HUB_LISTED, HUB_TEXT as TEXT, hubAttention, hubRefusal, hubView, mergeHub, summarizeCalls, summarizeConnections, summarizeConnectors, summarizeGrants, summarizeRuns, type HubAnswers, type HubPart } from '../../src/features/connectors/hub';
import { APPROVALS, connector, grant, personal, PAST, REVOKE_LINK, service, withConnectors } from '../connectors';
import { desktop, hasDesktop } from '../desktop';
import { AGENT, HUMAN, OWNER, tick, type Handler, type Reply } from '../fakes';

const NOW = Date.UTC(2030, 0, 1); const AT = '2030-01-01T00:00:00Z';
const HUB = 'GET /mcp-connectors'; const LINKS = 'GET /mcp-connections'; const GRANTS = 'GET /projects/proj1/mcp-grants'; const AGENTS = 'GET /projects/proj1/agents'; const CALLS = 'GET /projects/proj1/mcp-calls';
const PATHS = [HUB, LINKS, GRANTS, AGENTS, CALLS]; const REACH = { owner: true, project: true };
const agent = (changes = {}) => ({ agent: 'scout', reported_at: AT, state: 'idle', ...changes });
const link = (state: unknown, changes = {}) => ({ ...service, state, ...changes });
const FAILED = { last_handshake: { ok: false, at: AT, error: 'secret-error' } };
const good = (): Record<string, Reply | Handler> => ({ [HUB]: { json: { connectors: [connector()] } }, [LINKS]: { json: { connections: [service, personal], next_offset: null } }, [GRANTS]: { json: { grants: [grant()], next_offset: null } },
  [AGENTS]: { json: { agents: [agent()] } }, [CALLS]: { json: { calls: [], next_offset: null } } });
const answers = (changes: Partial<HubAnswers> = {}): HubAnswers => ({ connectors: summarizeConnectors([connector()]), connections: summarizeConnections([service], false), grants: summarizeGrants([grant()], false, NOW), runs: summarizeRuns({ agents: [] }, NOW), calls: summarizeCalls({ calls: [], next_offset: null }), ...changes });
const found = (changes: Partial<HubAnswers> = {}, reach = REACH) => hubAttention({ card: mergeHub(null, answers(changes), reach), changed: false, revisit: false });

describe('overview rules', () => {
  it('names what a connector or a connection needs, and nothing for revoked or malformed ones', () => {
    expect(connectorNeed(connector())).toBeNull(); expect(connectorNeed(connector({ state: 'draft' }))).toBeNull(); expect(connectorNeed(connector({ state: 'degraded', ...FAILED }))).toBe('degraded, so agents can only read; the last test failed');
    expect(connectorNeed(connector({ state: 'quarantined' }))).toContain('quarantined'); for (const record of [null, {}, connector({ state: 'revoked', ...FAILED })]) expect(connectorNeed(record)).toBeNull();
    expect(connectionNeed(link('pending'))).toBe('not finished or not yet confirmed'); expect(connectionNeed(link('reauth_required'))).toBe('needs sign-in again'); expect(connectionNeed(link('active', { pending_flow: {} }))).toContain('waits for your confirmation');
    for (const record of [null, service, link('revoked', { pending_flow: {} }), link('constructor'), link('new')]) expect(connectionNeed(record)).toBeNull();
  });
  it('tells expired grants apart, counts one once, and keeps only four fields of it', () => {
    const secret = { token: 'secret', arguments: 'secret', tool_names: ['secret'] };
    const result = summarizeGrants([grant(secret), grant({ grant_id: 'g2', expires_at: PAST, ...secret }), grant({ grant_id: 'g2', expires_at: PAST }), grant({ grant_id: 'g3', expired: true }), null, grant({ grant_id: 'g4', status: 'revoked' })], true, NOW);
    expect(result).toMatchObject({ active: 1, expired: 2, malformed: 2, partial: true }); expect(result.items[0]).toEqual({ grantId: 'g2', agent: 'host1', connectorId: 'conn_1', expiresAt: PAST }); expect(JSON.stringify(result)).not.toContain('secret');
    const many = summarizeGrants(Array.from({ length: HUB_LISTED + 3 }, (_, index) => grant({ grant_id: `g${index}`, expired: true })), false, NOW); expect(many.items).toHaveLength(HUB_LISTED); expect(many.expired).toBe(HUB_LISTED + 3);
  });
  it('says that nothing needs attention only after a full, current read', () => {
    expect(attentionText(found())).toBe('Nothing needs attention.'); expect(attentionLabel(found())).toBe('Needs attention (0)');
    for (const changes of [{ calls: null }, { connections: summarizeConnections([null], false) }, { connections: summarizeConnections([service], true) }, { connectors: summarizeConnectors([connector({ state: 'new' })]) }, { runs: summarizeRuns({ agents: [agent({ reported_at: null })] }, NOW) }]) {
      expect(attentionLabel(found(changes))).toBe('Needs attention (0 found, incomplete)'); expect(attentionText(found(changes))).toContain('something may still need attention');
    }
    expect(attentionText(found({}, { owner: false, project: true }))).toContain(TEXT.ownerOnly); expect(attentionText(found({}, { owner: true, project: false }))).toContain(TEXT.noProject);
    expect(attentionLabel(found({ connectors: null, connections: null, grants: null, runs: null, calls: null }))).toBe('Needs attention (not known)');
  });
  it('calls only 401, 403 and 404 a refusal', () => {
    for (const status of [401, 403, 404]) expect(hubRefusal(new ApiError(statusKind(status), 'x', { status }))).toBe(true);
    for (const error of [null, new Error('403'), new ApiError('network', 'x'), ...[408, 409, 429, 500].map(status => new ApiError(statusKind(status), 'x', { status }))]) expect(hubRefusal(error)).toBe(false);
  });
  it('shows hostile identifiers of an expired grant as visible text', () => {
    const card = mergeHub(null, answers({ grants: summarizeGrants([grant({ expired: true, agent_principal_id: 'a\u202eb\u200b' })], false, NOW) }), REACH);
    expect(hubView({ card, refused: false, revisit: false, changed: false, attentionOnly: true }).expired[0]).not.toMatch(/[\u202e\u200b]/);
  });
});

describe.skipIf(!hasDesktop)('parity with the desktop overview', () => {
  it('counts the same', async () => {
    const theirs = await desktop('mcp-hub-health.mjs'); expect(HUB_AGENTS).toBe(theirs.HUB_AGENTS); expect(HUB_CALLS).toBe(theirs.HUB_CALL_PAGES * 100);
    const hubs = [null, {}, ...['draft', 'pending_admission', 'active', 'degraded', 'quarantined', 'revoked', 'constructor', '', 7].flatMap(state => [connector({ state }), connector({ state, ...FAILED })])];
    const { attention: _hubs, ...mine } = summarizeConnectors(hubs); const { readable: _readable, ...other } = theirs.summarizeConnectors(hubs); expect(mine).toEqual(other);
    const links = [null, {}, ...['active', 'pending', 'reauth_required', 'revoked', 'constructor', undefined].flatMap(state => [link(state), link(state, { pending_flow: {} }), link(state, { connector_id: null })])];
    const { attention, ...counts } = summarizeConnections(links, true); expect(counts).toEqual(theirs.summarizeConnections(links, true)); expect(attention).toBe(theirs.attentionConnections(links).items.length);
    for (const record of links) expect(connectionNeed(record)).toBe(theirs.connectionNeed(record));
    const grants = [grant({ grant_id: 'a' }), grant({ grant_id: 'b', expired: true }), grant({ grant_id: 'c', expires_at: AT }), grant({ grant_id: 'd', expires_at: 'never' }), grant({ grant_id: 'e', expires_at: null }), null, grant({ grant_id: 'f', status: 'revoked' })];
    const { active, expired, malformed } = theirs.summarizeGrants([{ grants }], [], { now: NOW }); expect(summarizeGrants(grants, false, NOW)).toMatchObject({ active, expired, malformed });
    const agents = [null, agent(), agent({ parked_runs: [{ state: 'waiting_outcome' }, { state: 'waiting_outcome' }] }), agent({ parked_runs: [{}] }), agent({ health: { code: 'tick_failed' } }), agent({ reported_at: null })]; const runs = theirs.summarizeAgents(agents, NOW);
    expect(summarizeRuns({ agents }, NOW)).toEqual({ agents: runs.agents, waitingAgents: runs.waiting.length, waitingRuns: runs.waitingRuns, unclear: runs.unclear.length, stale: runs.stale, malformed: runs.malformed, partial: runs.partial });
    const calls = [null, { outcome: 'refused' }, { call_id: 'a', outcome: 'outcome_unknown' }, {}]; const audit = theirs.summarizeCalls(calls); expect(summarizeCalls({ calls, next_offset: null })).toEqual({ count: audit.count, malformed: audit.malformed, partial: false });
  });
});

const start = (routes: Record<string, Reply | Handler> = {}, identity: Record<string, unknown> = OWNER) => withConnectors({ ...good(), ...routes }, identity);
type App = Awaited<ReturnType<typeof start>>['app'];
const load = (app: App, signal?: AbortSignal) => app.connectors.load(signal).catch(() => {});
const state = (app: App) => app.connectors.overview.state.get();
const view = (app: App) => hubView(state(app));
const row = (app: App, name: HubPart) => view(app).rows.find(item => item.name === name);
const silent: Handler = () => new Promise<Reply>(() => {});
function deferred() { let resolve!: (reply: Reply) => void; const reply = new Promise<Reply>(done => { resolve = done; }); return { handler: () => reply, resolve }; }
const interrupted = async (app: App) => { const background = new AbortController(); const work = load(app, background.signal); await tick(60); background.abort(); await work; };

describe('overview reads', () => {
  it('composes existing reads for the owner and both cards, each once, and sends no command', async () => {
    const { app, net } = await start(); net.calls.length = 0; expect(view(app)).toMatchObject({ status: TEXT.reading, rows: [] }); await load(app);
    expect(net.calls.map(call => `${call.method} ${call.path}`).sort()).toEqual([HUB, `${LINKS}?offset=0&limit=200`, `${GRANTS}?offset=0&limit=200&status=active`, AGENTS, `${CALLS}?offset=0&limit=200&outcome=outcome_unknown`, `${CALLS}?offset=0&limit=200`, `${APPROVALS}?offset=0&limit=200&status=pending`].sort());
    expect(view(app)).toMatchObject({ status: TEXT.ready, label: 'Needs attention (0)', attention: 'Nothing needs attention.' }); expect(view(app).rows.map(item => item.value)).toEqual(['1 registered', '2 registered', '1 active', '0', '0']);
  });
  it('asks no owner route for an enrolled person and says what is left out', async () => {
    const { app, net } = await start({}, HUMAN); await load(app); expect(net.sent(HUB)).toHaveLength(0); expect(net.sent(CALLS)).toHaveLength(0);
    expect(view(app).rows.map(item => item.name)).toEqual(['connections', 'grants', 'runs']); expect(view(app).notes).toEqual([TEXT.ownerOnly]); expect(view(app).label).toBe('Needs attention (0 found, incomplete)');
  });
  it('reads nothing for an agent credential', async () => { const { app, net } = await start({}, AGENT); net.calls.length = 0; await load(app); expect(net.calls).toHaveLength(0); });
  it('counts only connectors and connections without a project', async () => {
    const { app, net } = await start(); app.workspace.select(null); await load(app); expect(net.sent(GRANTS)).toHaveLength(0); expect(view(app).rows.map(item => item.name)).toEqual(['connectors', 'connections']); expect(view(app).notes).toEqual([TEXT.noProject]);
  });
  it('says when nothing is registered', async () => { const { app } = await start({ [HUB]: { json: { connectors: [] } }, [LINKS]: { json: { connections: [] } }, [GRANTS]: { json: { grants: [] } } }); await load(app); expect(view(app).status).toBe(TEXT.empty); });
  it('follows next_offset of the grants, and says at least when it stopped early', async () => {
    const offset = (path: string) => Number(/offset=(\d+)/.exec(path)![1]); const { app, net } = await start({ [GRANTS]: call => ({ json: { grants: [grant({ grant_id: `g${offset(call.path)}`, ...(offset(call.path) ? { expired: true } : {}) })], next_offset: offset(call.path) < 1 ? 1 : null } }) });
    await load(app); expect(row(app, 'grants')).toMatchObject({ value: '1 active' }); expect(row(app, 'grants')!.details).toContain('Past their expiry, not revoked: 1');
    net.routes[GRANTS] = call => ({ json: { grants: [grant({ grant_id: `g${offset(call.path)}` })], next_offset: offset(call.path) + 1 } }); await load(app);
    expect(row(app, 'grants')!.value).toBe('at least 5 active'); expect(view(app).status).toBe(TEXT.atLeast); expect(view(app).attention).toContain('There are more grants than were read.');
  });
  it('counts everything that needs a person and lists expired grants only with the filter on', async () => {
    const { app } = await start({ [HUB]: { json: { connectors: [connector({ state: 'degraded' }), connector({ connector_id: 'c2' })] } }, [LINKS]: { json: { connections: [link('reauth_required'), personal] } }, [GRANTS]: { json: { grants: [grant({ expires_at: PAST })] } },
      [AGENTS]: { json: { agents: [agent({ parked_runs: [{ state: 'waiting_outcome' }] })] } }, [CALLS]: { json: { calls: [{ call_id: 'c', outcome: 'outcome_unknown', args_preview: 'secret' }], next_offset: null } } });
    await load(app); expect(view(app).label).toBe('Needs attention (5)'); expect(view(app).expired).toEqual([]); app.connectors.overview.filter(true); expect(view(app).expired).toHaveLength(1); expect(view(app).rows).toHaveLength(5); expect(JSON.stringify(state(app))).not.toContain('secret');
    await load(app); expect(state(app).attentionOnly).toBe(true); app.workspace.select({ id: 'proj2', name: 'Other' }); expect(state(app).attentionOnly).toBe(false);
  });
  it.each([408, 429, 500, 503])('keeps the last values, marked as old, after a %i', async status => {
    const { app, net } = await start(); await load(app); net.routes[GRANTS] = { status }; await load(app); expect(view(app).status).toBe(TEXT.partial); expect(row(app, 'grants')).toMatchObject({ value: '1 active', warning: TEXT.old }); expect(row(app, 'connections')!.warning).toBeNull();
    for (const path of PATHS) net.routes[path] = { status }; await load(app); expect(view(app).rows.map(item => item.warning)).toEqual(Array(5).fill(TEXT.old)); Object.assign(net.routes, good()); await load(app); expect(view(app).status).toBe(TEXT.ready);
  });
  it('tells a part that was never read from none, and says when nothing could be read', async () => {
    const { app } = await start({ [CALLS]: { status: 408 } }); await load(app); expect(row(app, 'calls')).toMatchObject({ value: 'Not known', warning: TEXT.missing });
    const other = await start(Object.fromEntries(PATHS.map(path => [path, { status: 503 }]))); await load(other.app); expect(view(other.app)).toMatchObject({ status: TEXT.failed, rows: [], label: 'Needs attention (not known)' });
  });
  it.each(PATHS.flatMap(path => [403, 404].map((status): [string, number] => [path, status])))('clears the whole card at once when %s is refused with %i', async (path, status) => {
    const { app, net } = await start(); await load(app); const slow = deferred(); const other = path === LINKS ? GRANTS : LINKS; net.routes[path] = { status }; net.routes[other] = slow.handler;
    const work = load(app); await tick(60); expect(state(app)).toMatchObject({ card: null, refused: true }); slow.resolve(good()[other] as Reply); await work; expect(view(app)).toMatchObject({ status: TEXT.refused, rows: [], attention: null });
    Object.assign(net.routes, good()); await load(app); expect(view(app).status).toBe(TEXT.ready);
  });
  it('drops everything when the session ends with a 401', async () => { const { app, net } = await start(); await load(app); net.routes[GRANTS] = { status: 401 }; await load(app); expect(view(app).rows).toEqual([]); expect(app.session.status()).toBeNull(); });
  it.each(PATHS)('applies nothing of a read that is cancelled while %s is on its way', async path => {
    const { app, net } = await start(); await load(app); const before = state(app); for (const other of PATHS) net.routes[other] = { status: 503 }; net.routes[path] = silent; await interrupted(app); expect(state(app)).toBe(before);
  });
  it('still clears the card for a refusal that arrived before the cancel, and a cancelled read does not lift it', async () => {
    const { app, net } = await start(); await load(app); net.routes[GRANTS] = silent; net.routes[AGENTS] = { status: 403 }; await interrupted(app); expect(view(app).status).toBe(TEXT.refused); net.routes[AGENTS] = silent; await interrupted(app); expect(view(app).status).toBe(TEXT.refused);
  });
  it('ignores answers for the project that was left, also a refusal', async () => {
    const slow = deferred(); const { app } = await start({ [GRANTS]: slow.handler }); const work = load(app); await tick(60); app.workspace.select({ id: 'proj2', name: 'Other' }); slow.resolve({ status: 403 }); await work; expect(view(app)).toMatchObject({ status: TEXT.reading, rows: [] });
  });
  it('ignores an older answer that arrives after a newer one', async () => {
    const slow = deferred(); const { app, net } = await start({ [GRANTS]: slow.handler }); const first = load(app); await tick(60); net.routes[GRANTS] = good()[GRANTS]!; await load(app); slow.resolve({ json: { grants: [] } }); await first; expect(row(app, 'grants')!.value).toBe('1 active');
  });
  it('marks the card as read earlier after the screen closed, until a full read confirms it', async () => {
    const { app } = await start(); await load(app); app.connectors.overview.leave(); expect(view(app)).toMatchObject({ status: TEXT.refreshing, label: 'Needs attention (0 found, incomplete)' }); await load(app); expect(view(app).status).toBe(TEXT.ready);
  });
  it('says that a revocation is not counted yet, also when a read began before its answer', async () => {
    const slow = deferred(); const { app } = await start({ [REVOKE_LINK]: slow.handler }); await load(app); const work = app.connectors.connectionRevocationForm(service as McpConnection).onSubmit({ reason: 'unused' }); await tick(60);
    expect(view(app).notes).toEqual([TEXT.changed]); await load(app); slow.resolve({ json: {} }); await work; expect(view(app).notes).toEqual([TEXT.changed]); await load(app); expect(view(app).notes).toEqual([]);
  });
});

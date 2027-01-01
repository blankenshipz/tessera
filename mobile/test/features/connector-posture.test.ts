import { describe, expect, it } from 'vitest';
import type { McpConnection } from '../../src/api/types';
import { HUB_TEXT, hubView } from '../../src/features/connectors/hub';
import { activityView, approvalsView, EXPIRING_DAYS, mergePosture, POSTURE_APPROVALS, POSTURE_CALLS, POSTURE_GRANTS, POSTURE_TEXT as TEXT, postureStatus, postureView, scopeView, summarizeActivity, summarizeApprovals, summarizeScope, type PostureLines } from '../../src/features/connectors/posture';
import { APPROVALS, approval, call, grant, personal, REVOKE_LINK, service, withConnectors } from '../connectors';
import { desktop, hasDesktop } from '../desktop';
import { AGENT, HUMAN, OWNER, tick, type Handler, type Reply } from '../fakes';

const NOW = Date.UTC(2030, 0, 1); const WEEK = 7 * 86400000; const at = (ms: number) => new Date(NOW + ms).toISOString();
const link = (id: string, state: unknown = 'active', changes = {}) => ({ connection_id: id, connector_id: 'conn_1', state, ...changes });
const ended = (outcome: unknown, changes = {}) => ({ ...call, outcome, ...changes });
const JUNK = [null, undefined, 7, 'text', [], {}];
const scope = (grants: unknown[], links: unknown[] | null = [link('link_1')], rest: object = { next_offset: null }) => summarizeScope({ grants, ...rest }, links, NOW);
const textOf = ({ rows, notes }: PostureLines) => [...rows.map(row => row.join(' ')), ...notes].join('\n');
/** One of everything: each effect class, expiry, connection state, outcome and kind of unusable record. */
const GRANTS = [...['read_only', 'write_idempotent', 'write_external', 'destructive_or_financial', 'constructor', undefined].flatMap(max_effect_class => [grant({ max_effect_class }), grant({ max_effect_class, allow_unattended: true, connector_id: 'b' })]),
  ...[1, 0, -1, WEEK, WEEK + 1].map(ms => grant({ expires_at: at(ms) })), ...['later 5', null, undefined].flatMap(expires_at => [grant({ expires_at }), grant({ expires_at, expired: true })]),
  ...['link_2', 'link_3', 'odd', 'gone', 4, ''].map(connection_id => grant({ connection_id, connector_id: undefined })), ...['Ada <ada>', '__proto__', 'a', null].map(connector_id => grant({ connector_id })),
  grant({ status: 'revoked' }), grant({ revoked_at: at(-1) }), grant({ status: 'paused' }), grant({ status: undefined }), ...JUNK];
const LINKS_READ = [link('link_1'), link('link_2', 'reauth_required'), link('link_3', 'revoked'), link('odd', 'new_state'), link('', 'active'), null, 7];
const WAITING = [approval(), approval({ status: undefined }), approval({ status: 'denied' }), approval({ approval_id: 3 }), ...JUNK];
const CALLED = [...['succeeded', 'refused', 'failed_definite', 'outcome_unknown', 'intent', 'toString', ['refused']].map(outcome => ended(outcome)), ended('succeeded', { finished_at: '2030-01-01T01:00:00+01:00' }), ended('refused', { started_at: 'SECRET 9999' }), ...JUNK];

describe('posture rules', () => {
  it('splits active grants by the most they may do, with expiry and unusable connections apart', () => {
    const found = scope([grant({ max_effect_class: 'read_only', allow_unattended: true }), grant(), grant({ max_effect_class: 'destructive_or_financial', expires_at: at(WEEK) }), grant({ expires_at: at(WEEK + 1), connection_id: 'link_2' }), grant({ expires_at: at(0) }), grant({ status: 'revoked' }), null], [link('link_1'), link('link_2', 'pending')]);
    expect(found).toEqual({ active: 4, readOnly: 1, canWrite: 3, destructive: 1, unattended: 1, unusable: 1, unlisted: 0, expiringSoon: 1, expired: 1, malformed: 1, partial: false, connectors: [{ connectorId: 'conn_1', active: 4 }] });
    expect(textOf(scopeView(found))).toContain('1 grant record(s) could not be recognized'); expect(textOf(scopeView(scope([grant()], null)))).toContain('nothing is allowed now not known');
  });
  it('says at least only when more exist or may exist', () => {
    const full = (size: number, item: unknown) => Array<unknown>(size).fill(item);
    const kinds: [(list: unknown[], rest: object) => { partial: boolean; text: string }, number, unknown][] = [
      [(list, rest) => { const found = scope(list, [link('link_1')], rest); return { partial: found.partial, text: textOf(scopeView(found)) }; }, POSTURE_GRANTS, grant()],
      [(approvals, rest) => { const found = summarizeApprovals({ approvals, ...rest }); return { partial: found.partial, text: textOf(approvalsView(found)) }; }, POSTURE_APPROVALS, approval()],
      [(calls, rest) => { const found = summarizeActivity({ calls, ...rest }); return { partial: found.partial, text: textOf(activityView(found)) }; }, POSTURE_CALLS, call]];
    for (const [read, size, item] of kinds) for (const [list, rest, partial] of [[[item], {}, false], [full(size, item), {}, true], [full(size, item), { next_offset: null }, false], [full(size, item), { next_offset: size }, true], [[item], { next_offset: 1 }, true]] as const) {
      const found = read([...list], rest); expect(found.partial).toBe(partial); expect(found.text.includes('at least')).toBe(partial); expect(found.text.includes('There are, or may be')).toBe(partial);
    }
  });
  it('treats a reply without its list as a failed read', () => {
    for (const reply of [null, undefined, 'x', [], {}, { grants: {}, approvals: 'x', calls: null }]) for (const read of [() => summarizeScope(reply, [], NOW), () => summarizeApprovals(reply), () => summarizeActivity(reply)]) expect(read).toThrow('did not return');
  });
  it('passes on no label, name, argument, result or secret of a record', () => {
    const secret = Object.fromEntries(['external_account_label', 'owner_display_name', 'connector_name', 'args_preview', 'args_sha256', 'result_sha256', 'token', 'tool_names', 'tool_name', 'agent_principal_id', 'refusal_code', 'approval_id', 'call_id', 'grant_id'].map(name => [name, 'LEAK']));
    const card = mergePosture(null, { scope: scope([grant({ ...secret, connector_id: 'LEAK LEAK' }), secret], [link('link_1', 'pending', secret)]), approvals: summarizeApprovals({ approvals: [secret] }), activity: summarizeActivity({ calls: [ended('refused', { ...secret, finished_at: 'LEAK' }), { ...secret, outcome: 'LEAK' }] }) }, at(0));
    expect(JSON.stringify([card, postureView({ card, refused: false, revisit: false, changed: true })])).not.toContain('LEAK');
  });
});

describe.skipIf(!hasDesktop)('parity with the desktop section', () => {
  /** Where to go next has other names on a phone; all other wording is the same. */
  const local = (lines: PostureLines): PostureLines => ({ rows: lines.rows, notes: lines.notes.map(line => line.replace('Hosted agents, under Pending MCP tool approvals', 'Agents, under Pending tool approvals').replace(' in the call audit below', '')) });
  it('counts and words the same', async () => {
    const theirs = await desktop('mcp-hub-posture.mjs'); expect([POSTURE_GRANTS, POSTURE_APPROVALS, POSTURE_CALLS, EXPIRING_DAYS]).toEqual([theirs.POSTURE_GRANTS, theirs.POSTURE_APPROVALS, theirs.POSTURE_CALLS, theirs.EXPIRING_DAYS]);
    for (const rest of [{}, { next_offset: null }, { next_offset: 200 }]) {
      for (const links of [LINKS_READ, [], null]) { const reply = { grants: GRANTS, ...rest }; const mine = summarizeScope(reply, links, NOW); expect(mine).toEqual(theirs.summarizeScope(reply, links && { list: links, more: false }, NOW)); expect(scopeView(mine)).toEqual(local(theirs.scopeView(mine))); }
      const waiting = { approvals: WAITING, ...rest }; const pending = summarizeApprovals(waiting); expect(pending).toEqual(theirs.summarizeApprovals(waiting)); expect(approvalsView(pending)).toEqual(local(theirs.approvalsView(pending)));
      const called = { calls: CALLED, ...rest }; const calls = summarizeActivity(called); expect(calls).toEqual(theirs.summarizeActivity(called)); expect(activityView(calls)).toEqual(local(theirs.activityView(calls)));
    }
  });
  it('merges reads and reports them the same', async () => {
    const theirs = await desktop('mcp-hub-posture.mjs'); const all = { scope: scope([grant()]), approvals: summarizeApprovals({ approvals: [] }), activity: summarizeActivity({ calls: [] }) }; const first = mergePosture(null, all, 'one', { links: { readAt: 'one', old: false } });
    for (const before of [null, first]) for (const fresh of [all, {}, { scope: all.scope }, { ...all, scope: scope([grant()], null) }, { approvals: all.approvals, activity: all.activity }]) for (const ownerOnly of [false, true]) for (const links of [null, { readAt: 'one', old: false }, { readAt: 'one', old: true }]) {
      const { noProject, ...mine } = mergePosture(before, fresh, 'two', { links, ownerOnly }); const { empty, ...other } = theirs.mergePosture(before, fresh, 'two', { links, ownerOnly }); expect([noProject, empty]).toEqual([false, false]); expect(mine).toEqual(other); expect(postureStatus(mine)).toBe(theirs.postureStatus(other));
    }
    const { approvals: _approvals, changed: _changed, noProject: _noProject, ...same } = TEXT; expect(theirs.POSTURE_TEXT).toMatchObject(same);
  });
});

const HUB = 'GET /mcp-connectors'; const LINKS = 'GET /mcp-connections'; const GRANT_LIST = 'GET /projects/proj1/mcp-grants'; const AGENTS = 'GET /projects/proj1/agents'; const CALLS = 'GET /projects/proj1/mcp-calls';
/** The audit read of the overview names an outcome; the one of this card does not. */
const audit = (reply: Reply | Handler, overview: Reply = { json: { calls: [], next_offset: null } }): Handler => request => (request.path.includes('outcome=') ? overview : typeof reply === 'function' ? reply(request) : reply);
const good = (): Record<string, Reply | Handler> => ({ [LINKS]: { json: { connections: [service, personal], next_offset: null } }, [GRANT_LIST]: { json: { grants: [grant()], next_offset: null } }, [AGENTS]: { json: { agents: [] } },
  [APPROVALS]: { json: { approvals: [approval()], next_offset: null } }, [CALLS]: audit({ json: { calls: [call], next_offset: null } }) });
const start = (routes: Record<string, Reply | Handler> = {}, identity: Record<string, unknown> = OWNER) => withConnectors({ ...good(), ...routes }, identity);
type App = Awaited<ReturnType<typeof start>>['app'];
const load = (app: App, signal?: AbortSignal) => app.connectors.load(signal).catch(() => {});
const state = (app: App) => app.connectors.overview.posture.get();
const view = (app: App) => postureView(state(app));
const hub = (app: App) => hubView(app.connectors.overview.state.get());
const values = (app: App) => { const card = state(app).card; return [card?.scope?.value.active, card?.approvals?.value.pending, card?.activity?.value.total]; };
const silent: Handler = () => new Promise<Reply>(() => {});
function deferred() { let resolve!: (reply: Reply) => void; const reply = new Promise<Reply>(done => { resolve = done; }); return { handler: () => reply, resolve }; }
const interrupted = async (app: App) => { const background = new AbortController(); const work = load(app, background.signal); await tick(60); background.abort(); await work; };

describe('posture reads', () => {
  it('reads with the overview, asks for the grants and connections once, and keeps no private field', async () => {
    const { app, net } = await start(); expect(view(app)).toEqual({ status: TEXT.reading, sections: [] }); net.calls.length = 0; await load(app); expect(values(app)).toEqual([1, 1, 1]); expect(view(app).status).toMatch(/^Read at /);
    for (const path of [LINKS, GRANT_LIST, APPROVALS]) expect(net.sent(path)).toHaveLength(1); expect(net.sent(CALLS)).toHaveLength(2); expect(net.calls.every(request => request.method === 'GET')).toBe(true);
    expect(JSON.stringify([state(app), view(app)])).not.toMatch(/research-bot|Ada|ada|host1|person1|mcp_chat|Example|lab|appr_1|call_1|approval_required|d{64}/);
  });
  it('shows an enrolled person only grants and approvals, and does not request the audit', async () => {
    const { app, net } = await start({}, HUMAN); await load(app); expect(net.sent(CALLS)).toHaveLength(0); expect(net.sent(APPROVALS)).toHaveLength(1); expect(values(app)).toEqual([1, 1, undefined]); expect(view(app).status).toMatch(/^Read at /); expect(view(app).sections[2]).toMatchObject({ rows: [], warnings: [], notes: [TEXT.ownerOnly] });
  });
  it('requests nothing for an agent credential', async () => { const { app, net } = await start({}, AGENT); net.calls.length = 0; await load(app); expect(net.calls).toHaveLength(0); expect(state(app).card).toBeNull(); });
  it('requests nothing of a project while none is selected, and says so', async () => {
    const { app, net } = await start(); app.workspace.select(null); net.calls.length = 0; await load(app); expect(net.calls.filter(request => request.path.startsWith('/projects/'))).toEqual([]); expect(view(app)).toEqual({ status: TEXT.noProject, sections: [] });
  });
  it('counts only the newest 200 grants, also when the overview reads on or fails on a later page', async () => {
    const { app, net } = await start({ [GRANT_LIST]: request => ({ json: { grants: [grant({ grant_id: request.path })], next_offset: request.path.includes('offset=0&') ? 200 : null } }) }); await load(app);
    expect(net.sent(GRANT_LIST)).toHaveLength(2); expect(hub(app).rows.find(row => row.name === 'grants')!.value).toBe('2 active'); expect(view(app).sections[0]!.rows[0]).toEqual(['Active grants', 'at least 1']);
    net.routes[GRANT_LIST] = request => (request.path.includes('offset=0&') ? { json: { grants: [grant(), grant()], next_offset: 200 } } : { status: 503 }); await load(app); expect(hub(app).status).toBe(HUB_TEXT.partial); expect(state(app).card!.scope).toMatchObject({ old: false, value: { active: 2, partial: true } });
  });
  it.each([408, 429, 500, 503])('keeps the last values of a part, marked as old, after a %i', async status => {
    const { app, net } = await start(); await load(app);
    for (const [path, reply, index] of [[GRANT_LIST, { status }, 0], [APPROVALS, { status }, 1], [CALLS, audit({ status }), 2]] as const) {
      net.routes[path] = reply; await load(app); expect(values(app)).toEqual([1, 1, 1]); expect(view(app).status).toBe(TEXT.old); expect(view(app).sections.map(section => section.warnings.length)).toEqual([0, 1, 2].map(other => (other === index ? 1 : 0)));
      Object.assign(net.routes, good()); await load(app); expect(view(app).status).toMatch(/^Read at /);
    }
  });
  it('does the same for a lost connection, and tells a part that was never read from none', async () => {
    const lost: Handler = () => { throw new Error('socket'); }; const { app, net } = await start({ [APPROVALS]: lost }); await load(app); expect(view(app).status).toBe(TEXT.missing); expect(view(app).sections[1]).toMatchObject({ rows: [], warnings: ['Could not read the pending tool approvals. This does not mean that there are none.'] });
    Object.assign(net.routes, good()); await load(app); net.routes[APPROVALS] = lost; await load(app); expect(values(app)).toEqual([1, 1, 1]); expect(view(app).status).toBe(TEXT.old);
  });
  it('judges grants by the connections read earlier when those fail, and says so', async () => {
    const { app, net } = await start({ [LINKS]: { json: { connections: [{ ...service, state: 'reauth_required' }] } } }); await load(app); net.routes[LINKS] = { status: 503 }; net.routes[GRANT_LIST] = { json: { grants: [grant(), grant({ grant_id: 'g2' })] } }; await load(app);
    expect(state(app).card!.scope).toMatchObject({ old: false, value: { active: 2, unusable: 2 } }); expect(view(app).sections[0]!.warnings[0]).toContain('The connection states were read at'); expect(view(app).status).toBe(TEXT.old);
    const other = await start({ [LINKS]: { status: 503 } }); await load(other.app); expect(state(other.app).card!.scope!.value.unusable).toBeNull(); expect(view(other.app).status).toBe(TEXT.missing);
  });
  it.each([[APPROVALS, 403], [APPROVALS, 404], [CALLS, 403], [CALLS, 404]])('clears only this card at once when its own read of %s is refused with %i', async (path, status) => {
    const { app, net } = await start(); await load(app); const slow = deferred(); net.routes[LINKS] = slow.handler; net.routes[path] = path === CALLS ? audit({ status }) : { status }; const work = load(app); await tick(60); expect(state(app)).toMatchObject({ card: null, refused: true });
    slow.resolve(good()[LINKS] as Reply); await work; expect(view(app)).toEqual({ status: TEXT.refused, sections: [] }); expect(hub(app).status).toBe(HUB_TEXT.ready); Object.assign(net.routes, good()); await load(app); expect(values(app)).toEqual([1, 1, 1]);
  });
  it.each([HUB, LINKS, GRANT_LIST, AGENTS, CALLS])('clears both cards when the overview is refused %s', async path => {
    const { app, net } = await start(); await load(app); net.routes[path] = path === CALLS ? audit({ json: { calls: [] } }, { status: 403 }) : { status: 403 }; await load(app); expect(view(app)).toEqual({ status: TEXT.refused, sections: [] }); expect(hub(app).status).toBe(HUB_TEXT.refused);
  });
  it('drops everything when the session ends with a 401', async () => { const { app, net } = await start(); await load(app); net.routes[APPROVALS] = { status: 401 }; await load(app); expect(state(app).card).toBeNull(); expect(hub(app).rows).toEqual([]); expect(app.session.status()).toBeNull(); });
  it.each([LINKS, GRANT_LIST, AGENTS, APPROVALS, CALLS])('changes neither card when a read is cancelled while %s is on its way', async path => {
    const { app, net } = await start(); await load(app); const before = state(app); const overview = app.connectors.overview.state.get(); for (const other of [LINKS, GRANT_LIST, AGENTS, APPROVALS, CALLS]) net.routes[other] = { status: 503 }; net.routes[path] = silent; await interrupted(app); expect(state(app)).toBe(before); expect(app.connectors.overview.state.get()).toBe(overview);
  });
  it('still clears for a refusal that arrived before the cancel', async () => { const { app, net } = await start(); await load(app); net.routes[GRANT_LIST] = silent; net.routes[APPROVALS] = { status: 403 }; await interrupted(app); expect(view(app).status).toBe(TEXT.refused); expect(hub(app).status).toBe(HUB_TEXT.ready); });
  it.each([403, 200])('drops a late answer (%i) for the project that was left', async status => {
    const { app, net } = await start(); await load(app); const slow = deferred(); net.routes[APPROVALS] = slow.handler; const work = load(app); await tick(60); app.workspace.select({ id: 'proj2', name: 'Other' }); expect(view(app)).toEqual({ status: TEXT.reading, sections: [] }); slow.resolve(status === 200 ? good()[APPROVALS] as Reply : { status }); await work; expect(view(app)).toEqual({ status: TEXT.reading, sections: [] });
  });
  it('drops an older answer that arrives after a newer one', async () => {
    const slow = deferred(); const { app, net } = await start({ [APPROVALS]: slow.handler }); const first = load(app); await tick(60); net.routes[APPROVALS] = good()[APPROVALS]!; await load(app); slow.resolve({ json: { approvals: [] } }); await first; expect(values(app)).toEqual([1, 1, 1]);
  });
  it('shows earlier values as such on a revisit, and says that a revocation is not counted yet', async () => {
    const { app } = await start({ [REVOKE_LINK]: { json: {} } }); await load(app); app.connectors.overview.leave(); expect(view(app).status).toBe(TEXT.refreshing); expect(view(app).sections).toHaveLength(3); await load(app);
    await app.connectors.connectionRevocationForm(service as McpConnection).onSubmit({ reason: 'unused' }); expect(view(app).status).toBe(TEXT.changed); await load(app); expect(view(app).status).toMatch(/^Read at /);
  });
});

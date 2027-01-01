import { describe, expect, it } from 'vitest';
import { Root } from '../../App';
import { AUTONOMY_TITLE } from '../../src/features/agents/autonomy';
import { MEMORY_INTRO, MEMORY_TEXT as TEXT, MEMORY_TITLE, MEMORY_WHEN } from '../../src/features/agents/memory';
import { AGENT, PROJECT, signedIn, type Handler, type Reply } from '../fakes';
import { render } from '../render';

const RECORDS = 'GET /projects/proj1/memory-records'; const SHARED = 'GET /projects/proj1/agent-contexts'; const AGENTS = 'GET /projects/proj1/agents'; const AT = '2030-01-01T00:00:00Z';
async function open(identity?: Record<string, unknown>) {
  const routes: Record<string, Reply | Handler> = { 'GET /projects/proj1/agent-questions': { json: { questions: [] } }, 'GET /projects/proj1/agent-tool-approvals': { json: { approvals: [], next_offset: null } }, [AGENTS]: { json: { agents: [{ agent: 'scout', reported_at: AT }] } },
    [RECORDS]: call => { const half = call.path.includes('pinned='); return { json: { total: half ? 1 : 0, quota_warning: false, quota: { active_records: 2, max_records: 2000, by_kind: { fact: { active_records: 2 } } }, records: half ? [{ project_id: 'proj1', memory_id: 'private-id', title: 'private title', body: 'private body', updated_at: AT }] : [] } }; },
    [SHARED]: { json: { next_offset: null, contexts: [{ project_id: 'proj1', context_id: 'private-id', artifact_id: 'private-file', content_base64: 'private', classification: 'public', created_at: AT }] } } };
  const made = await signedIn({ ...(identity ? { identity } : {}), routes });
  const view = await render(<Root app={made.app} />); await view.settle(() => made.app.dispatch({ type: 'push', route: { name: 'agents' } })); await view.settle();
  return { ...made, view, lines: () => view.text().split('\n'),
    /** As a person pulls the screen down. */
    pull: async () => { await view.settle(() => { void view.root.find(node => !!node.props.refreshControl).props.refreshControl.props.onRefresh(); }); await view.settle(); } };
}
describe('memory and context stores card on the agents screen', () => {
  it('shows counts and times under the autonomy card, states its privacy and has no action', async () => {
    const { net, view, lines } = await open(); for (const line of [MEMORY_TITLE, `${MEMORY_INTRO} ${MEMORY_WHEN}`, TEXT.ready, '2 active', '1 shared', `Latest shared: ${AT}.`]) expect(lines()).toContain(line);
    expect(view.text()).not.toContain('private'); expect(view.has(MEMORY_TITLE)).toBe(false); expect(lines().indexOf(AUTONOMY_TITLE)).toBeLessThan(lines().indexOf(MEMORY_TITLE)); expect(net.calls.every(call => call.method === 'GET')).toBe(true);
  });
  it('is absent for an agent credential', async () => { const { net, lines } = await open(AGENT); expect(lines()).not.toContain(MEMORY_TITLE); expect(net.sent(RECORDS)).toHaveLength(0); });
  it('reads when the screen opens and when it is pulled down, not at the refresh interval', async () => {
    const { net, clock, view, lines, pull } = await open(); expect(lines().join(' ')).toContain(MEMORY_WHEN); const agents = net.sent(AGENTS).length; const reads = () => [net.sent(RECORDS).length, net.sent(SHARED).length]; expect(reads()).toEqual([3, 1]);
    await view.settle(() => clock.advance(60000)); await view.settle(); expect(net.sent(AGENTS).length).toBeGreaterThan(agents); expect(reads()).toEqual([3, 1]); const before = net.sent(AGENTS).length;
    await pull(); expect(reads()).toEqual([6, 2]); expect(net.sent(AGENTS)).toHaveLength(before + 1);
  });
  it('marks a part as old after a 408 until the next pull, and clears after a 403', async () => {
    const { net, clock, view, lines, pull } = await open(); const reply = net.routes[SHARED]!;
    net.routes[SHARED] = { status: 408 }; await pull(); expect(lines()).toContain(TEXT.old); expect(lines()).toContain('1 shared'); expect(view.has('Open agent scout')).toBe(true);
    net.routes[SHARED] = reply; await view.settle(() => clock.advance(15000)); await view.settle(); expect(lines()).toContain(TEXT.old); await pull(); expect(lines()).toContain(TEXT.ready); expect(lines()).not.toContain(TEXT.old);
    net.routes[SHARED] = { status: 403 }; await pull(); expect(lines()).toContain(TEXT.refused); expect(lines()).not.toContain('2 active'); expect(view.has('Open agent scout')).toBe(true);
  });
  it('is read by a pull even when the agents cannot be read', async () => {
    const { net, lines, pull } = await open(); net.routes[AGENTS] = { status: 409 }; net.routes[SHARED] = { status: 403 }; await pull(); expect(lines()).toContain(TEXT.refused);
  });
  it('reads again on return to the screen and for another project, and drops the late answer of the first', async () => {
    const { app, net, view, lines } = await open(); await view.settle(() => app.dispatch({ type: 'push', route: { name: 'agent', agent: 'scout' } })); await view.settle(() => app.dispatch({ type: 'pop' })); await view.settle(); expect(net.sent(SHARED)).toHaveLength(2); expect(lines()).toContain(TEXT.ready);
    let late!: (reply: Reply) => void; net.routes[SHARED] = () => new Promise<Reply>(done => { late = done; }); await view.settle(() => { void app.polling.refresh(`agents-memory:${PROJECT.id}`); });
    const other = 'GET /projects/proj2/agent-contexts'; Object.assign(net.routes, { 'GET /projects/proj2/memory-records': { json: { total: 0, quota: { active_records: 0, by_kind: {} }, records: [] } }, [other]: { json: { contexts: [], next_offset: null } } });
    await view.settle(() => app.workspace.select({ id: 'proj2', name: 'Other' })); await view.settle(); expect(net.sent(other)).toHaveLength(1); expect(lines()).toContain(TEXT.empty);
    await view.settle(() => late({ status: 403 })); expect(lines()).toContain(TEXT.empty); expect(lines()).not.toContain('1 shared');
  });
  it('repeats a first read that the background interrupted', async () => {
    const { app, net, phase, view, lines } = await open(); await view.settle(() => app.dispatch({ type: 'pop' })); const reply = net.routes[SHARED]!; net.routes[SHARED] = () => new Promise<Reply>(() => {});
    await view.settle(() => app.dispatch({ type: 'push', route: { name: 'agents' } })); expect(lines()).toContain(TEXT.refreshing); await view.settle(() => phase('background')); net.routes[SHARED] = reply; await view.settle(() => phase('active')); await view.settle(); expect(lines()).toContain(TEXT.ready); expect(lines()).not.toContain(TEXT.refreshing);
  });
  it('stays as it was when the app goes to the background during a read', async () => {
    const { app, net, phase, view, lines } = await open(); const before = app.agents.memory.state.get(); net.routes[RECORDS] = { status: 503 }; net.routes[SHARED] = () => new Promise<Reply>(() => {});
    await view.settle(() => { void app.polling.refresh(`agents-memory:${PROJECT.id}`); }); await view.settle(() => phase('background')); expect(app.agents.memory.state.get()).toBe(before); expect(lines()).toContain('2 active');
  });
});

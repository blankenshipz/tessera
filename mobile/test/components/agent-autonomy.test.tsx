import { describe, expect, it } from 'vitest';
import { Root } from '../../App';
import { AUTONOMY_INTRO, AUTONOMY_TEXT as TEXT, AUTONOMY_TITLE } from '../../src/features/agents/autonomy';
import { AGENT, signedIn, type Handler, type Reply } from '../fakes';
import { render } from '../render';

const AGENTS = 'GET /projects/proj1/agents'; const GRANTS = 'GET /projects/proj1/mcp-grants'; const LEVEL = 'GET /projects/proj1/involvement'; const INBOX = 'GET /projects/proj1/inbox';
async function open(routes: Record<string, Reply | Handler> = {}, identity?: Record<string, unknown>) {
  const made = await signedIn({ ...(identity ? { identity } : {}), routes: { 'GET /projects/proj1/agent-questions': { json: { questions: [] } }, 'GET /projects/proj1/agent-tool-approvals': { json: { approvals: [], next_offset: null } },
    [LEVEL]: { json: { project_id: 'proj1', configured_level: 'autonomous', effective_level: 'hands_on', downgrades: ['no_valid_delegation'], scopes: [] } }, [AGENTS]: { json: { agents: [{ agent: 'scout', state: 'running', paused: true, reported_at: '2030-01-01T00:00:00Z' }] } },
    [INBOX]: { json: { items: [{ item_id: 'campaign_approval:c1', project_id: 'proj1', state: 'open', title: 'private title' }], next_cursor: null, sources_unavailable: [] } },
    [GRANTS]: { json: { grants: [{ grant_id: 'grant-private', connection_id: 'link-private', status: 'active', expires_at: '2031-01-01T00:00:00Z', external_account_label: 'account-private' }], next_offset: null } }, ...routes } });
  const view = await render(<Root app={made.app} />); await view.settle(() => made.app.dispatch({ type: 'push', route: { name: 'agents' } })); await view.settle();
  return { ...made, view, lines: () => view.text().split('\n') };
}
describe('autonomy and guardrails card on the agents screen', () => {
  it('shows level, postures, escalations and grants to a person, only as counts and without an action', async () => {
    const { net, view, lines } = await open();
    for (const line of [AUTONOMY_TITLE, AUTONOMY_INTRO, TEXT.ready, '1 in this project', '1 waiting for you', TEXT.grants]) expect(lines()).toContain(line);
    expect(view.text()).toContain('Hands-on (set to Autonomous, lowered because no delegation is usable'); expect(view.text()).toContain('Running: 1.'); expect(view.text()).toContain('Paused: 1.'); expect(view.text()).not.toContain('private');
    expect(view.has(AUTONOMY_TITLE)).toBe(false); expect(net.sent(AGENTS)).toHaveLength(1); expect(net.calls.every(call => call.method === 'GET')).toBe(true);
  });
  it('is absent for an agent credential', async () => { const { net, lines } = await open({}, AGENT); expect(lines()).not.toContain(AUTONOMY_TITLE); expect(net.sent(GRANTS)).toHaveLength(0); });
  it('marks a part as old after a 408 without failing the agents, and clears all of it after a 403', async () => {
    const { app, net, view, lines } = await open(); net.routes[GRANTS] = { status: 408 }; await view.settle(() => app.polling.refresh('agents'));
    expect(lines()).toContain(TEXT.old); expect(lines()).toContain('1 waiting for you'); expect(view.has('Open agent scout')).toBe(true);
    net.routes[GRANTS] = { status: 403 }; await view.settle(() => app.polling.refresh('agents')); expect(lines()).toContain(TEXT.refused); expect(lines()).not.toContain('1 waiting for you'); expect(view.has('Open agent scout')).toBe(true);
  });
  it('keeps refreshing after a 408 on the agents request, and stops after a 409', async () => {
    const { app, net, clock, view, lines } = await open(); const reply = net.routes[AGENTS]!; const wait = (ms: number) => view.settle(() => clock.advance(ms));
    net.routes[AGENTS] = { status: 408 }; await wait(15000); await view.settle(); expect(net.sent(AGENTS)).toHaveLength(2); expect(lines()).toContain(TEXT.old); expect(lines()).toContain('1 in this project'); expect(view.has('Try again')).toBe(true);
    net.routes[AGENTS] = reply; await wait(30000); await view.settle(); expect(net.sent(AGENTS)).toHaveLength(3); expect(lines()).toContain(TEXT.ready); expect(view.has('Try again')).toBe(false);
    net.routes[AGENTS] = { status: 409 }; await wait(15000); await view.settle(); await wait(120000); expect(net.sent(AGENTS)).toHaveLength(4);
  });
  it('stays as it was when the app goes to the background during a read', async () => {
    const { app, net, phase, view, lines } = await open(); expect(lines()).toContain(TEXT.ready); const card = () => app.agents.autonomy.state.get(); const before = card(); net.routes[GRANTS] = () => new Promise<Reply>(() => {});
    net.routes[LEVEL] = { json: { project_id: 'proj1', configured_level: 'escalation', effective_level: 'escalation', downgrades: [], scopes: [] } }; net.routes[INBOX] = { status: 503 };
    await view.settle(() => { void app.polling.refresh('agents').catch(() => {}); }); await view.settle(() => phase('background')); await view.settle(() => phase('active')); await view.settle();
    expect(card()).toBe(before); expect(lines()).toContain(TEXT.ready); expect(lines()).toContain('1 waiting for you'); expect(view.text()).toContain('Hands-on (set to Autonomous');
  });
  it('reads the card again after another screen, and says meanwhile that it was read earlier', async () => {
    let resolve!: (reply: Reply) => void; const { app, net, view, lines } = await open(); await view.settle(() => app.dispatch({ type: 'push', route: { name: 'agent', agent: 'scout' } }));
    net.routes[GRANTS] = () => new Promise<Reply>(done => { resolve = done; }); await view.settle(() => app.dispatch({ type: 'pop' })); expect(lines()).toContain(TEXT.refreshing);
    await view.settle(() => resolve({ json: { grants: [], next_offset: null } })); await view.settle(); expect(lines()).toContain(TEXT.ready); expect(lines()).not.toContain(TEXT.refreshing);
  });
});

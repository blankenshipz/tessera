import { describe, expect, it } from 'vitest';
import { Root } from '../../App';
import { GLANCE_TEXT as TEXT, GLANCE_TITLE } from '../../src/features/projects/glance';
import { topRoute } from '../../src/navigation/navReducer';
import { AGENT, HUMAN, OWNER, signedIn, type Handler, type Reply } from '../fakes';
import { render } from '../render';

const AT = '2030-01-01T00:00:00Z'; const PERSON = ['GET /projects/proj1/involvement', 'GET /projects/proj1/inbox', 'GET /projects/proj1/agents', 'GET /mcp-connections'];
const [LEVEL, INBOX, AGENTS, LINKS] = PERSON as [string, string, string, string]; const USED = 'GET /projects/proj1/modules';
const inbox = (total: number) => ({ items: [], next_cursor: null, counts: { total, overdue: 0 }, sources_unavailable: [] });
async function hub(routes: Record<string, Reply | Handler> = {}, identity: Record<string, unknown> = HUMAN) {
  const made = await signedIn({ identity, routes: { 'GET /interaction/projects/proj1/decisions': { json: { decisions: [] } }, 'GET /projects/proj1/campaigns': { json: { campaigns: [] } }, 'GET /projects/proj1/agent-questions': { json: { questions: [] } }, 'GET /projects/proj1/agent-tool-approvals': { json: { approvals: [], next_offset: null } },
    [LEVEL]: { json: { project_id: 'proj1', configured_level: 'escalation', effective_level: 'escalation', downgrades: [], scopes: [] } }, [USED]: { json: { modules: [{ module_id: 'tessera.trading', installed: true, enabled: true }] } }, [INBOX]: { json: inbox(2) },
    [AGENTS]: { json: { agents: [{ agent: 'agent-private', state: 'running', reported_at: AT }] } }, [LINKS]: { json: { connections: [{ connection_id: 'link-private', connector_id: 'hub-private', state: 'reauth_required', external_account_label: 'label-private' }], next_offset: null } }, ...routes } });
  const view = await render(<Root app={made.app} />); await view.settle(() => made.app.dispatch({ type: 'push', route: { name: 'hub' } })); await view.settle();
  const labels = () => [...view.hosts('View'), ...view.hosts('Pressable')].map(node => String(node.props.accessibilityLabel ?? '')).filter(label => /^(Involvement level|Domain modules|Open escalations|Hosted agents|External connectors): /.test(label));
  return { ...made, view, labels, lines: () => view.text().split('\n') };
}
const ESCALATIONS = 'Open escalations: 2 waiting. Open Inbox & involvement.'; const HOSTED = 'Hosted agents: 1 running of 1. Open Hosted agents.'; const CONNECTORS = `External connectors: 0 active · 1 needs attention. ${TEXT.connectors} Open MCP connectors.`;
const EVERY = ['Involvement level: Escalation.', 'Domain modules: Trading.', ESCALATIONS, HOSTED, CONNECTORS];

describe('project at a glance on the hub', () => {
  it.each([['the owner', OWNER], ['an enrolled person', HUMAN]])('shows %s every tile, labelled and without private text, before the other cards', async (_name, identity) => {
    const { net, view, lines, labels } = await hub({}, identity); expect(labels()).toEqual(EVERY); expect(lines()).toContain(GLANCE_TITLE); expect(view.text()).toMatch(/Read at .+\./); expect(view.text()).not.toContain('private');
    expect(lines().indexOf(GLANCE_TITLE)).toBeLessThan(lines().indexOf('Pending decisions')); expect(net.calls.every(call => call.method === 'GET')).toBe(true); 
    // The badge of the Inbox tab read the same count for itself before the workspace opened.
    for (const path of [...PERSON, USED]) expect(net.sent(path), path).toHaveLength(path === INBOX ? 2 : 1);
  });
  it('shows a credential that is not a person’s only the modules, and sends none of the other reads', async () => { const { net, labels } = await hub({}, AGENT); expect(labels()).toEqual(['Domain modules: Trading.']); for (const path of PERSON) expect(net.sent(path), path).toHaveLength(0); });
  it.each([[ESCALATIONS, 'inbox', 'inbox'], [HOSTED, 'agents', 'agents'], [CONNECTORS, 'workspace', 'mcpConnectors']])('opens the screen of “%s”', async (label, tab, route) => {
    const { app, view } = await hub(); await view.press(label); expect(app.nav.get().active).toBe(tab); expect(topRoute(app.nav.get()).name).toBe(route);
  });
  it('makes only the three tiles that lead somewhere buttons', async () => { const { view } = await hub(); expect(EVERY.map(label => view.has(label))).toEqual([false, false, true, true, true]); });
  it('keeps the values after a 408 without failing the hub, and clears them after a 403', async () => {
    const { app, net, view, lines, labels } = await hub(); net.routes[AGENTS] = { status: 408 }; await view.settle(() => app.polling.refresh('hub'));
    expect(lines()).toContain('1 running of 1'); expect(view.text()).toContain('may be out of date'); expect(lines()).toContain(TEXT.partial); expect(view.has('Try again')).toBe(false);
    net.routes[AGENTS] = { status: 403 }; await view.settle(() => app.polling.refresh('hub')); expect(labels()).toEqual([]); expect(lines()).toContain(TEXT.refused); expect(view.has('Pending decisions: 0')).toBe(true);
  });
  it('stays as it was when the app goes to the background during a read', async () => {
    const { app, net, phase, view, labels } = await hub(); const before = app.projects.glance.state.get(); net.routes[LINKS] = () => new Promise<Reply>(() => {}); net.routes[INBOX] = { json: inbox(9) };
    await view.settle(() => { void app.polling.refresh('hub').catch(() => {}); }); await view.settle(() => phase('background')); expect(app.projects.glance.state.get()).toBe(before); expect(labels()).toEqual(EVERY); expect(view.text()).not.toContain('may be out of date');
  });
  it('shows nothing of the earlier project while the next one is read', async () => {
    const { app, net, view, lines, labels } = await hub(); net.routes['GET /projects/proj2/agents'] = () => new Promise<Reply>(() => {});
    for (const path of ['involvement', 'inbox', 'modules']) net.routes[`GET /projects/proj2/${path}`] = { status: 408 };
    await view.settle(() => app.workspace.select({ id: 'proj2', name: 'Other' })); await view.settle(() => { void app.polling.refresh('hub').catch(() => {}); }); expect(labels()).toEqual([]); expect(lines()).toContain(TEXT.reading);
  });
});

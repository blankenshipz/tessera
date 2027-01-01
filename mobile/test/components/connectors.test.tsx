import { describe, expect, it } from 'vitest';
import { Root } from '../../App';
import type { Route } from '../../src/navigation/routes';
import { approval, APPROVALS, DECIDE, REVOKE_GRANT, REVOKE_LINK, withConnectors } from '../connectors';
import { HUMAN, OWNER, PROJECT, type Handler, type Reply } from '../fakes';
import { render } from '../render';

const BASE: Record<string, Reply | Handler> = { 'GET /projects': { json: { projects: [PROJECT] } }, 'GET /operator/health': { json: { alerts: [] } }, 'GET /admin/projects/proj1/records': { json: { records: [] } }, 'GET /projects/proj1/campaigns': { json: { campaigns: [] } }, 'GET /interaction/projects/proj1/decisions': { json: { decisions: [] } },
  'GET /projects/proj1/agents': { json: { agents: [{ agent: 'scout' }] } }, 'GET /projects/proj1/agent-questions': { json: { questions: [] } }, 'GET /projects/proj1/agents/scout': { json: { agent: 'scout', host_principal_id: 'host1' } } };
async function shell(route: Route, identity: Record<string, unknown> = OWNER, routes: Record<string, Reply | Handler> = {}) {
  const made = await withConnectors({ ...BASE, ...routes }, identity); const view = await render(<Root app={made.app} />); await view.settle(() => made.app.dispatch({ type: 'push', route })); return { ...made, view };
}
describe('connector screens', () => {
  it('leads from administration to a connector and shows its record', async () => {
    const { view } = await shell({ name: 'admin' }); await view.press('MCP connectors'); for (const text of ['Example chat', 'Service account', 'Personal: Ada']) expect(view.text()).toContain(text); await view.press('Open connector Example chat');
    for (const text of ['mcp.example.test:443', '<b>Posts</b> a message', 'Effect class\nwrite_external', 'Approval rule\ndefault', 'Idempotency mode\nnone', 'Snapshot 1', 'approval_required', 'Grants in this project']) expect(view.text()).toContain(text);
    for (const node of view.hosts('Pressable')) expect(node.props.accessibilityLabel).not.toMatch(/register|admit|create|approve|sign in|connect as/i);
  });
  it('revokes a connection and a grant only after confirmation', async () => {
    const { net, view } = await shell({ name: 'mcpConnector', connectorId: 'conn_1' });
    for (const [button, confirm, route] of [['Revoke connection', 'Revoke this exact connection.', REVOKE_LINK], ['Revoke grant', 'Revoke this exact grant.', REVOKE_GRANT]] as const) {
      await view.press(button); await view.type('Reason', 'unused'); const submit = () => view.hosts('Pressable').filter(node => node.props.accessibilityLabel === button).at(-1)!; expect(submit().props.disabled).toBe(true); await view.flip(confirm, true); expect(submit().props.disabled).toBe(false);
      await view.settle(() => { void submit().props.onPress(); }); expect(net.sent(route).map(call => call.body)).toEqual([{ reason: 'unused' }]);
    }
  });
  it('gives an enrolled person their own connections without the directory', async () => {
    const { net, view } = await shell({ name: 'mcpConnectors' }, HUMAN); expect(view.text()).toContain('needs the instance owner credential'); expect(view.hosts('Pressable').filter(node => node.props.accessibilityLabel === 'Revoke connection')).toHaveLength(1); expect(net.calls.some(call => call.path.startsWith('/mcp-connectors'))).toBe(false);
  });
});
describe('where approvals and access surface', () => {
  it('lists pending approvals above open questions and decides one', async () => {
    const { net, view } = await shell({ name: 'agents' }); expect(view.text().indexOf('Pending tool approvals')).toBeGreaterThan(-1); expect(view.text().indexOf('Pending tool approvals')).toBeLessThan(view.text().indexOf('Open questions'));
    net.routes[DECIDE] = () => { net.routes[APPROVALS] = { json: { approvals: [] } }; return { json: {} }; }; await view.press('Review tool call mcp_chat_post by host1'); expect(view.text()).toContain('Review tool call'); await view.press('Deny this call'); expect(net.sent(DECIDE)).toHaveLength(1); expect(view.text()).toContain('No tool call is waiting for approval.');
  });
  it('keeps the agents when approvals cannot be read', async () => { const { view } = await shell({ name: 'agents' }, OWNER, { [APPROVALS]: { status: 404 } }); expect(view.has('Open agent scout')).toBe(true); expect(view.text()).toContain('Control request failed (404)'); });
  it('shows what an agent can reach and as whom', async () => { const { view } = await shell({ name: 'agent', agent: 'scout' }); for (const text of ['Connector access', 'Active grants to host1', 'Example chat', 'Service account', 'usable, within approvals and policy']) expect(view.text()).toContain(text); });
  it('counts waiting approvals on the hub and leads to them', async () => { const { app, view } = await shell({ name: 'hub' }, HUMAN, { [APPROVALS]: { json: { approvals: [approval(), approval({ approval_id: 'appr_2', expires_at: '2029-12-31T00:00:00Z' })] } } }); await view.press('Pending tool approvals: 1'); expect(app.nav.get().active).toBe('agents'); });
  it('says on the hub when approvals cannot be read, without failing the other counts', async () => { const { view } = await shell({ name: 'hub' }, OWNER, { [APPROVALS]: { status: 404 } }); expect(view.has('Pending tool approvals: not available')).toBe(true); expect(view.has('Open agent questions: 0')).toBe(true); expect(view.has('Try again')).toBe(false); });
});

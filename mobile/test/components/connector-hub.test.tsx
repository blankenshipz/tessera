import { describe, expect, it } from 'vitest';
import { Root } from '../../App';
import { HUB_TEXT as TEXT, HUB_TITLE } from '../../src/features/connectors/hub';
import { POSTURE_TEXT, POSTURE_TITLE } from '../../src/features/connectors/posture';
import { APPROVALS, connector, grant, PAST, personal, service, withConnectors } from '../connectors';
import { AGENT, OWNER, type Handler, type Reply } from '../fakes';
import { render } from '../render';

const HUB = 'GET /mcp-connectors'; const LINKS = 'GET /mcp-connections'; const GRANTS = 'GET /projects/proj1/mcp-grants';
async function open(routes: Record<string, Reply | Handler> = {}, identity: Record<string, unknown> = OWNER) {
  const made = await withConnectors({ 'GET /projects/proj1/agents': { json: { agents: [] } }, 'GET /projects/proj1/mcp-calls': { json: { calls: [], next_offset: null } },
    [HUB]: { json: { connectors: [connector(), connector({ connector_id: 'conn_2', display_name: 'Broken wiki', state: 'degraded' })] } }, [LINKS]: { json: { connections: [service, { ...personal, state: 'reauth_required' }] } },
    [GRANTS]: { json: { grants: [grant(), grant({ grant_id: 'grant_old', expires_at: PAST })] } }, ...routes }, identity);
  const view = await render(<Root app={made.app} />); await view.settle(() => made.app.dispatch({ type: 'push', route: { name: 'mcpConnectors' } })); await view.settle();
  return { ...made, view, lines: () => view.text().split('\n') };
}
describe('connector hub overview on the MCP connectors screen', () => {
  it('filters both lists and the card, sends nothing for it, and brings everything back', async () => {
    const { net, view, lines } = await open(); expect(lines()).toContain(HUB_TITLE); expect(lines()).toContain(TEXT.ready); expect(view.has('Open connector Example chat')).toBe(true); const sent = net.calls.length;
    await view.press('Needs attention (3)'); expect(view.button('Needs attention (3)').props.accessibilityState.selected).toBe(true); expect(view.has('Open connector Example chat')).toBe(false); expect(view.has('Open connector Broken wiki')).toBe(true);
    expect(view.text()).toContain('grant grant_old'); expect(view.text()).toContain('Showing 1 of 2 connection(s)'); expect(lines()).toContain('Needs attention: needs sign-in again.'); expect(lines()).not.toContain('research-bot');
    await view.press('Show everything'); expect(view.has('Open connector Example chat')).toBe(true); expect(lines()).toContain('research-bot'); expect(net.calls).toHaveLength(sent); expect(net.calls.every(call => call.method === 'GET')).toBe(true);
  });
  it('refreshes the lists and the overview together, and clears the card after a 403', async () => {
    const { net, view, lines } = await open(); await view.press('Refresh overview'); for (const path of [HUB, LINKS, GRANTS]) expect(net.sent(path)).toHaveLength(2);
    net.routes[GRANTS] = { status: 403 }; await view.press('Refresh overview'); expect(lines()).toContain(TEXT.refused); expect(lines()).not.toContain('Grants in this project'); expect(view.has('Open connector Example chat')).toBe(true);
  });
  it('asks again after a 408 and stops after a 409', async () => {
    const { net, clock, view, lines } = await open(); const reply = net.routes[LINKS]!; const wait = async (ms: number) => { await view.settle(() => clock.advance(ms)); await view.settle(); };
    net.routes[LINKS] = { status: 408 }; await wait(15000); expect(net.sent(LINKS)).toHaveLength(2); expect(lines()).toContain(TEXT.old); expect(lines()).toContain('research-bot');
    net.routes[LINKS] = reply; await wait(30000); expect(net.sent(LINKS)).toHaveLength(3); expect(lines()).toContain(TEXT.ready); net.routes[LINKS] = { status: 409 }; await wait(15000); await wait(120000); expect(net.sent(LINKS)).toHaveLength(4);
  });
  it('shows scope posture and recent activity below the overview, refreshes with it, and clears only that card after its own 403', async () => {
    const { net, view, lines } = await open(); const at = (line: string) => lines().indexOf(line); expect(at(HUB_TITLE)).toBeGreaterThan(-1); expect(at(POSTURE_TITLE)).toBeGreaterThan(at(HUB_TITLE)); expect(at('Connectors')).toBeGreaterThan(-1); expect(lines().lastIndexOf('Connectors')).toBeGreaterThan(at(POSTURE_TITLE));
    for (const line of ['Active grants: 1', 'Can write or do more: 1', 'Past their expiry, not revoked: 1', 'Waiting for a decision: 1', 'Calls counted: 0', 'Latest activity: not recorded']) expect(lines()).toContain(line);
    expect(lines()).not.toContain('conn_1: 1'); await view.press('Active grants by connector'); expect(lines()).toContain('conn_1: 1'); expect(view.text()).not.toMatch(/mcp_chat_post|"lab"|redacted/);
    await view.press('Needs attention (3)'); expect(lines()).toContain('Active grants: 1'); net.routes[APPROVALS] = { status: 408 }; await view.press('Refresh overview'); expect(net.sent(APPROVALS)).toHaveLength(2); expect(lines()).toContain(POSTURE_TEXT.old); expect(lines()).toContain('Waiting for a decision: 1');
    net.routes[APPROVALS] = { status: 403 }; await view.press('Refresh overview'); expect(lines()).toContain(POSTURE_TEXT.refused); expect(lines()).not.toContain('Active grants: 1'); expect(lines()).toContain(TEXT.ready);
  });
  it('is absent for an agent credential', async () => { const { net, lines } = await open({}, AGENT); expect(lines()).not.toContain(HUB_TITLE); expect(lines()).not.toContain(POSTURE_TITLE); expect(net.sent(LINKS)).toHaveLength(0); });
});

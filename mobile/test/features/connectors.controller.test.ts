import { describe, expect, it } from 'vitest';
import type { McpConnection, McpGrant } from '../../src/api/types';
import { MESSAGES } from '../../src/core/errors';
import { approval, APPROVALS, connector, DECIDE, grant, personal, REVOKE_GRANT, REVOKE_LINK, service, withConnectors } from '../connectors';
import { AGENT, digest, HUMAN, tick, type Call, type Reply } from '../fakes';

const mcp = (calls: Call[]) => calls.filter(call => /mcp|agent-tool-approvals/.test(call.path)).map(call => `${call.method} ${call.path.split('?')[0]}`);
const REASON = { reason: ' unused ' };
describe('identity guard', () => {
  it('sends nothing for an agent identity', async () => {
    const { app, net } = await withConnectors({}, AGENT); const { connectors } = app;
    for (const work of [() => connectors.load(), () => connectors.open('conn_1'), () => connectors.loadCalls('conn_1'), () => connectors.loadApprovals(), () => connectors.loadAccess(), () => connectors.openApproval('appr_1'), () => connectors.decide('approve', { confirmed: true }),
      async () => connectors.connectionRevocationForm(service as McpConnection), async () => connectors.grantRevocationForm(grant() as McpGrant)]) await expect(work()).rejects.toThrow(/owner credential/);
    expect(mcp(net.calls)).toEqual([]); expect(app.session.status()).not.toBeNull();
  });
  it('requests no owner-only route for an enrolled person, who still sees connections and grants', async () => {
    const { app, net } = await withConnectors({}, HUMAN); const { connectors } = app; await connectors.load(); await connectors.open('conn_1'); await connectors.loadAccess(); await connectors.loadApprovals(); await expect(connectors.loadCalls('conn_1')).rejects.toThrow('instance owner');
    expect(new Set(mcp(net.calls))).toEqual(new Set(['GET /mcp-connections', 'GET /projects/proj1/mcp-grants', APPROVALS])); expect(connectors.connections.get().value!.items).toHaveLength(2); expect(connectors.agent.get().value!.connectors).toBeNull();
  });
  it('lets an enrolled person revoke only what is theirs', async () => {
    const { app, net } = await withConnectors({}, HUMAN); const { connectors } = app; expect(connectors.canRevokeConnection(service as McpConnection)).toBe(false); expect(() => connectors.connectionRevocationForm(service as McpConnection)).toThrow('Only the owner'); expect(() => connectors.grantRevocationForm(grant() as McpGrant)).toThrow('Only the owner');
    await connectors.connectionRevocationForm(personal as McpConnection).onSubmit(REASON); await connectors.grantRevocationForm(grant({ delegating_user_id: 'person1' }) as McpGrant).onSubmit(REASON); expect(mcp(net.calls).filter(line => line.startsWith('POST'))).toEqual(['POST /mcp-connections/link_2/revoke', REVOKE_GRANT]);
  });
});
describe('reads', () => {
  it('reads the list and one connector without any command', async () => {
    const { app, net } = await withConnectors(); const { connectors } = app; await connectors.load(); expect(connectors.directory.get().value).toEqual([connector()]); await connectors.open('conn_1');
    expect(connectors.detail.get().value!.tools).toHaveLength(1); expect(connectors.snapshots.get().value!.items).toHaveLength(1); expect(connectors.calls.get().value!.items).toHaveLength(1); expect(connectors.grants.get().value!.items).toHaveLength(1); expect(net.calls.every(call => call.method === 'GET')).toBe(true);
    expect(net.sent('GET /projects/proj1/mcp-calls').at(-1)!.path).toContain('connector_id=conn_1'); expect(net.sent('GET /projects/proj1/mcp-grants')[0]!.path).toContain('status=active');
  });
  it('refuses a different connector and keeps the parts that could be read', async () => {
    const { app } = await withConnectors({ 'GET /mcp-connectors/conn_1': { json: connector({ connector_id: 'conn_2' }) } }); await expect(app.connectors.open('conn_1')).rejects.toThrow('matching MCP connector'); expect(app.connectors.detail.get().value).toBeNull(); expect(app.connectors.connections.get().value!.items).toHaveLength(2);
  });
  it.each([['GET /mcp-connectors', 'connectors'], ['GET /mcp-connections', 'connections']])('refuses a malformed reply to %s', async route => { const { app } = await withConnectors({ [route]: { json: {} } }); await expect(app.connectors.load()).rejects.toThrow('usable MCP'); });
  it('follows pages and says when it stopped early', async () => {
    const { app, net } = await withConnectors({ 'GET /mcp-connections': call => { const offset = Number(/offset=(\d+)/.exec(call.path)![1]); return { json: { connections: [{ ...service, connection_id: `link_${offset}` }], next_offset: offset < 2 ? offset + 1 : null } }; } });
    await app.connectors.load(); expect(app.connectors.connections.get().value).toMatchObject({ complete: true, items: [{ connection_id: 'link_0' }, { connection_id: 'link_1' }, { connection_id: 'link_2' }] });
    net.routes['GET /mcp-connections'] = call => ({ json: { connections: [service], next_offset: Number(/offset=(\d+)/.exec(call.path)![1]) + 1 } }); await app.connectors.load(); expect(app.connectors.connections.get().value!.complete).toBe(false); expect(app.connectors.connections.get().value!.items).toHaveLength(5);
  });
  it('drops everything on a project change', async () => { const { app } = await withConnectors(); await app.connectors.open('conn_1'); await app.connectors.openApproval('appr_1'); app.workspace.select({ id: 'proj2' }); for (const store of [app.connectors.detail, app.connectors.grants, app.connectors.approvals, app.connectors.calls]) expect(store.get().value).toBeNull(); expect(app.connectors.review.get()).toBeNull(); });
});
describe('revocation', () => {
  it('revokes one connection with a confirmation and a reason', async () => {
    const { app, net } = await withConnectors({ [REVOKE_LINK]: { json: { upstream_revocation: 'failed' } } }); const form = app.connectors.connectionRevocationForm(service as McpConnection); expect(form.confirm).toBe('Revoke this exact connection.'); expect(form.details).toContainEqual(['Acts as', 'Service account']);
    await expect(form.onSubmit({ reason: ' ' })).rejects.toThrow('Give a reason'); await form.onSubmit(REASON); expect(net.sent(REVOKE_LINK).map(call => call.body)).toEqual([{ reason: 'unused' }]); expect(app.workspace.notice.get()!.text).toContain('did not confirm revocation'); expect(app.connectors.connections.get().value).not.toBeNull();
  });
  it('revokes one grant in this project', async () => { const { app, net } = await withConnectors(); const form = app.connectors.grantRevocationForm(grant() as McpGrant); expect(form.confirm).toBeTruthy(); await form.onSubmit(REASON); expect(net.sent(REVOKE_GRANT).map(call => call.body)).toEqual([{ reason: 'unused' }]); expect(app.workspace.notice.get()!.text).toBe('Grant grant_1 was revoked.'); });
  it('refuses a form that a newer one or a project change replaced, and a revoked record', async () => {
    const { app, net } = await withConnectors(); const old = app.connectors.connectionRevocationForm(service as McpConnection); const next = app.connectors.grantRevocationForm(grant() as McpGrant); await expect(old.onSubmit(REASON)).rejects.toThrow('no longer current'); app.workspace.select({ id: 'proj2' }); await expect(next.onSubmit(REASON)).rejects.toThrow('no longer current');
    expect(() => app.connectors.connectionRevocationForm({ ...service, state: 'revoked' } as McpConnection)).toThrow('Only the owner'); expect(net.calls.every(call => call.method === 'GET')).toBe(true);
  });
});
describe('deciding one exact call', () => {
  it.each([['approve', { confirmed: true }, {}, 'does not show that the call ran'], ['deny', { confirmed: false, reason: ' no ' }, { reason: 'no' }, 'Denied']] as const)('sends the reviewed digest to %s', async (decision, input, extra, notice) => {
    const { app, net } = await withConnectors(); await app.connectors.openApproval('appr_1'); expect(await app.connectors.decide(decision, input)).toBe(true); expect(net.sent(DECIDE).map(call => call.body)).toEqual([{ decision, expected_args_sha256: digest('d'), ...extra }]); expect(app.workspace.notice.get()!.text).toContain(notice); expect(app.connectors.review.get()).toBeNull();
  });
  it('decides on a fresh read, not on the list', async () => { const { app, net } = await withConnectors(); await app.connectors.loadApprovals(); net.routes[APPROVALS] = { json: { approvals: [approval({ args_sha256: digest('e') })] } }; await app.connectors.openApproval('appr_1'); await app.connectors.decide('approve', { confirmed: true }); expect(net.sent(DECIDE)[0]!.body).toMatchObject({ expected_args_sha256: digest('e') }); });
  it('sends nothing unconfirmed, without a review, or after closing', async () => {
    const { app, net } = await withConnectors(); const approve = (confirmed: boolean) => app.connectors.decide('approve', { confirmed }); await expect(approve(true)).rejects.toThrow('no longer current'); await app.connectors.openApproval('appr_1'); await expect(approve(false)).rejects.toThrow('Confirm'); app.connectors.closeApproval(); await expect(approve(true)).rejects.toThrow('no longer current'); expect(net.sent(DECIDE)).toHaveLength(0);
  });
  it('refuses a request that is gone, of another project, or for another approver', async () => {
    const { app, net } = await withConnectors(); await expect(app.connectors.openApproval('appr_2')).rejects.toThrow('no longer waiting'); net.routes[APPROVALS] = { json: { approvals: [approval({ project_id: 'other' })] } }; await expect(app.connectors.openApproval('appr_1')).rejects.toThrow('another project');
    net.routes[APPROVALS] = { json: { approvals: [approval({ required_approver_id: 'person1' })] } }; await app.connectors.openApproval('appr_1'); for (const decision of ['approve', 'deny'] as const) await expect(app.connectors.decide(decision, { confirmed: true })).rejects.toThrow('Only person1'); expect(net.sent(DECIDE)).toHaveLength(0);
  });
  it('checks the expiry again when deciding', async () => { const { app, net, clock } = await withConnectors(); await app.connectors.openApproval('appr_1'); await clock.advance(11 * 60000); await expect(app.connectors.decide('approve', { confirmed: true })).rejects.toThrow('expired'); expect(net.sent(DECIDE)).toHaveLength(0); });
  it('repeats the same command after an unknown outcome', async () => {
    const { app, net } = await withConnectors({ [DECIDE]: () => { throw new Error('socket'); } }); await app.connectors.openApproval('appr_1'); await expect(app.connectors.decide('approve', { confirmed: true })).rejects.toThrow(MESSAGES.unknownOutcome); await app.session.refreshRecovery();
    net.routes[DECIDE] = { json: {} }; await app.connectors.decide('approve', { confirmed: true }); const keys = net.sent(DECIDE).map(call => call.headers['Idempotency-Key']); expect(keys).toHaveLength(2); expect(keys[0]).toBe(keys[1]);
  });
  it('does not announce a decision in another project', async () => {
    let release!: (reply: Reply) => void; const { app } = await withConnectors({ [DECIDE]: () => new Promise<Reply>(resolve => { release = resolve; }) }); await app.connectors.openApproval('appr_1'); const pending = app.connectors.decide('deny', { confirmed: false }); await tick(); app.workspace.select({ id: 'proj2' }); release({ json: {} }); expect(await pending).toBe(false); expect(app.workspace.notice.get()).toBeNull();
  });
});

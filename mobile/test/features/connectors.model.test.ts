import { describe, expect, it } from 'vitest';
import type { McpConnection, McpConnector, McpGrant, McpToolApproval } from '../../src/api/types';
import { agentAccess, agentPrincipal, approvalRows, decisionBlock, handshakeText, mcpAccess, principalBadge, upstream, waitingApprovals } from '../../src/features/connectors/model';
import { approval, connector, grant, PAST, personal, service } from '../connectors';
import { desktop, hasDesktop } from '../desktop';
import { digest } from '../fakes';

const NOW = Date.UTC(2030, 0, 1); const ask = (change = {}) => approval(change) as McpToolApproval;
const HOSTILE = ['plain', 'a\u202eb', 'zero\u200bwidth', 'line\nbreak', '', null, { a: 1 }, '\u{e0041}', '<b>x</b>'];
describe('connector text', () => {
  it('names the principal of a connection or an approval', () => {
    expect(principalBadge(service as McpConnection)).toBe('Service account'); expect(principalBadge(ask())).toBe('Personal: Ada'); expect(principalBadge({ principal_kind: 'user_delegated', owner_principal_id: 'p2' })).toBe('Personal: p2'); expect(principalBadge(undefined)).toBe('Unknown principal');
  });
  it('makes hidden characters visible and keeps markup as text', () => { expect(upstream('a\u202eb')).toBe('a\\u202Eb'); expect(upstream('a\u200bb')).toBe('a\\u{200B}b'); expect(upstream('<b>x</b>')).toBe('<b>x</b>'); });
  it('admits only the owner and an enrolled person', () => { const of = (role: string, kind: string | null) => mcpAccess({ role, kind }); expect([of('human', 'local_owner'), of('human', 'human_session'), of('human', null), of('agent', 'local_owner'), mcpAccess(null)]).toEqual(['owner', 'person', null, null, null]); });
  it('distinguishes unrecorded taint from none', () => { const taint = (value: unknown) => approvalRows(ask({ taint_labels: value })).find(([label]) => label.startsWith('Untrusted'))![1]; expect([taint(undefined), taint([]), taint(['ext_untrusted'])]).toEqual(['not recorded', 'none', 'ext_untrusted']); });
});
describe('approval checks', () => {
  it('counts what still waits', () => { expect(waitingApprovals([ask(), ask({ status: 'denied' }), ask({ expires_at: PAST }), ask({ status: undefined })], NOW)).toHaveLength(2); });
  it.each([[{ expires_at: PAST }, 'expired', 'expired'], [{ expires_at: undefined }, 'expired', 'expired'], [{ required_approver_id: 'other' }, 'Only other', 'Only other'], [{ args_sha256: 'x' }, 'no recorded digest', 'no recorded digest'], [{ args_preview: null }, 'nothing to approve', null], [{ required_approver_id: 'person1' }, null, null]])('checks %j', (change, approve, deny) => {
    for (const [decision, expected] of [['approve', approve], ['deny', deny]] as const) { const found = decisionBlock(ask(change), decision, 'person1', NOW); if (expected === null) expect(found).toBeNull(); else expect(found).toContain(expected); }
  });
});
describe('effective access', () => {
  const status = (g = {}, link: object | null = service, hub: object | null = connector()) => agentAccess('host1', { grants: [grant(g) as McpGrant], connections: link ? [link as McpConnection] : [], connectors: hub ? [hub as McpConnector] : null }, NOW)[0]?.status;
  it('needs a live grant, connection and connector', () => {
    expect(status()).toBe('usable, within approvals and policy'); expect(status({ expires_at: PAST })).toContain('not usable'); expect(status({ expires_at: undefined })).toContain('not usable'); expect(status({}, { ...service, state: 'reauth_required' })).toBe('not usable: the connection is reauth_required');
    expect(status({}, service, connector({ state: 'quarantined' }))).toBe('not usable: the connector is quarantined'); expect(status({}, service, connector({ state: 'degraded' }))).toContain('reads only');
  });
  it('never reads a missing record as access', () => { expect(status({}, null)).toContain('unknown'); expect(status({}, service, null)).toContain('unknown'); });
  it('leaves out other principals and revoked grants', () => { expect(status({ agent_principal_id: 'other' })).toBeUndefined(); expect(status({ status: 'revoked' })).toBeUndefined(); });
  it('prefers the principal of the agent over that of its host', () => { expect(agentPrincipal({ agent_principal_id: 'a', host_principal_id: 'h' })).toBe('a'); expect(agentPrincipal({ bound_host_principal_id: 'b', host_principal_id: 'h' })).toBe('b'); expect(agentPrincipal({ bound_host_principal_id: null })).toBeNull(); });
});
describe.skipIf(!hasDesktop)('parity with desktop/mcp-connectors.mjs', () => {
  it('shows the same text and blocks the same approvals', async () => {
    const view = await desktop('mcp-connectors.mjs'); for (const value of HOSTILE) expect(upstream(value)).toBe(view.upstream(value));
    for (const record of [service, personal, approval(), {}]) expect(principalBadge(record)).toBe(view.principalBadge(record));
    for (const last_handshake of [null, { ok: true, at: 'x' }, { ok: false, at: 'x', error: 'no' }, { ok: null }]) expect(handshakeText(connector({ last_handshake }) as McpConnector)).toBe(view.handshakeText({ last_handshake }));
    for (const change of [{}, { expires_at: PAST }, { required_approver_id: 'o' }, { args_sha256: digest().toUpperCase() }, { args_preview: null }]) expect(decisionBlock(ask(change), 'approve', 'person1', NOW)).toBe(view.approvalBlock(approval(change), 'person1', NOW));
  });
});

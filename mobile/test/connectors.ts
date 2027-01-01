import { digest, OWNER, signedIn, type Handler, type Reply } from './fakes';

/** Connector records as the control plane contract describes them. No server is contacted. */
export const SOON = '2030-01-01T00:10:00Z'; export const PAST = '2029-12-31T23:59:00Z';
export const connector = (change: Record<string, unknown> = {}) => ({ connector_id: 'conn_1', display_name: 'Example chat', kind: 'catalog', state: 'active', revision: 2, endpoint_url: 'https://mcp.example.test/mcp', admission_digest: digest('b'),
  egress_destinations: [{ host: 'mcp.example.test', port: 443 }], last_handshake: { ok: true, at: '2029-12-31T00:00:00Z' },
  tools: [{ upstream_name: 'post', exposed_name: 'mcp_chat_post', description: '<b>Posts</b> a message', effect_class: 'write_external', approval_rule: 'default', idempotency_mode: 'none', enabled: true }], ...change });
export const snapshot = { snapshot_id: 'snap_1', seq: 1, status: 'approved', captured_at: '2029-12-30T00:00:00Z', reviewed_by: 'owner1', tools: [{ name: 'post' }] };
export const service = { connection_id: 'link_1', connector_id: 'conn_1', principal_kind: 'service_account', state: 'active', external_account_label: 'research-bot', granted_scopes: ['chat:write'] };
export const personal = { connection_id: 'link_2', connector_id: 'conn_1', principal_kind: 'user_delegated', owner_principal_id: 'person1', owner_display_name: 'Ada', state: 'active', external_account_label: 'ada', granted_scopes: [] };
export const grant = (change: Record<string, unknown> = {}) => ({ grant_id: 'grant_1', project_id: 'proj1', agent_principal_id: 'host1', connection_id: 'link_1', connector_id: 'conn_1', tool_names: ['mcp_chat_post'], max_effect_class: 'write_external', allow_unattended: false, max_calls_per_day: 5, status: 'active', expires_at: '2030-02-01T00:00:00Z', ...change });
export const approval = (change: Record<string, unknown> = {}) => ({ approval_id: 'appr_1', project_id: 'proj1', agent_principal_id: 'host1', connector_id: 'conn_1', connector_name: 'Example chat', connection_id: 'link_2', connection_principal_kind: 'user_delegated',
  owner_principal_id: 'person1', owner_display_name: 'Ada', exposed_name: 'mcp_chat_post', effect_class: 'write_external', args_preview: { channel: 'lab', token: '[redacted]' }, args_sha256: digest('d'),
  taint_labels: ['ext_untrusted', 'ext_private:link_2'], status: 'pending', expires_at: SOON, ...change });
export const call = { call_id: 'call_1', acting_agent_id: 'host1', connector_id: 'conn_1', tool_name: 'mcp_chat_post', connection_principal_kind: 'service_account', effect_class: 'write_external', outcome: 'refused', refusal_code: 'approval_required', started_at: '2029-12-31T00:00:00Z' };

export const APPROVALS = 'GET /projects/proj1/agent-tool-approvals'; export const DECIDE = 'POST /projects/proj1/agent-tool-approvals/appr_1/decide';
export const REVOKE_LINK = 'POST /mcp-connections/link_1/revoke'; export const REVOKE_GRANT = 'POST /projects/proj1/mcp-grants/grant_1/revoke';
export const ROUTES: Record<string, Reply | Handler> = {
  'GET /mcp-connectors': { json: { connectors: [connector()] } }, 'GET /mcp-connectors/conn_1': { json: connector() }, 'GET /mcp-connectors/conn_1/snapshots': { json: { snapshots: [snapshot] } },
  'GET /mcp-connections': { json: { connections: [service, personal] } }, 'GET /projects/proj1/mcp-grants': { json: { grants: [grant()] } }, 'GET /projects/proj1/mcp-calls': { json: { calls: [call] } },
  [APPROVALS]: { json: { approvals: [approval()] } }, [DECIDE]: { json: {} }, [REVOKE_LINK]: { json: { upstream_revocation: 'confirmed' } }, 'POST /mcp-connections/link_2/revoke': { json: {} }, [REVOKE_GRANT]: { json: {} },
};
export const withConnectors = (routes: Record<string, Reply | Handler> = {}, identity: Record<string, unknown> = OWNER) => signedIn({ identity, routes: { ...ROUTES, ...routes } });

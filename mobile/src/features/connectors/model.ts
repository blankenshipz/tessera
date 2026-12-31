import type {
  HostedAgent, McpActingAs, McpCall, McpConnection, McpConnector, McpGrant, McpPrincipal, McpSnapshot, McpTool, McpToolApproval,
} from '../../api/types';
import { isDigest, isIdentifier, shown } from '../../core/format';
import { visibleText } from '../plans/model';

/** Follows desktop/mcp-connectors.mjs. Everything a connector supplies is untrusted text. */
const INVISIBLE = /[\u00ad\u200b-\u200d\u2060-\u2064\ufeff]|\udb40[\udc00-\udfff]/g;
/** Makes control, direction-changing and zero-width characters visible, so what is reviewed is
 * what the server sent. */
export function upstream(value: unknown): string {
  return visibleText(shown(value)).replace(INVISIBLE, char => `\\u{${char.codePointAt(0)!.toString(16).toUpperCase()}}`);
}
export function upstreamJson(value: unknown): string { return JSON.stringify(value ?? null, null, 2).split('\n').map(upstream).join('\n'); }
const upstreamList = (value: unknown, none: string) => (Array.isArray(value) ? value.map(upstream).join(', ') || none : 'not recorded');

/** `owner` is the root owner credential; `person` is an enrolled person's session. */
export type McpAccess = 'owner' | 'person' | null;
export function mcpAccess(identity: { role: string | null; kind: string | null } | null): McpAccess {
  if (identity?.role !== 'human') return null;
  return identity.kind === 'local_owner' ? 'owner' : identity.kind === 'human_session' ? 'person' : null;
}
export const mayRevokeConnection = (access: McpAccess, me: string | undefined, item: McpConnection): boolean =>
  item.state !== 'revoked' && (access === 'owner' || (access === 'person' && item.principal_kind === 'user_delegated' && !!me && item.owner_principal_id === me));
export const mayRevokeGrant = (access: McpAccess, me: string | undefined, item: McpGrant): boolean =>
  item.status === 'active' && (access === 'owner' || (access === 'person' && !!me && item.delegating_user_id === me));

/** Whose permissions a connection, approval or recorded call uses. */
export function principalBadge(record: McpPrincipal | McpActingAs | null | undefined): string {
  const kind = record?.principal_kind ?? record?.connection_principal_kind;
  if (kind === 'service_account') return 'Service account';
  if (kind === 'user_delegated') return `Personal: ${upstream(record?.owner_display_name ?? record?.owner_principal_id ?? record?.delegating_user_id)}`;
  return 'Unknown principal';
}

export function handshakeText(connector: McpConnector): string {
  const last = connector.last_handshake;
  if (!last) return 'never tested';
  const outcome = last.ok === true ? 'succeeded' : last.ok === false ? 'failed' : 'outcome unknown';
  return `${outcome} at ${upstream(last.at)}${last.error ? ` · ${upstream(last.error)}` : ''}`;
}
export function connectorRows(item: McpConnector): [string, unknown][] {
  return [['State', upstream(item.state)], ...(item.state_reason ? [['State reason', upstream(item.state_reason)] as [string, unknown]] : []),
    ['Source', item.kind === 'catalog' ? 'Reviewed catalog entry' : item.kind === 'custom' ? 'Custom, registered by the owner' : 'not recorded'],
    ['Last handshake', handshakeText(item)], ['Endpoint', upstream(item.endpoint_url)], ['Sign-in', upstream(item.auth_mode)],
    ['Pinned digest', upstream(item.admission_digest)], ['Last use', upstream(item.last_used_at)]];
}
export function egressText(item: McpConnector): string[] {
  return (item.egress_destinations ?? []).map(entry => `${upstream(entry?.host)}:${upstream(entry?.port)}`);
}
export function toolTag(tool: McpTool): string { return tool.quarantined ? 'quarantined' : tool.enabled === false ? 'disabled' : upstream(tool.effect_class); }
export function toolRows(tool: McpTool): [string, unknown][] {
  return [['Name on the server', upstream(tool.upstream_name)], ['Effect class', upstream(tool.effect_class)], ['Approval rule', upstream(tool.approval_rule)],
    ['Idempotency mode', upstream(tool.idempotency_mode)]];
}
export function snapshotRows(item: McpSnapshot): [string, unknown][] {
  return [['Captured', upstream(item.captured_at)], ['Digest', upstream(item.upstream_catalog_sha256)], ['Tools', item.tools?.length],
    ['Reviewed by', upstream(item.reviewed_by)], ['Reviewed', upstream(item.reviewed_at)]];
}
export function connectionRows(item: McpConnection): [string, unknown][] {
  return [['Connection', upstream(item.connection_id)], ['Scopes', upstreamList(item.granted_scopes, 'none')], ['Credential expires', upstream(item.secret_expires_at)]];
}
export function grantTools(item: McpGrant): string {
  return Array.isArray(item.tool_names) ? upstreamList(item.tool_names, 'no tools') : item.tool_class ? `every tool in class ${upstream(item.tool_class)}` : 'not recorded';
}
export function grantRows(item: McpGrant): [string, string][] {
  return [['Grant', upstream(item.grant_id)], ['Agent', upstream(item.agent_principal_id)], ['Tools', grantTools(item)], ['Highest effect class', upstream(item.max_effect_class)],
    ['Unattended use', item.allow_unattended === true ? 'allowed, read-only' : item.allow_unattended === false ? 'no' : 'not recorded'], ['Calls a day', upstream(item.max_calls_per_day)], ['Expires', upstream(item.expires_at)]];
}
export function callRows(item: McpCall): [string, unknown][] {
  return [['Started', upstream(item.started_at)], ['Agent', upstream(item.acting_agent_id)], ['Permissions used', principalBadge(item)],
    ['On behalf of', item.on_behalf_of_principal_id ? upstream(item.on_behalf_of_principal_id) : 'nobody'], ['Effect class', upstream(item.effect_class)],
    ...(item.refusal_code ? [['Refusal', upstream(item.refusal_code)] as [string, unknown]] : [])];
}

// Approvals
const expired = (value: string | null | undefined, now: number) => { const at = Date.parse(value ?? ''); return !Number.isFinite(at) || at <= now; };
/** Requests still waiting for a person. One whose expiry has passed is already denied. */
export function waitingApprovals(items: McpToolApproval[], now: number): McpToolApproval[] {
  return items.filter(item => (item.status ?? 'pending') === 'pending' && !(Date.parse(item.expires_at ?? '') <= now));
}
export type McpDecision = 'approve' | 'deny';
/** Why this person cannot make this decision here, or null. */
export function decisionBlock(item: McpToolApproval, decision: McpDecision, me: string | undefined, now: number): string | null {
  if (expired(item.expires_at, now)) return 'This request has expired. An expired request is denied.';
  if (item.required_approver_id && item.required_approver_id !== me) return `Only ${upstream(item.required_approver_id)} may decide this, because the call would act as that person.`;
  if (!isDigest(item.args_sha256)) return 'The exact call has no recorded digest, so it cannot be decided here.';
  if (decision === 'approve' && (item.args_preview === undefined || item.args_preview === null)) return 'The arguments were not returned, so there is nothing to approve.';
  return null;
}
export function approvalRows(item: McpToolApproval): [string, unknown][] {
  return [['Connector', upstream(item.connector_name ?? item.connector_id)], ['Tool', upstream(item.exposed_name)], ['Acting agent', upstream(item.agent_principal_id)],
    ['Acts as', principalBadge(item)], ['Effect class', upstream(item.effect_class)],
    ['Untrusted or private sources in this run', upstreamList(item.taint_labels, 'none')],
    ['Call digest', upstream(item.args_sha256)], ['Expires', upstream(item.expires_at)]];
}

// Effective access of one hosted agent
export interface AccessRow { grant: McpGrant; connector: string; badge: string; status: string }
export interface AccessInput { grants: McpGrant[]; connections: McpConnection[]; /** Null when this identity may not read the directory. */ connectors: McpConnector[] | null }
/** The principal that grants name for this agent. A host's principal can serve several agents. */
export function agentPrincipal(agent: Partial<HostedAgent>): string | null {
  return [agent.agent_principal_id, agent.bound_host_principal_id, agent.host_principal_id].find(isIdentifier) ?? null;
}
/** Active grants for the principal, each with the first recorded reason it cannot be used now.
 * A missing record is reported as unknown and never as access. */
export function agentAccess(principal: string, { grants, connections, connectors }: AccessInput, now: number): AccessRow[] {
  return grants.filter(grant => grant.agent_principal_id === principal && grant.status === 'active').map(grant => {
    const connection = connections.find(item => item.connection_id === grant.connection_id);
    const connectorId = connection?.connector_id ?? grant.connector_id;
    const connector = connectors?.find(item => item.connector_id === connectorId);
    const status = expired(grant.expires_at, now) ? 'not usable: the grant has expired or records no expiry'
      : !connection ? 'unknown: the connection was not returned'
      : connection.state !== 'active' ? `not usable: the connection is ${upstream(connection.state)}`
      : !connector ? 'unknown: the connector state was not returned'
      : connector.state === 'degraded' ? 'reads only: the connector is degraded'
      : connector.state !== 'active' ? `not usable: the connector is ${upstream(connector.state)}`
      : 'usable, within approvals and policy';
    return { grant, connector: upstream(connector?.display_name ?? connectorId), badge: principalBadge(connection), status };
  });
}

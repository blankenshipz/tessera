import type { McpCall, McpConnection, McpConnector, McpGrant, McpSnapshot, McpToolApproval } from '../../api/types';
import { UserError } from '../../core/errors';
import { shown } from '../../core/format';
import type { Read } from '../../core/guards';
import { createStore } from '../../core/store';
import type { Scope, Workspace } from '../../session/workspace';
import { createRecord, requireProject, STALE_REVIEW } from '../../sync/resource';
import type { FormSpec } from '../../ui/form';
import { decisionBlock, grantRows, mayRevokeConnection, mayRevokeGrant, mcpAccess, principalBadge, upstream, type AccessInput, type McpDecision } from './model';

const PAGE = 200;
const PAGES = 5;
const CALL_PAGE = 50;
export const PERSON_NEEDED = 'MCP connectors need the owner credential or an enrolled person.';
export const OWNER_NEEDED = 'This needs the instance owner credential.';

/** `complete` is false when the page bound was reached first. */
export interface Rows<T> { items: T[]; complete: boolean }
export interface ConnectorCalls { connectorId: string; items: McpCall[]; next: number | null }
export interface ConnectorSnapshots { connectorId: string; items: McpSnapshot[] }
export interface AgentAccess extends AccessInput { complete: boolean }
export interface ToolReview { read: Read<Scope>; approval: McpToolApproval }

type Page<T> = { items: T[] | undefined; next: number | null | undefined };
function pageOf<T>({ items, next }: Page<T>, name: string, offset: number, limit: number): { items: T[]; next: number | null } {
  if (!Array.isArray(items)) throw new UserError(`The control plane did not return a usable ${name} list.`);
  const known = Number.isSafeInteger(next) && next! > offset ? next! : null;
  return { items, next: known ?? (items.length >= limit ? offset + items.length : null) };
}
async function readAll<T>(name: string, fetch: (page: { offset: number; limit: number }) => Promise<Page<T>>): Promise<Rows<T>> {
  const items: T[] = []; let offset = 0;
  for (let count = 0; count < PAGES; count++) {
    const page = pageOf(await fetch({ offset, limit: PAGE }), name, offset, PAGE);
    items.push(...page.items);
    if (page.next === null) return { items, complete: true };
    offset = page.next;
  }
  return { items, complete: false };
}
async function together(work: Promise<unknown>[]): Promise<void> {
  const failed = (await Promise.allSettled(work)).find(result => result.status === 'rejected');
  if (failed) throw failed.reason;
}

/** Reads, revocations and the decision on one exact call. Nothing here can add authority.
 *
 * The directory, a connector's detail and the call ledger are owner routes, so they are never
 * requested for anyone else. Connections, grants and approvals also serve an enrolled person. */
export function createConnectorsController(ws: Workspace, now: () => number = Date.now) {
  const { session } = ws;
  const directory = createRecord<McpConnector[]>(ws, 'MCP connector list');
  const detail = createRecord<McpConnector>(ws, 'MCP connector');
  const snapshots = createRecord<ConnectorSnapshots>(ws, 'MCP snapshot list');
  const connections = createRecord<Rows<McpConnection>>(ws, 'MCP connection list');
  const grants = createRecord<Rows<McpGrant>>(ws, 'MCP grant list');
  const approvals = createRecord<Rows<McpToolApproval>>(ws, 'pending tool approval list');
  const calls = createRecord<ConnectorCalls>(ws, 'MCP call list');
  const agent = createRecord<AgentAccess>(ws, 'agent connector access');
  const review = createStore<ToolReview | null>(null);
  ws.onClear(() => review.set(null));

  const access = () => mcpAccess(ws.identity());
  const me = () => ws.identity()?.principalId;
  const requirePerson = () => { if (!access()) throw new UserError(PERSON_NEEDED); };
  const requireOwner = () => { if (access() !== 'owner') throw new UserError(OWNER_NEEDED); };

  const readConnectors = async (signal?: AbortSignal) => pageOf({ items: (await session.apiFor(signal).listMcpConnectors()).connectors, next: null }, 'MCP connector', 0, Infinity).items;
  const readConnections = (signal?: AbortSignal) => readAll<McpConnection>('MCP connection', async page => {
    const reply = await session.apiFor(signal).listMcpConnections(page); return { items: reply.connections, next: reply.next_offset };
  });
  const readGrants = (project: string, signal?: AbortSignal) => readAll<McpGrant>('MCP grant', async page => {
    const reply = await session.apiFor(signal).listProjectMcpGrants(project, { ...page, status: 'active' }); return { items: reply.grants, next: reply.next_offset };
  });
  const readApprovals = (project: string, signal?: AbortSignal) => readAll<McpToolApproval>('pending tool approval', async page => {
    const reply = await session.apiFor(signal).listProjectAgentToolApprovals(project, { ...page, status: 'pending' }); return { items: reply.approvals, next: reply.next_offset };
  });

  async function loadDirectory(signal?: AbortSignal) { requireOwner(); await directory.load(() => readConnectors(signal)); }
  async function loadConnections(signal?: AbortSignal) { requirePerson(); await connections.load(() => readConnections(signal)); }
  async function loadGrants(signal?: AbortSignal) { requirePerson(); const project = requireProject(ws); await grants.load(() => readGrants(project.id, signal)); }
  async function loadApprovals(signal?: AbortSignal) { requirePerson(); const project = requireProject(ws); await approvals.load(() => readApprovals(project.id, signal)); }

  async function load(signal?: AbortSignal) {
    requirePerson();
    await together([loadConnections(signal), ...(access() === 'owner' ? [loadDirectory(signal)] : [])]);
  }

  async function loadCalls(id: string, append = false, signal?: AbortSignal) {
    requireOwner();
    const project = requireProject(ws);
    const previous = append && calls.state.get().value?.connectorId === id ? calls.state.get().value : null;
    if (calls.state.get().value?.connectorId !== id) calls.clear();
    await calls.load(async () => {
      const offset = previous?.next ?? 0;
      const reply = await session.apiFor(signal).listProjectMcpCalls(project.id, { connectorId: id, offset, limit: CALL_PAGE });
      const page = pageOf({ items: reply.calls, next: reply.next_offset }, 'MCP call', offset, CALL_PAGE);
      return { connectorId: id, items: [...(previous?.items ?? []), ...page.items], next: page.next };
    });
  }

  async function open(id: string, signal?: AbortSignal) {
    requirePerson();
    if (detail.state.get().value?.connector_id !== id) detail.clear();
    if (snapshots.state.get().value?.connectorId !== id) snapshots.clear();
    await together([loadConnections(signal), loadGrants(signal), ...(access() === 'owner' ? [
      detail.load(() => session.apiFor(signal).getMcpConnector(id), item => item.connector_id === id),
      snapshots.load(async () => ({ connectorId: id, items: (await session.apiFor(signal).listMcpConnectorSnapshots(id)).snapshots as McpSnapshot[] }), value => Array.isArray(value.items)),
      loadCalls(id, false, signal)] : [])]);
  }

  /** What the agent screen needs to say which grants work now. */
  async function loadAccess(signal?: AbortSignal) {
    requirePerson();
    const project = requireProject(ws);
    await agent.load(async () => {
      const [granted, connected, connectors] = await Promise.all([readGrants(project.id, signal), readConnections(signal), access() === 'owner' ? readConnectors(signal) : null]);
      return { grants: granted.items, connections: connected.items, connectors, complete: granted.complete && connected.complete };
    });
  }

  const reasonField = { name: 'reason', label: 'Reason', kind: 'multiline', required: true, maxLength: 500 } as const;
  const givenReason = (value: string | undefined) => { const reason = (value ?? '').trim(); if (!reason) throw new UserError('Give a reason.'); return { reason }; };

  function connectionRevocationForm(item: McpConnection): FormSpec {
    requirePerson();
    if (!mayRevokeConnection(access(), me(), item)) throw new UserError('Only the owner or the person this connection belongs to can revoke it.');
    const read = ws.reads.begin('mcp-revocation'); const id = item.connection_id;
    return { title: 'Revoke connection', submit: 'Revoke connection', confirm: 'Revoke this exact connection.', fields: [reasonField],
      details: [['Connection', upstream(id)], ['Acts as', principalBadge(item)], ['Account', upstream(item.external_account_label)]],
      effect: ['Destroys the stored secret and revokes every grant that uses this connection. It cannot be undone here.'],
      async onSubmit(values) {
        const body = givenReason(values.reason);
        if (!read.live()) throw new UserError(STALE_REVIEW);
        const { result, live } = await ws.command(`revokeMcpConnection:${id}`, body, key => ws.api.revokeMcpConnection(id, body, key), read);
        if (!live) return;
        ws.say(`Connection ${shown(id)} was revoked.${result?.upstream_revocation === 'failed' ? ' The service itself did not confirm revocation; remove the access there too.' : ''}`);
        await Promise.allSettled([loadConnections(), ...(ws.project.get() ? [loadGrants()] : [])]);
      } };
  }

  function grantRevocationForm(item: McpGrant): FormSpec {
    requirePerson();
    const project = requireProject(ws);
    if (!mayRevokeGrant(access(), me(), item)) throw new UserError('Only the owner or the person who gave this grant can revoke it.');
    const read = ws.reads.begin('mcp-revocation'); const id = item.grant_id;
    return { title: 'Revoke grant', submit: 'Revoke grant', confirm: 'Revoke this exact grant.', fields: [reasonField], details: grantRows(item),
      effect: ['The agent loses this access in this project. Calls that already ran are not undone.'],
      async onSubmit(values) {
        const body = givenReason(values.reason);
        if (!read.live()) throw new UserError(STALE_REVIEW);
        const { live } = await ws.command(`revokeProjectMcpGrant:${project.id}:${id}`, body, key => ws.api.revokeProjectMcpGrant(project.id, id, body, key), read);
        if (!live) return;
        ws.say(`Grant ${shown(id)} was revoked.`);
        await Promise.allSettled([loadGrants()]);
      } };
  }

  /** Always decide on a fresh read, never on the card that was already on screen. */
  async function openApproval(id: string): Promise<void> {
    requirePerson();
    const project = requireProject(ws);
    const read = ws.reads.begin('mcp-approval');
    review.set(null);
    const pending = await readApprovals(project.id);
    if (!read.live()) return;
    approvals.set(pending);
    const approval = pending.items.find(item => item.approval_id === id);
    if (!approval && !pending.complete) throw new UserError('More requests are waiting than were read, and this one was not among them.');
    if (!approval || (approval.status ?? 'pending') !== 'pending') throw new UserError('This request is no longer waiting for a decision.');
    if (approval.project_id !== undefined && approval.project_id !== project.id) throw new UserError('The control plane returned a request of another project.');
    review.set({ read, approval });
  }

  /** Returns false if the workspace moved on while the command was in flight. */
  async function decide(decision: McpDecision, input: { confirmed: boolean; reason?: string }): Promise<boolean> {
    requirePerson();
    const project = requireProject(ws); const reviewed = review.get();
    if (!reviewed?.read.live()) throw new UserError(STALE_REVIEW);
    const { approval, read } = reviewed; const id = approval.approval_id;
    const blocked = decisionBlock(approval, decision, me(), now());
    if (blocked) throw new UserError(blocked);
    if (decision === 'approve' && !input.confirmed) throw new UserError('Confirm the displayed call first.');
    const reason = (input.reason ?? '').trim();
    const body = { decision, expected_args_sha256: approval.args_sha256, ...(reason ? { reason } : {}) };
    const { live } = await ws.command(`decideProjectAgentToolApproval:${project.id}:${id}`, body, key => ws.api.decideProjectAgentToolApproval(project.id, id, body, key), read);
    if (!live) return false;
    review.set(null);
    ws.say(decision === 'approve' ? 'Approved for one use. This does not show that the call ran.' : 'Denied. The agent may not make this call.');
    await Promise.allSettled([loadApprovals()]);
    return true;
  }

  return { directory: directory.state, detail: detail.state, snapshots: snapshots.state, connections: connections.state, grants: grants.state,
    approvals: approvals.state, calls: calls.state, agent: agent.state, review, now, access,
    load, open, loadCalls, loadApprovals, loadAccess, connectionRevocationForm, grantRevocationForm, openApproval, decide,
    closeApproval: () => { ws.reads.cancel('mcp-approval'); review.set(null); },
    block: (approval: McpToolApproval, decision: McpDecision) => decisionBlock(approval, decision, me(), now()),
    canRevokeConnection: (item: McpConnection) => mayRevokeConnection(access(), me(), item),
    canRevokeGrant: (item: McpGrant) => mayRevokeGrant(access(), me(), item) };
}

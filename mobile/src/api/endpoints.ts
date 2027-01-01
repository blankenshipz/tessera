import { ApiError, MESSAGES } from '../core/errors';
import { isRecord } from '../core/format';
import * as body from './bodies';
import { ARTIFACT_LIMIT, type Connection, type ControlClient, type RequestOptions } from './client';
import type * as T from './types';
import {
  agentName, agentRunId, boundedInteger, day, experimentDefinitionId, inboxCursor, inboxItemId, inboxKind, instant, interactionPageQuery, invalid,
  mcpApprovalQuery, mcpCallQuery, mcpConnectionQuery, mcpGrantQuery, moduleId, oneOf,
  operationId, pageQuery, pinDigest, planDigest, policyRef, resourceId as id, scenario, seasonId, secProposalId, securityId,
  ticker, tradingPageQuery, waveLabel,
} from './validators';

type Page = T.PageArg;
type Rec = T.Open;

function query(values: Record<string, string | undefined>): string {
  const parts = Object.entries(values).filter(([, value]) => value !== undefined).map(([name, value]) => `${name}=${value}`);
  return parts.length ? `?${parts.join('&')}` : '';
}

/** Validates an optional argument. An empty string is given, and therefore refused. */
const given = (value: string | undefined, check: (value: string) => string) => (value === undefined ? undefined : check(value));

/** An optional argument whose absence may also be written as null. */
const optional = (value: unknown, check: (value: unknown) => string) => (value == null ? undefined : check(value));

function inboxQuery(input: T.InboxQueryArg = {}): string {
  const message = 'Invalid inbox query.';
  const { kind, includeSnoozed = false, cursor, limit = 50 } = body.closedBody(input, ['kind', 'includeSnoozed', 'cursor', 'limit'], message);
  if (typeof includeSnoozed !== 'boolean') invalid(message);
  return query({ kind: optional(kind, inboxKind), include_snoozed: String(includeSnoozed), cursor: optional(cursor, inboxCursor),
    limit: String(boundedInteger(limit, 1, 200, message)) });
}
function involvementQuery(input: T.InvolvementQueryArg = {}): string {
  const { campaignId, agent } = body.closedBody(input, ['campaignId', 'agent'], 'Invalid involvement query.');
  return query({ campaign_id: optional(campaignId, id), agent: optional(agent, agentName) });
}

// Agent memory and shared contexts. Their records hold private text and files, and the phone asks the
// control plane directly, so the reply is reduced here, as in desktop/connection.mjs: only counts, kinds
// and times leave this module.
const AGENT_MEMORY_KINDS = ['working', 'run_summary', 'handoff', 'fact', 'lesson', 'anti_pattern', 'preference', 'hypothesis', 'decision'];
// A list names no newest record: pinned ones come first. So the newest of each half is read. The archived
// records only need their total, which is right at any offset, so that read skips every record.
const AGENT_MEMORY_READS: Record<T.AgentMemoryPart, { pinned?: string; status?: string; offset?: string }> = {
  pinned: { pinned: 'true' }, unpinned: { pinned: 'false' }, archived: { status: 'archived', offset: String(Number.MAX_SAFE_INTEGER) },
};
/** A shared file is at most 64 KiB and arrives with its record, so a longer page could pass the reply limit. */
const AGENT_CONTEXTS_PAGE = 40;
const isCount = (value: unknown): value is number => Number.isSafeInteger(value) && (value as number) >= 0;
function recordedAt(value: unknown): string | null {
  return typeof value === 'string' && /^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(\.\d{1,9})?(Z|[+-]\d\d:\d\d)$/.test(value) && Number.isFinite(Date.parse(value)) ? value : null;
}
function agentMemoryQuery(part: T.AgentMemoryPart): string {
  if (typeof part !== 'string' || !Object.hasOwn(AGENT_MEMORY_READS, part)) invalid('Invalid agent memory read.');
  const { pinned, status, offset } = AGENT_MEMORY_READS[part];
  return query({ pinned, status, limit: '1', offset });
}
function agentMemoryCounts(reply: unknown, project: string): T.AgentMemoryCounts {
  const { total, quota, records, quota_warning: warning } = isRecord(reply) ? reply : {};
  const newest: unknown = Array.isArray(records) ? records[0] : undefined;
  if (!isCount(total) || !isRecord(quota) || !isCount(quota.active_records) || !isRecord(quota.by_kind) || !Array.isArray(records)
      || records.length > 1 || (records.length > 0 && !(isRecord(newest) && newest.project_id === project))) {
    throw new ApiError('protocol', 'The control plane did not return usable agent memory counts.');
  }
  const kinds = quota.by_kind;
  const counts = AGENT_MEMORY_KINDS.map((kind): [string, unknown] => { const found = Object.hasOwn(kinds, kind) ? kinds[kind] : null; return [kind, isRecord(found) ? found.active_records : 0]; });
  return { total, active: quota.active_records, max_active: isCount(quota.max_records) ? quota.max_records : null, near_limit: warning === true,
    by_kind: Object.fromEntries(counts.filter((entry): entry is [string, number] => isCount(entry[1]) && entry[1] > 0)),
    newest_at: recordedAt(isRecord(newest) ? newest.updated_at : null) };
}
/** `next_offset` is null at the end of the list. It is left out when the reply has none, as from an older
 * control plane, or an unusable one: the end is then not known. */
function agentContextFacts(reply: unknown, project: string, offset: number): T.AgentContextFacts {
  if (!isRecord(reply) || !Array.isArray(reply.contexts)) throw new ApiError('protocol', 'The control plane did not return usable shared contexts.');
  const next = reply.next_offset;
  return { ...(next === null || (isCount(next) && next > offset) ? { next_offset: next } : {}), contexts: reply.contexts.map((item: unknown) => (!isRecord(item) || item.project_id !== project ? null : {
    created_at: recordedAt(item.created_at), classification: item.classification === 'public' || item.classification === 'project' ? item.classification : null,
    artifact: item.artifact === true || Object.hasOwn(item, 'artifact_id') })) };
}
function agentContextsQuery(page: T.PageArg = {}): string {
  const { offset = 0, limit = AGENT_CONTEXTS_PAGE } = body.closedBody(page, ['offset', 'limit'], 'Invalid page bounds.') as T.PageArg;
  boundedInteger(limit, 1, AGENT_CONTEXTS_PAGE, 'Invalid page bounds.');
  return `?${pageQuery({ offset, limit })}`;
}

/** One function per verified route, with the desktop's names and argument order.
 *
 * Deliberately absent: credential issuance, protected-secret enrollment, administration
 * record writes, server-wide module and experiment-version decisions, every Trading write, and every MCP
 * command that adds authority (registration, admission, review, tool policy, sign-in, grants). */
export function createApi(client: ControlClient, connection: () => Connection | null, options: RequestOptions = {}) {
  const active = (): Connection => {
    const current = connection();
    if (!current) throw new ApiError('stale', MESSAGES.noConnection);
    return current;
  };
  const get = <R = Rec>(path: string, extra: RequestOptions = {}) => client.get<R>(active(), path, { ...options, ...extra });
  // Commands ignore the caller's signal: aborting one would turn a known outcome into an unknown one.
  const post = <R = Rec>(path: string, payload: unknown, key?: string) => client.send<R>(active(), 'POST', path, payload, key);
  const put = <R = Rec>(path: string, payload: unknown, key?: string) => client.send<R>(active(), 'PUT', path, payload, key);
  const remove = <R = Rec>(path: string, key?: string) => client.send<R>(active(), 'DELETE', path, {}, key);
  // MCP routes are for the owner or an enrolled person. As on the desktop, refuse anyone else here,
  // before anything is sent. Arguments are checked first.
  const mcp = (path: string): string => {
    const { identity } = active();
    if (identity && !(identity.role === 'human' && (identity.kind === 'local_owner' || identity.kind === 'human_session'))) {
      invalid('MCP connectors need the owner credential or an enrolled person. Nothing was sent.');
    }
    return path;
  };

  return {
    // Session
    recovery: () => get<T.Recovery>('/recovery'),
    operatorHealth: () => get<T.OperatorHealth>('/operator/health'),

    // Projects, plans and decisions
    projects: (page?: Page) => get<{ projects?: T.Project[] }>(`/projects?${pageQuery(page)}`),
    createProject: (payload: T.CreateProject, key?: string) => post<T.Project>('/projects', payload, key),
    listProjectModules: (project: string) => get<{ modules?: T.ProjectModule[] }>(`/projects/${id(project)}/modules`),
    activateProjectModule: (project: string, module: string, payload?: { config?: Rec | null } | null, key?: string) =>
      post<T.ProjectModule>(`/projects/${id(project)}/modules/${moduleId(module)}/activate`, body.projectModuleBody(payload), key),
    deactivateProjectModule: (project: string, module: string, key?: string) =>
      remove<T.ProjectModuleRemoved>(`/projects/${id(project)}/modules/${moduleId(module)}`, key),
    tasks: (project: string, page?: Page) => get<{ tasks?: T.Task[] }>(`/projects/${id(project)}/tasks?${pageQuery(page)}`),
    createTask: (project: string, payload: unknown, key?: string) => post<T.Task>(`/projects/${id(project)}/tasks`, payload, key),
    revisions: (task: string, page?: Page) => get(`/tasks/${id(task)}/revisions?${pageQuery(page)}`),
    taskPlan: (task: string, digest: string) => get<T.Plan>(`/tasks/${id(task)}/plans/${planDigest(digest)}`),
    reviseTaskPlan: (task: string, payload: unknown, key?: string) => put(`/tasks/${id(task)}/plan`, payload, key),
    approve: (task: string, payload: unknown, key?: string) => post(`/tasks/${id(task)}/approve`, payload, key),
    autonomySessions: (task: string) => get<{ sessions?: Rec[] }>(`/tasks/${id(task)}/autonomy-sessions`),
    remoteExecutions: (task: string) => get<{ routes?: T.RemoteExecution[] }>(`/tasks/${id(task)}/remote-executions`),
    remoteExecution: (route: string) => get<T.RemoteExecution>(`/remote-executions/${id(route)}`),
    remoteExecutionCommand: (route: string, payload: unknown, key?: string) => post(`/remote-executions/${id(route)}/commands`, payload, key),
    decisions: (project: string, page?: Page) =>
      get<{ decisions?: T.Decision[] }>(`/interaction/projects/${id(project)}/decisions?${interactionPageQuery(page)}&status=pending`),
    resolveDecision: (payload: unknown, key?: string) => post('/interaction/decisions/resolve', payload, key),
    createDecision: (payload: unknown, key?: string) => post('/interaction/decisions', payload, key),

    // Operations
    workers: (project: string, page?: Page) => get<{ workers?: T.Worker[] }>(`/projects/${id(project)}/workers?${pageQuery(page)}`),
    remoteWorkflows: (project: string, page?: Page) =>
      get<{ remote_workflows?: T.RemoteWorkflow[] }>(`/projects/${id(project)}/remote-workflows?${pageQuery(page)}`),
    remoteWorkflow: (operation: string) => get<T.RemoteWorkflow>(`/remote-workflows/${operationId(operation)}`),
    executionGrant: (grant: string) => get<T.Grant>(`/execution-grants/${id(grant)}`),
    revokeExecutionGrant: (grant: string, payload: unknown, key?: string) => post(`/execution-grants/${id(grant)}/revoke`, payload, key),
    recoveryReconciliations: (grant: string) =>
      get<{ recovery_reconciliations?: T.RecoveryRecord[] }>(`/execution-grants/${id(grant)}/recovery-reconciliations`),
    reconcileLostWorkerOperation: (grant: string, payload: unknown, key?: string) =>
      post(`/execution-grants/${id(grant)}/recovery-reconciliations`, payload, key),

    // Experiments and conclusions
    experiments: (project: string, page?: Page) =>
      get<{ experiments?: T.Ledger[] }>(`/projects/${id(project)}/experiments?${pageQuery(page)}`),
    experiment: (experiment: string) => get<T.Ledger>(`/experiments/${id(experiment)}`),
    experimentExport: (experiment: string) => get<T.Ledger>(`/experiments/${id(experiment)}/export`),
    createExperiment: (project: string, payload: unknown, key?: string) => post(`/projects/${id(project)}/experiments`, payload, key),
    reviseExperiment: (experiment: string, payload: unknown, key?: string) => post(`/experiments/${id(experiment)}/designs`, payload, key),
    admitExperimentAttempt: (variant: string, payload: unknown, key?: string) => post(`/experiment-variants/${id(variant)}/admitted-attempts`, payload, key),
    dispatchAdmittedAttempt: (attempt: string, payload: unknown, key?: string) => post(`/experiment-admitted-attempts/${id(attempt)}/dispatch`, payload, key),
    resolveAdmittedAttempt: (attempt: string, payload: unknown, key?: string) => post(`/experiment-admitted-attempts/${id(attempt)}/resolve`, payload, key),
    linkAttemptArtifacts: (attempt: string, payload: unknown, key?: string) => post(`/experiment-attempts/${id(attempt)}/artifacts`, payload, key),
    recordMeasurement: (attempt: string, payload: unknown, key?: string) => post(`/experiment-attempts/${id(attempt)}/measurements`, payload, key),
    createConclusion: (experiment: string, payload: unknown, key?: string) => post(`/experiments/${id(experiment)}/conclusions`, payload, key),
    updateConclusion: (conclusion: string, payload: unknown, key?: string) => put(`/conclusions/${id(conclusion)}`, payload, key),
    reviewConclusion: (conclusion: string, payload: unknown, key?: string) => post(`/conclusions/${id(conclusion)}/review`, payload, key),
    amendConclusion: (conclusion: string, payload: unknown, key?: string) => post(`/conclusions/${id(conclusion)}/amendments`, payload, key),

    // Artifacts and custody
    artifacts: (project: string, page?: Page) => get<{ artifacts?: T.Artifact[] }>(`/projects/${id(project)}/artifacts?${pageQuery(page)}`),
    artifactManifests: (project: string, page?: Page) =>
      get<{ artifact_manifests?: T.Manifest[] }>(`/projects/${id(project)}/artifact-manifests?${pageQuery(page)}`),
    artifactDispositions: (manifest: string, page?: Page) =>
      get<{ dispositions?: Rec[] }>(`/artifact-manifests/${id(manifest)}/dispositions?${pageQuery(page)}`),
    recordArtifactDisposition: (manifest: string, payload: unknown, key?: string) => {
      if (active().identity?.role !== 'human') invalid('Human artifact disposition is required.');
      return post(`/artifact-manifests/${id(manifest)}/dispositions`, body.dispositionBody(payload), key);
    },
    recordArtifactCustodyRelease: (manifest: string, payload: unknown, key?: string) =>
      post(`/artifact-manifests/${id(manifest)}/custody-releases`, payload, key),
    releasedArtifactManifest: (manifest: string) => get<{ manifest?: T.Manifest }>(`/artifact-manifests/${id(manifest)}/released`),
    artifactPreview: (manifest: string, artifact: string, maxBytes = 4096) =>
      get<T.ArtifactPreview>(`/artifact-manifests/${id(manifest)}/artifacts/${id(artifact)}/preview?max_bytes=${boundedInteger(maxBytes, 1, 65536, 'Invalid artifact preview byte limit.')}`),
    retrieveReleasedArtifact: (manifest: string, artifact: string) =>
      client.bytes(active(), `/artifact-manifests/${id(manifest)}/artifacts/${id(artifact)}/content`, ARTIFACT_LIMIT, options),
    exportReproductionBundle: (manifest: string, payload: unknown, key?: string) =>
      post<{ id?: string; bundle_digest?: string; bundle?: unknown }>(`/artifact-manifests/${id(manifest)}/reproduction-bundles`, payload, key),
    reproductionBundle: (bundle: string) => get(`/reproduction-bundles/${id(bundle)}`),

    // Research ledger
    studies: (project: string, page?: Page) => get<{ studies?: T.Ledger[] }>(`/projects/${id(project)}/studies?${pageQuery(page)}`),
    study: (study: string) => get<T.Ledger>(`/studies/${id(study)}`),
    studyExport: (study: string) => get<T.Ledger>(`/studies/${id(study)}/export`),
    createStudy: (project: string, payload: unknown, key?: string) => post(`/projects/${id(project)}/studies`, payload, key),
    registerVariant: (study: string, payload: unknown, key?: string) => post(`/studies/${id(study)}/variants`, payload, key),
    recordVariant: (variant: string, payload: unknown, key?: string) => post(`/variants/${id(variant)}/record`, payload, key),
    closeStudy: (study: string, payload: unknown, key?: string) => post(`/studies/${id(study)}/close`, payload, key),
    createSource: (study: string, payload: unknown, key?: string) => post(`/studies/${id(study)}/sources`, payload, key),
    assessSource: (source: string, payload: unknown, key?: string) => post(`/sources/${id(source)}/assess`, payload, key),
    correctSource: (source: string, payload: unknown, key?: string) => post(`/sources/${id(source)}/correct`, payload, key),
    createFinding: (study: string, payload: unknown, key?: string) => post(`/studies/${id(study)}/findings`, payload, key),
    acceptFinding: (finding: string, payload: unknown, key?: string) => post(`/findings/${id(finding)}/accept`, payload, key),
    reaffirmFinding: (finding: string, payload: unknown, key?: string) => post(`/findings/${id(finding)}/reaffirm`, payload, key),
    retractFinding: (finding: string, payload: unknown, key?: string) => post(`/findings/${id(finding)}/retract`, payload, key),
    reviseFinding: (finding: string, payload: unknown, key?: string) => post(`/findings/${id(finding)}/revise`, payload, key),
    programContext: (study: string) => get<T.Ledger>(`/interaction/studies/${id(study)}/program-context`),

    // Conversation and coordinator
    threads: (project: string, page?: Page) => get<{ threads?: T.Thread[] }>(`/interaction/projects/${id(project)}/threads?${interactionPageQuery(page)}`),
    messages: (thread: string, page?: Page) => get<{ messages?: T.Message[] }>(`/interaction/threads/${id(thread)}/messages?${interactionPageQuery(page)}`),
    createThread: (payload: unknown, key?: string) => post<T.Thread>('/interaction/threads', payload, key),
    sendMessage: (payload: unknown, key?: string) => post('/interaction/messages', payload, key),
    harnessSessionBinding: (binding: string) => get(`/interaction/harness-session-bindings/${id(binding)}`),
    enqueueHarnessDelivery: (payload: unknown, key?: string) => post('/interaction/deliveries', payload, key),
    cancelHarnessDelivery: (delivery: string, payload: unknown, key?: string) => post(`/interaction/deliveries/${id(delivery)}/cancel`, payload, key),
    astraConversation: (project: string, page?: Page) =>
      get<{ conversation?: { revision?: number } | null; messages?: T.Message[] }>(`/astra/projects/${id(project)}/conversation?${interactionPageQuery(page)}`),
    astraProposals: (project: string, page?: Page) => get<{ proposals?: T.Ledger[] }>(`/astra/projects/${id(project)}/proposals?${interactionPageQuery(page)}`),
    coordinatorConsumerStatus: (project: string) => get(`/astra/projects/${id(project)}/consumer-status`),
    requestCoordinatorTurn: (project: string, payload: unknown, key?: string) => post(`/astra/projects/${id(project)}/turns`, payload, key),
    explainStatusTurns: (project: string, page?: Page) =>
      get<{ turns?: T.Ledger[] }>(`/astra/projects/${id(project)}/explain-status-turns?${interactionPageQuery(page)}`),
    requestExplainStatusTurn: (project: string, payload: unknown, key?: string) => post(`/astra/projects/${id(project)}/explain-status-turns`, payload, key),
    registerProposalDesign: (proposal: string, payload: unknown, key?: string) => post(`/astra/proposals/${id(proposal)}/register-design`, payload, key),
    labbook: (project: string, after = 0) =>
      get<{ events?: T.Ledger[] }>(`/projects/${id(project)}/labbook?after=${boundedInteger(after, 0, Number.MAX_SAFE_INTEGER, 'Invalid event cursor.')}&limit=200`),

    // Campaigns and approvals
    campaigns: (project: string, page?: Page) => get<{ campaigns?: T.CampaignSummary[] }>(`/projects/${id(project)}/campaigns?${pageQuery(page)}`),
    /** The same read for the module readiness card. Its records are unchecked: the card counts those it cannot recognize. */
    recentCampaigns: (project: string, page?: Page) => get<T.RecentCampaigns>(`/projects/${id(project)}/campaigns?${pageQuery(page)}`),
    campaign: (campaign: string) => get<T.Campaign>(`/campaigns/${id(campaign)}`),
    campaignResultsDigest: (campaign: string) => get<T.ResultsDigest>(`/campaigns/${id(campaign)}/results-digest`),
    campaignWaveDigest: (project: string, label: string, { offset = 0, limit = 64 }: Page = {}) => {
      if (limit > 64) invalid('Invalid page bounds.');
      return get<T.WaveDigest>(`/projects/${id(project)}/campaign-waves/${waveLabel(label)}/results-digest?${pageQuery({ offset, limit })}`);
    },
    campaignLogs: (campaign: string) => get<Rec & { attempts?: T.CampaignAttempt[]; stages?: T.CampaignStage[] }>(`/campaigns/${id(campaign)}/logs`),
    campaignOutputs: (campaign: string) => get<Rec & { outputs?: Rec[] }>(`/campaigns/${id(campaign)}/outputs`),
    approveCampaign: (campaign: string, payload: unknown, key?: string) => post(`/campaigns/${id(campaign)}/approve`, body.campaignApprovalBody(payload), key),
    // There is no separate reject route: rejecting a never-approved campaign is its cancel command.
    rejectCampaign: (campaign: string, payload: unknown, key?: string) => post(`/campaigns/${id(campaign)}/cancel`, body.campaignCancelBody(payload, 'Rejected: '), key),
    cancelCampaign: (campaign: string, payload: unknown, key?: string) => post(`/campaigns/${id(campaign)}/cancel`, body.campaignCancelBody(payload), key),
    approvalDelegations: (project: string, { status = null, ...page }: Page & { status?: string | null } = {}) => {
      if (status !== null) oneOf(status, ['active', 'revoked'], 'Invalid delegation status.');
      return get<{ approval_delegations?: T.Delegation[] }>(`/projects/${id(project)}/approval-delegations?${pageQuery(page)}${status ? `&status=${status}` : ''}`);
    },
    createApprovalDelegation: (project: string, payload: unknown, key?: string) => post(`/projects/${id(project)}/approval-delegations`, body.delegationBody(payload), key),
    revokeApprovalDelegation: (delegation: string, payload: unknown, key?: string) =>
      post(`/approval-delegations/${id(delegation)}/revoke`, body.delegationRevokeBody(payload), key),
    unattendedAuthority: (project: string) => get<T.UnattendedAuthority>(`/projects/${id(project)}/unattended-authority`),
    pendingCampaigns: (delegation: string, page?: Page) =>
      get<{ delegation_id?: string; state?: string; campaigns?: T.PendingCampaign[] }>(`/approval-delegations/${id(delegation)}/pending-campaigns?${pageQuery(page)}`),

    // Owner inbox and involvement levels. A null project lists every project and items of none.
    ownerInbox: <R = Rec>(project: string | null, input?: T.InboxQueryArg) =>
      get<R>(`${project === null ? '' : `/projects/${id(project)}`}/inbox${inboxQuery(input)}`),
    decideInboxItem: (item: string, payload: unknown, key?: string) => post(`/inbox/${inboxItemId(item)}/decide`, body.inboxDecisionBody(payload), key),
    acknowledgeInboxItem: (item: string, key?: string) => post(`/inbox/${inboxItemId(item)}/acknowledge`, {}, key),
    snoozeInboxItem: (item: string, payload: unknown, key?: string) => post(`/inbox/${inboxItemId(item)}/snooze`, body.inboxSnoozeBody(payload), key),
    involvement: <R = Rec>(project: string, input?: T.InvolvementQueryArg) => get<R>(`/projects/${id(project)}/involvement${involvementQuery(input)}`),
    setInvolvement: (project: string, payload: unknown, key?: string) => post(`/projects/${id(project)}/involvement`, body.involvementLevelBody(payload), key),

    // Hosted agents
    hostedAgents: (project: string) => get<{ agents?: T.HostedAgent[] }>(`/projects/${id(project)}/agents`),
    hostedAgent: (project: string, agent: string) => get<T.HostedAgent>(`/projects/${id(project)}/agents/${agentName(agent)}`),
    /** Counts only. `part` is the half of the records whose total and newest change are wanted. */
    agentMemoryCounts: async (project: string, part: T.AgentMemoryPart) =>
      agentMemoryCounts(await get<unknown>(`/projects/${id(project)}/memory-records${agentMemoryQuery(part)}`), project),
    agentContextFacts: async (project: string, page?: Page) =>
      agentContextFacts(await get<unknown>(`/projects/${id(project)}/agent-contexts${agentContextsQuery(page)}`), project, page?.offset ?? 0),
    agentQuestions: (project: string) => get<{ questions?: T.AgentQuestion[] }>(`/projects/${id(project)}/agent-questions`),
    answerAgentQuestion: (project: string, run: string, question: string, payload: unknown, key?: string) =>
      post(`/projects/${id(project)}/agent-runs/${agentRunId(run)}/questions/${agentRunId(question)}/answer`, body.agentAnswerBody(payload), key),
    sayToAgent: (project: string, agent: string, payload: unknown, key?: string) =>
      post(`/projects/${id(project)}/agents/${agentName(agent)}/messages`, body.agentMessageBody(payload), key),
    pauseAgent: (project: string, agent: string, payload: unknown, key?: string) => post(`/projects/${id(project)}/agents/${agentName(agent)}/pause`, body.agentReasonBody(payload), key),
    resumeAgent: (project: string, agent: string, payload: unknown, key?: string) => post(`/projects/${id(project)}/agents/${agentName(agent)}/resume`, body.agentReasonBody(payload), key),
    stopAgent: (project: string, agent: string, payload: unknown, key?: string) => post(`/projects/${id(project)}/agents/${agentName(agent)}/stop`, body.agentReasonBody(payload), key),
    agentLog: (project: string, agent: string, { after = 0, runId = null, limit = 200 }: { after?: number; runId?: string | null; limit?: number } = {}) => {
      boundedInteger(after, 0, Number.MAX_SAFE_INTEGER, 'Invalid log cursor.');
      boundedInteger(limit, 1, 200, 'Invalid page bounds.');
      return get<T.AgentLogPage>(`/projects/${id(project)}/agents/${agentName(agent)}/log?after=${after}&limit=${limit}${runId === null ? '' : `&run_id=${agentRunId(runId)}`}`);
    },

    // MCP connectors: reads, revocations, and the decision on one exact call
    listMcpConnectors: () => get<{ connectors?: T.McpConnector[] }>(mcp('/mcp-connectors')),
    getMcpConnector: (connector: string) => get<T.McpConnector>(mcp(`/mcp-connectors/${id(connector)}`)),
    listMcpConnectorSnapshots: (connector: string) => get<{ snapshots?: T.McpSnapshot[] }>(mcp(`/mcp-connectors/${id(connector)}/snapshots`)),
    listMcpConnections: (filter?: T.McpConnectionFilter) =>
      get<{ connections?: T.McpConnection[]; next_offset?: number | null }>(mcp(`/mcp-connections?${mcpConnectionQuery(filter)}`)),
    revokeMcpConnection: (link: string, payload: unknown, key?: string) =>
      post<T.McpConnectionRevocation>(mcp(`/mcp-connections/${id(link)}/revoke`), body.mcpRevokeBody(payload), key),
    listProjectMcpGrants: (project: string, filter?: T.McpGrantFilter) =>
      get<{ grants?: T.McpGrant[]; next_offset?: number | null }>(mcp(`/projects/${id(project)}/mcp-grants?${mcpGrantQuery(filter)}`)),
    revokeProjectMcpGrant: (project: string, grant: string, payload: unknown, key?: string) =>
      post(mcp(`/projects/${id(project)}/mcp-grants/${id(grant)}/revoke`), body.mcpRevokeBody(payload), key),
    listProjectAgentToolApprovals: (project: string, filter?: T.McpApprovalFilter) =>
      get<{ approvals?: T.McpToolApproval[]; next_offset?: number | null }>(mcp(`/projects/${id(project)}/agent-tool-approvals?${mcpApprovalQuery(filter)}`)),
    decideProjectAgentToolApproval: (project: string, approval: string, payload: unknown, key?: string) =>
      post(mcp(`/projects/${id(project)}/agent-tool-approvals/${id(approval)}/decide`), body.mcpApprovalDecisionBody(payload), key),
    listProjectMcpCalls: (project: string, filter?: T.McpCallFilter) =>
      get<{ calls?: T.McpCall[]; next_offset?: number | null }>(mcp(`/projects/${id(project)}/mcp-calls?${mcpCallQuery(filter)}`)),

    // Administration: reads only (decision D3)
    adminWorkspace: (project: string, page?: Page) =>
      get<Rec & { records?: Rec[]; next_offset?: number | null }>(`/admin/projects/${id(project)}/records?${interactionPageQuery(page)}`),
    adminAudit: (project: string, after = 0) =>
      get<{ events?: Rec[] }>(`/admin/projects/${id(project)}/audit?after=${boundedInteger(after, 0, Number.MAX_SAFE_INTEGER, 'Invalid audit cursor.')}&limit=100`),
    listModules: () => get<{ modules?: T.ResearchModule[]; pending_proposals?: Rec[] }>('/modules'),
    moduleStatus: (module: string) => get<T.ResearchModule>(`/modules/${moduleId(module)}`),
    listModuleProposals: (status?: string | null) =>
      get(`/modules/proposals${query({ status: status == null ? undefined : oneOf(status, ['proposed', 'approved', 'rejected'], 'Invalid module proposal status.') })}`),
    listExperimentDefinitions: (kind?: string | null) =>
      get<{ experiments?: Rec[] }>(`/experiment-definitions${query({ kind: kind == null ? undefined : oneOf(kind, ['plan', 'gate'], 'Invalid experiment kind.') })}`),
    experimentDefinition: (experiment: string) => get(`/experiment-definitions/${experimentDefinitionId(experiment)}`),

    // Trading plugin: verified GET routes only
    trading: {
      // Overview, preview and inspection. Research and paper only.
      summary: () => get('/trading/summary'),
      riskRegime: () => get('/trading/diagnostics/risk-regime'),
      promotionReadiness: () => get('/trading/diagnostics/promotion-readiness'),
      paperActivity: () => get('/trading/diagnostics/paper-activity'),
      riskLimits: () => get('/trading/diagnostics/risk-limits'),
      policyHistory: () => get('/trading/diagnostics/policy-history'),
      exposure: () => get('/trading/diagnostics/exposure'),
      orderHealth: () => get('/trading/diagnostics/order-health'),
      performance: () => get('/trading/diagnostics/performance'),
      contestants: () => get('/trading/diagnostics/contestants'),
      preview: ({ scenario: name, ...page }: Page & { scenario?: string } = {}) => {
        const chosen = given(name, scenario);
        return get(`/trading/preview?${chosen === undefined ? '' : `scenario=${chosen}&`}${tradingPageQuery(page)}`);
      },
      diagnosticsPrereg: (page?: Page) => get(`/trading/inspect/diagnostics/prereg?${tradingPageQuery(page)}`),
      diagnosticsTimingIc: (page?: Page) => get(`/trading/inspect/diagnostics/timing-ic?${tradingPageQuery(page)}`),
      diagnosticsPersistence: (page?: Page) => get(`/trading/inspect/diagnostics/persistence?${tradingPageQuery(page)}`),
      evaluation: (page?: Page) => get(`/trading/inspect/evaluation?${tradingPageQuery(page)}`),
      stress: (page?: Page) => get(`/trading/inspect/stress?${tradingPageQuery(page)}`),
      parity: (page?: Page) => get(`/trading/inspect/parity?${tradingPageQuery(page)}`),
      shiftbench: (page?: Page) => get(`/trading/inspect/shiftbench?${tradingPageQuery(page)}`),
      tournamentSeasons: (page?: Page) => get(`/trading/inspect/tournament/seasons?${tradingPageQuery(page)}`),
      tournamentRankings: (season: string, page?: Page) =>
        get(`/trading/inspect/tournament/seasons/${seasonId(season)}?${tradingPageQuery(page)}`),
      // Trading data
      status: () => get('/trading/data/secmaster/status'),
      audit: (asOf?: string) => get(`/trading/data/secmaster/audit${query({ as_of: given(asOf, instant) })}`),
      review: (asOf?: string) => get(`/trading/data/secmaster/review${query({ as_of: given(asOf, instant) })}`),
      policies: () => get('/trading/data/secmaster/policies'),
      proposals: (kind?: string | null) =>
        get(`/trading/data/secmaster/proposals${query({ kind: kind == null ? undefined : oneOf(kind, ['build', 'resolution', 'policy'], 'Invalid proposal kind.') })}`),
      proposal: (proposal: string) => get(`/trading/data/secmaster/proposals/${secProposalId(proposal)}`),
      universe: (on: string, asOf?: string) => get(`/trading/data/secmaster/universe${query({ on: day(on), as_of: given(asOf, instant) })}`),
      resolve: (symbol: string, on: string, asOf?: string) =>
        get(`/trading/data/secmaster/resolve${query({ ticker: ticker(symbol), on: day(on), as_of: given(asOf, instant) })}`),
      security: (security: string, asOf?: string) => get(`/trading/data/secmaster/securities/${securityId(security)}${query({ as_of: given(asOf, instant) })}`),
      finalReturn: (security: string, args: { asOf?: string; policyRef?: string; acceptAssumed?: boolean; planPinDigest?: string } = {}) =>
        get(`/trading/data/secmaster/securities/${securityId(security)}/final-return${query({ as_of: given(args.asOf, instant),
          policy_ref: given(args.policyRef, policyRef),
          accept_assumed: args.acceptAssumed === undefined ? undefined : String(args.acceptAssumed),
          plan_pin_digest: given(args.planPinDigest, pinDigest) })}`),
      // Hashes the whole archive on the server, so it is manual and has a long timeout.
      archiveStatus: () => get('/trading/data/historicaldata/archive-status', { timeoutMs: 120000 }),
    },
  };
}
export type Api = ReturnType<typeof createApi>;

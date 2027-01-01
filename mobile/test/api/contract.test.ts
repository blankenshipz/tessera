import { describe, expect, it } from 'vitest';
import { ControlClient } from '../../src/api/client';
import { createApi, type Api } from '../../src/api/endpoints';
import { desktop, hasDesktop } from '../desktop';
import { digest, makeToken, ORIGIN, response } from '../fakes';

type Sent = { method: string; path: string; body: unknown; headers: Record<string, string> };
const HEX32 = '0123456789abcdef'.repeat(2); const D = digest(); const RUN = 'run.1:a';
const REASON = { reason: ' why ' }; const B = { any: ['body', 1] };
const APPROVAL = { expected_revision: 2, expected_spec_digest: D }; const STOP = { expected_revision: 2, reason: ' stop ' };
const DELEGATION = { terms: { budget_ceiling_cents: 500, per_run_cap_cents: 100, allowed_providers: ['p1', 'p2'], max_approvals: 3, program_id: ' prog ' }, expires_at: '2030-01-08T00:00:00.000Z' };
const DISPOSITION = { expected_manifest_digest: D, expected_revision: 0, disposition: 'retain_quarantined', rationale: 'kept' };
const DECIDE = { decision: 'approve', expected_args_sha256: D };
const PAGE = { offset: 100, limit: 50 }; const Q = 'offset=0&limit=100'; const P = 'offset=100&limit=50';

const ITEM = 'campaign_approval:c1'; const ITEM_PATH = '/inbox/campaign_approval%3Ac1';
/** Longer than the cursors the control plane issues, with the padding that must be escaped. */
const CURSOR = `${'eyJrIjoi_-'.repeat(60)}==`; const CURSOR_Q = `cursor=${'eyJrIjoi_-'.repeat(60)}%3D%3D`;
const DECISION = { action: 'approve', subject_digest: D, expected_revision: 3 }; const LEVEL = { level: 'escalation', reason: ' why ', scope_kind: 'project', expected_revision: 0 };

/** method, arguments without the key, expected request line, expected body when it is rebuilt. */
type Row = [name: string, args: unknown[], line: string, body?: unknown];
const READS: Row[] = [
  ['recovery', [], '/recovery'], ['operatorHealth', [], '/operator/health'],
  ['projects', [], `/projects?${Q}`], ['projects', [PAGE], `/projects?${P}`], ['tasks', ['p1', PAGE], `/projects/p1/tasks?${P}`], ['revisions', ['t1'], `/tasks/t1/revisions?${Q}`],
  ['taskPlan', ['t1', D], `/tasks/t1/plans/${D}`], ['autonomySessions', ['t1'], '/tasks/t1/autonomy-sessions'], ['remoteExecutions', ['t1'], '/tasks/t1/remote-executions'],
  ['remoteExecution', ['r1'], '/remote-executions/r1'], ['decisions', ['p1', PAGE], `/interaction/projects/p1/decisions?${P}&status=pending`],
  ['workers', ['p1'], `/projects/p1/workers?${Q}`], ['remoteWorkflows', ['p1'], `/projects/p1/remote-workflows?${Q}`], ['remoteWorkflow', [HEX32], `/remote-workflows/${HEX32}`],
  ['executionGrant', ['g1'], '/execution-grants/g1'], ['recoveryReconciliations', ['g1'], '/execution-grants/g1/recovery-reconciliations'],
  ['experiments', ['p1', PAGE], `/projects/p1/experiments?${P}`], ['experiment', ['e1'], '/experiments/e1'], ['experimentExport', ['e1'], '/experiments/e1/export'],
  ['artifacts', ['p1'], `/projects/p1/artifacts?${Q}`], ['artifactManifests', ['p1'], `/projects/p1/artifact-manifests?${Q}`], ['artifactDispositions', ['m1', PAGE], `/artifact-manifests/m1/dispositions?${P}`],
  ['releasedArtifactManifest', ['m1'], '/artifact-manifests/m1/released'], ['artifactPreview', ['m1', 'a1'], '/artifact-manifests/m1/artifacts/a1/preview?max_bytes=4096'],
  ['artifactPreview', ['m1', 'a1', 65536], '/artifact-manifests/m1/artifacts/a1/preview?max_bytes=65536'], ['retrieveReleasedArtifact', ['m1', 'a1'], '/artifact-manifests/m1/artifacts/a1/content'],
  ['reproductionBundle', ['b1'], '/reproduction-bundles/b1'],
  ['studies', ['p1'], `/projects/p1/studies?${Q}`], ['study', ['s1'], '/studies/s1'], ['studyExport', ['s1'], '/studies/s1/export'], ['programContext', ['s1'], '/interaction/studies/s1/program-context'],
  ['threads', ['p1'], `/interaction/projects/p1/threads?${Q}`], ['messages', ['h1', PAGE], `/interaction/threads/h1/messages?${P}`], ['harnessSessionBinding', ['b1'], '/interaction/harness-session-bindings/b1'],
  ['astraConversation', ['p1'], `/astra/projects/p1/conversation?${Q}`], ['astraProposals', ['p1'], `/astra/projects/p1/proposals?${Q}`], ['coordinatorConsumerStatus', ['p1'], '/astra/projects/p1/consumer-status'],
  ['explainStatusTurns', ['p1'], `/astra/projects/p1/explain-status-turns?${Q}`], ['labbook', ['p1'], '/projects/p1/labbook?after=0&limit=200'], ['labbook', ['p1', 7], '/projects/p1/labbook?after=7&limit=200'],
  ['recentCampaigns', ['p1'], `/projects/p1/campaigns?${Q}`], ['recentCampaigns', ['p1', { offset: 0, limit: 50 }], '/projects/p1/campaigns?offset=0&limit=50'],
  ['campaigns', ['p1', PAGE], `/projects/p1/campaigns?${P}`], ['campaign', ['c1'], '/campaigns/c1'], ['campaignResultsDigest', ['c1'], '/campaigns/c1/results-digest'],
  ['campaignWaveDigest', ['p1', 'wave.1'], '/projects/p1/campaign-waves/wave.1/results-digest?offset=0&limit=64'], ['campaignWaveDigest', ['p1', 'w', { offset: 64, limit: 64 }], '/projects/p1/campaign-waves/w/results-digest?offset=64&limit=64'],
  ['campaignLogs', ['c1'], '/campaigns/c1/logs'], ['campaignOutputs', ['c1'], '/campaigns/c1/outputs'],
  ['approvalDelegations', ['p1'], `/projects/p1/approval-delegations?${Q}`], ['approvalDelegations', ['p1', { ...PAGE, status: 'active' }], `/projects/p1/approval-delegations?${P}&status=active`],
  ['unattendedAuthority', ['p1'], '/projects/p1/unattended-authority'], ['pendingCampaigns', ['d1', PAGE], `/approval-delegations/d1/pending-campaigns?${P}`],
  ['ownerInbox', [null], '/inbox?include_snoozed=false&limit=50'], ['ownerInbox', ['p1', { limit: 1 }], '/projects/p1/inbox?include_snoozed=false&limit=1'],
  ['ownerInbox', [null, { kind: null, includeSnoozed: false, cursor: null, limit: 50 }], '/inbox?include_snoozed=false&limit=50'],
  ['ownerInbox', ['p1', { kind: 'gate_decision', includeSnoozed: true, cursor: CURSOR, limit: 200 }], `/projects/p1/inbox?kind=gate_decision&include_snoozed=true&${CURSOR_Q}&limit=200`],
  ['involvement', ['p1'], '/projects/p1/involvement'], ['involvement', ['p1', { campaignId: 'c1', agent: null }], '/projects/p1/involvement?campaign_id=c1'], ['involvement', ['p1', { campaignId: null, agent: 'scout' }], '/projects/p1/involvement?agent=scout'],
  ['hostedAgents', ['p1'], '/projects/p1/agents'], ['hostedAgent', ['p1', 'scout'], '/projects/p1/agents/scout'], ['agentQuestions', ['p1'], '/projects/p1/agent-questions'],
  ['agentMemoryCounts', ['p1', 'pinned'], '/projects/p1/memory-records?pinned=true&limit=1'], ['agentMemoryCounts', ['p1', 'unpinned'], '/projects/p1/memory-records?pinned=false&limit=1'],
  ['agentMemoryCounts', ['p1', 'archived'], `/projects/p1/memory-records?status=archived&limit=1&offset=${Number.MAX_SAFE_INTEGER}`],
  ['agentContextFacts', ['p1'], '/projects/p1/agent-contexts?offset=0&limit=40'], ['agentContextFacts', ['p1', { offset: 80, limit: 40 }], '/projects/p1/agent-contexts?offset=80&limit=40'],
  ['agentLog', ['p1', 'scout'], '/projects/p1/agents/scout/log?after=0&limit=200'], ['agentLog', ['p1', 'scout', { after: 9, runId: RUN, limit: 5 }], '/projects/p1/agents/scout/log?after=9&limit=5&run_id=run.1%3Aa'],
  ['adminWorkspace', ['p1'], `/admin/projects/p1/records?${Q}`], ['adminAudit', ['p1', 3], '/admin/projects/p1/audit?after=3&limit=100'], ['listModules', [], '/modules'], ['moduleStatus', ['tessera.trading'], '/modules/tessera.trading'],
  ['listProjectModules', ['p1'], '/projects/p1/modules'], ['listModuleProposals', [], '/modules/proposals'], ['listModuleProposals', ['proposed'], '/modules/proposals?status=proposed'], ['listExperimentDefinitions', [], '/experiment-definitions'],
  ['listExperimentDefinitions', ['gate'], '/experiment-definitions?kind=gate'], ['experimentDefinition', [`rexp_${HEX32}`], `/experiment-definitions/rexp_${HEX32}`],
  ['listMcpConnectors', [], '/mcp-connectors'], ['getMcpConnector', ['conn_1'], '/mcp-connectors/conn_1'], ['listMcpConnectorSnapshots', ['conn_1'], '/mcp-connectors/conn_1/snapshots'],
  ['listMcpConnections', [], `/mcp-connections?${Q}`], ['listMcpConnections', [{ ...PAGE, connectorId: 'conn_1' }], `/mcp-connections?${P}&connector_id=conn_1`],
  ['listProjectMcpGrants', ['p1'], `/projects/p1/mcp-grants?${Q}`], ['listProjectMcpGrants', ['p1', { ...PAGE, connectionId: 'link_1', status: 'active' }], `/projects/p1/mcp-grants?${P}&connection_id=link_1&status=active`],
  ['listProjectAgentToolApprovals', ['p1'], `/projects/p1/agent-tool-approvals?${Q}&status=pending`], ['listProjectAgentToolApprovals', ['p1', { ...PAGE, status: 'consumed' }], `/projects/p1/agent-tool-approvals?${P}&status=consumed`],
  ['listProjectMcpCalls', ['p1'], `/projects/p1/mcp-calls?${Q}`],
  ['listProjectMcpCalls', ['p1', { ...PAGE, agentId: 'agent_1', personId: 'human_1', connectorId: 'conn_1', outcome: 'refused' }], `/projects/p1/mcp-calls?${P}&agent_id=agent_1&person_id=human_1&connector_id=conn_1&outcome=refused`],
];
/** The only commands exempt from the forbidden segments, as whole request lines. tests/test_mcp_contract.py compares them. */
const PROJECT_MODULE_COMMANDS = ['/projects/p1/modules/tessera.trading/activate', 'DELETE /projects/p1/modules/tessera.trading'];
const COMMANDS: Row[] = [
  ['createProject', [{ name: 'A', modules: ['tessera.trading'], involvement_level: 'hands_on' }], '/projects'],
  ['activateProjectModule', ['p1', 'tessera.trading', { config: { mode: 'data_only' } }], '/projects/p1/modules/tessera.trading/activate'], ['activateProjectModule', ['p1', 'tessera.trading', null], '/projects/p1/modules/tessera.trading/activate', {}],
  ['deactivateProjectModule', ['p1', 'tessera.trading'], 'DELETE /projects/p1/modules/tessera.trading', {}],
  ['createProject', [B], '/projects'], ['createTask', ['p1', B], '/projects/p1/tasks'], ['reviseTaskPlan', ['t1', B], 'PUT /tasks/t1/plan'], ['approve', ['t1', B], '/tasks/t1/approve'],
  ['remoteExecutionCommand', ['r1', B], '/remote-executions/r1/commands'], ['resolveDecision', [B], '/interaction/decisions/resolve'], ['createDecision', [B], '/interaction/decisions'],
  ['revokeExecutionGrant', ['g1', B], '/execution-grants/g1/revoke'], ['reconcileLostWorkerOperation', ['g1', B], '/execution-grants/g1/recovery-reconciliations'],
  ['createExperiment', ['p1', B], '/projects/p1/experiments'], ['reviseExperiment', ['e1', B], '/experiments/e1/designs'], ['admitExperimentAttempt', ['v1', B], '/experiment-variants/v1/admitted-attempts'],
  ['dispatchAdmittedAttempt', ['a1', B], '/experiment-admitted-attempts/a1/dispatch'], ['resolveAdmittedAttempt', ['a1', B], '/experiment-admitted-attempts/a1/resolve'], ['linkAttemptArtifacts', ['a1', B], '/experiment-attempts/a1/artifacts'],
  ['recordMeasurement', ['a1', B], '/experiment-attempts/a1/measurements'], ['createConclusion', ['e1', B], '/experiments/e1/conclusions'], ['updateConclusion', ['c1', B], 'PUT /conclusions/c1'],
  ['reviewConclusion', ['c1', B], '/conclusions/c1/review'], ['amendConclusion', ['c1', B], '/conclusions/c1/amendments'],
  ['recordArtifactDisposition', ['m1', DISPOSITION], '/artifact-manifests/m1/dispositions'], ['recordArtifactCustodyRelease', ['m1', B], '/artifact-manifests/m1/custody-releases'], ['exportReproductionBundle', ['m1', B], '/artifact-manifests/m1/reproduction-bundles'],
  ['createStudy', ['p1', B], '/projects/p1/studies'], ['registerVariant', ['s1', B], '/studies/s1/variants'], ['recordVariant', ['v1', B], '/variants/v1/record'], ['closeStudy', ['s1', B], '/studies/s1/close'],
  ['createSource', ['s1', B], '/studies/s1/sources'], ['assessSource', ['o1', B], '/sources/o1/assess'], ['correctSource', ['o1', B], '/sources/o1/correct'], ['createFinding', ['s1', B], '/studies/s1/findings'],
  ['acceptFinding', ['f1', B], '/findings/f1/accept'], ['reaffirmFinding', ['f1', B], '/findings/f1/reaffirm'], ['retractFinding', ['f1', B], '/findings/f1/retract'], ['reviseFinding', ['f1', B], '/findings/f1/revise'],
  ['createThread', [B], '/interaction/threads'], ['sendMessage', [B], '/interaction/messages'], ['enqueueHarnessDelivery', [B], '/interaction/deliveries'], ['cancelHarnessDelivery', ['d1', B], '/interaction/deliveries/d1/cancel'],
  ['requestCoordinatorTurn', ['p1', B], '/astra/projects/p1/turns'], ['requestExplainStatusTurn', ['p1', B], '/astra/projects/p1/explain-status-turns'], ['registerProposalDesign', ['r1', B], '/astra/proposals/r1/register-design'],
  ['approveCampaign', ['c1', APPROVAL], '/campaigns/c1/approve'], ['approveCampaign', ['c1', { ...APPROVAL, no_review_delegation: true }], '/campaigns/c1/approve'], ['approveCampaign', ['c1', { ...APPROVAL, review_delegation_id: 'd1' }], '/campaigns/c1/approve'],
  ['rejectCampaign', ['c1', STOP], '/campaigns/c1/cancel', { expected_revision: 2, reason: 'Rejected: stop' }], ['cancelCampaign', ['c1', STOP], '/campaigns/c1/cancel', { expected_revision: 2, reason: 'stop' }],
  ['createApprovalDelegation', ['p1', DELEGATION], '/projects/p1/approval-delegations', { ...DELEGATION, terms: { ...DELEGATION.terms, program_id: 'prog' } }],
  ['revokeApprovalDelegation', ['d1', { expected_revision: 4 }], '/approval-delegations/d1/revoke'],
  ['decideInboxItem', [ITEM, DECISION], `${ITEM_PATH}/decide`], ['decideInboxItem', [ITEM, { ...DECISION, action: 'steer', message: ' go ', agent: 'scout' }], `${ITEM_PATH}/decide`, { ...DECISION, action: 'steer', message: 'go', agent: 'scout' }],
  ['acknowledgeInboxItem', [ITEM], `${ITEM_PATH}/acknowledge`, {}], ['snoozeInboxItem', [ITEM, { snoozed_until: '2030-01-08T00:00:00.000Z' }], `${ITEM_PATH}/snooze`],
  ['setInvolvement', ['p1', LEVEL], '/projects/p1/involvement', { ...LEVEL, reason: 'why' }], ['setInvolvement', ['p1', { ...LEVEL, scope_kind: 'agent', scope_id: 'scout', expected_revision: 2 }], '/projects/p1/involvement', { ...LEVEL, reason: 'why', scope_kind: 'agent', scope_id: 'scout', expected_revision: 2 }],
  ['answerAgentQuestion', ['p1', RUN, 'q.1', { answer: ' yes ' }], '/projects/p1/agent-runs/run.1%3Aa/questions/q.1/answer', { answer: 'yes' }], ['sayToAgent', ['p1', 'scout', { text: ' hi ' }], '/projects/p1/agents/scout/messages', { text: 'hi' }],
  ['pauseAgent', ['p1', 'scout', REASON], '/projects/p1/agents/scout/pause', { reason: 'why' }], ['resumeAgent', ['p1', 'scout', REASON], '/projects/p1/agents/scout/resume', { reason: 'why' }], ['stopAgent', ['p1', 'scout', REASON], '/projects/p1/agents/scout/stop', { reason: 'why' }],
  ['revokeMcpConnection', ['link_1', REASON], '/mcp-connections/link_1/revoke', { reason: 'why' }], ['revokeProjectMcpGrant', ['p1', 'grant_1', REASON], '/projects/p1/mcp-grants/grant_1/revoke', { reason: 'why' }],
  ['decideProjectAgentToolApproval', ['p1', 'appr_1', DECIDE], '/projects/p1/agent-tool-approvals/appr_1/decide'],
  ['decideProjectAgentToolApproval', ['p1', 'appr_1', { ...DECIDE, decision: 'deny', reason: ' no ' }], '/projects/p1/agent-tool-approvals/appr_1/decide', { ...DECIDE, decision: 'deny', reason: 'no' }],
];
const SM = `sm_${'0123456789abcdef'}`; const DATA = '/trading/data/secmaster'; const AT = '2026-01-02T03:04:05Z'; const AT_Q = 'as_of=2026-01-02T03%3A04%3A05Z';
const TQ = 'offset=0&limit=50';
const TRADING: Row[] = [
  ['summary', [], '/trading/summary'], ['riskRegime', [], '/trading/diagnostics/risk-regime'], ['promotionReadiness', [], '/trading/diagnostics/promotion-readiness'], ['paperActivity', [], '/trading/diagnostics/paper-activity'], ['riskLimits', [], '/trading/diagnostics/risk-limits'], ['policyHistory', [], '/trading/diagnostics/policy-history'], ['exposure', [], '/trading/diagnostics/exposure'], ['orderHealth', [], '/trading/diagnostics/order-health'], ['performance', [], '/trading/diagnostics/performance'], ['contestants', [], '/trading/diagnostics/contestants'], ['preview', [], `/trading/preview?${TQ}`], ['preview', [{ scenario: 'tight_limits', ...PAGE }], `/trading/preview?scenario=tight_limits&${P}`],
  ['diagnosticsPrereg', [], `/trading/inspect/diagnostics/prereg?${TQ}`], ['diagnosticsPrereg', [PAGE], `/trading/inspect/diagnostics/prereg?${P}`],
  ['diagnosticsTimingIc', [], `/trading/inspect/diagnostics/timing-ic?${TQ}`], ['diagnosticsTimingIc', [PAGE], `/trading/inspect/diagnostics/timing-ic?${P}`],
  ['diagnosticsPersistence', [], `/trading/inspect/diagnostics/persistence?${TQ}`], ['diagnosticsPersistence', [PAGE], `/trading/inspect/diagnostics/persistence?${P}`],
  ['evaluation', [], `/trading/inspect/evaluation?${TQ}`], ['evaluation', [PAGE], `/trading/inspect/evaluation?${P}`],
  ['stress', [], `/trading/inspect/stress?${TQ}`], ['stress', [PAGE], `/trading/inspect/stress?${P}`],
  ['parity', [], `/trading/inspect/parity?${TQ}`], ['parity', [PAGE], `/trading/inspect/parity?${P}`],
  ['shiftbench', [], `/trading/inspect/shiftbench?${TQ}`], ['shiftbench', [PAGE], `/trading/inspect/shiftbench?${P}`],
  ['tournamentSeasons', [], `/trading/inspect/tournament/seasons?${TQ}`], ['tournamentSeasons', [PAGE], `/trading/inspect/tournament/seasons?${P}`],
  ['tournamentRankings', ['season-1'], `/trading/inspect/tournament/seasons/season-1?${TQ}`], ['tournamentRankings', ['2026_q1', PAGE], `/trading/inspect/tournament/seasons/2026_q1?${P}`],
  ['status', [], `${DATA}/status`], ['audit', [], `${DATA}/audit`], ['audit', [AT], `${DATA}/audit?${AT_Q}`], ['review', [AT], `${DATA}/review?${AT_Q}`], ['policies', [], `${DATA}/policies`],
  ['proposals', [], `${DATA}/proposals`], ['proposals', ['policy'], `${DATA}/proposals?kind=policy`], ['proposal', [`smp_${HEX32}`], `${DATA}/proposals/smp_${HEX32}`],
  ['universe', ['2026-01-02'], `${DATA}/universe?on=2026-01-02`], ['resolve', ['BRK.B', '2026-01-02', AT], `${DATA}/resolve?ticker=BRK.B&on=2026-01-02&${AT_Q}`], ['security', [SM], `${DATA}/securities/${SM}`],
  ['finalReturn', [SM], `${DATA}/securities/${SM}/final-return`],
  ['finalReturn', [SM, { asOf: AT, policyRef: `base@${D}`, acceptAssumed: false, planPinDigest: D }], `${DATA}/securities/${SM}/final-return?${AT_Q}&policy_ref=base%40${D}&accept_assumed=false&plan_pin_digest=${D}`],
  ['archiveStatus', [], '/trading/data/historicaldata/archive-status'],
];

/** Desktop Trading reads and their names under `api.trading`. */
const TRADING_READS: Record<string, string> = {
  tradingSummary: 'summary', tradingRiskRegime: 'riskRegime', tradingPromotionReadiness: 'promotionReadiness', tradingPaperActivity: 'paperActivity', tradingRiskLimits: 'riskLimits', tradingPolicyHistory: 'policyHistory', tradingExposure: 'exposure', tradingExecutionHealth: 'orderHealth', tradingPerformance: 'performance', tradingContestants: 'contestants', tradingPreview: 'preview', tradingInspectDiagnosticsPrereg: 'diagnosticsPrereg',
  tradingInspectDiagnosticsTimingIc: 'diagnosticsTimingIc', tradingInspectDiagnosticsPersistence: 'diagnosticsPersistence', tradingInspectEvaluation: 'evaluation',
  tradingInspectStress: 'stress', tradingInspectParity: 'parity', tradingInspectShiftbench: 'shiftbench',
  tradingInspectTournamentSeasons: 'tournamentSeasons', tradingInspectTournamentRankings: 'tournamentRankings', tradingSecmasterStatus: 'status',
  tradingSecmasterAudit: 'audit', tradingSecmasterReview: 'review', tradingSecmasterPolicies: 'policies',
  tradingSecmasterProposals: 'proposals', tradingSecmasterProposal: 'proposal', tradingSecmasterUniverse: 'universe',
  tradingSecmasterResolve: 'resolve', tradingSecmasterSecurity: 'security', tradingSecmasterFinalReturn: 'finalReturn',
  tradingArchiveStatus: 'archiveStatus',
};
/** Desktop methods with no mobile counterpart, each with its reason. */
const DESKTOP_ONLY: Record<string, string> = {
  connect: 'session layer', disconnect: 'session layer', status: 'session layer', captureOperationContext: 'session layer', assertActive: 'session layer', commandId: 'command ledger',
  campaignModule: 'the same read as campaign, cut down for the desktop bridge; the phone has no bridge and reads campaign',
  prepareControlIssuance: 'would create a bearer token on the phone', protectedSecret: 'needs the native keychain helper on the control host', cancelProtectedSecrets: 'needs the native keychain helper on the control host',
  adminCreate: 'D3: read-only administration', adminCommand: 'D3: read-only administration', proposeModuleEnable: 'D3', proposeModuleConfigure: 'D3', proposeModuleDisable: 'D3',
  approveModuleProposal: 'D3', rejectModuleProposal: 'D3', lockExperimentVersion: 'D3', rejectExperimentVersion: 'D3',
  tradingRunBuild: 'Trading is read-only on the phone', tradingApprovePolicy: 'Trading is read-only on the phone', tradingResolveReviewItem: 'Trading is read-only on the phone',
  tradingApproveResolution: 'Trading is read-only on the phone', tradingRejectProposal: 'Trading is read-only on the phone',
  createMcpConnector: 'MCP v1: registering a connector is accepted only from the desktop app or owner CLI', admitMcpConnector: 'MCP v1: admission makes a third-party server usable',
  revokeMcpConnector: 'MCP v1: permanent for the whole organization; the phone revokes single connections and grants', testMcpConnector: 'MCP v1: contacts the third-party server as part of connector setup',
  reviewMcpConnectorSnapshot: 'MCP v1: drift review needs the full field-level comparison', updateMcpConnectorToolPolicy: 'MCP v1: can loosen effect classes and approval rules',
  takeMcpSignIn: 'main process only: hands the started sign-in to the desktop window', startMcpOAuth: 'MCP v1: no sign-in starts on the phone, which opens no links', confirmMcpOAuthFlow: 'MCP v1: completes a sign-in that cannot start on the phone',
  createMcpConnection: 'MCP v1: a connection is registered only from the desktop app, Remote Web or owner CLI', confirmMcpConnection: 'MCP v1: confirmation makes a connection usable',
  createProjectMcpGrant: 'MCP v1: gives an agent new authority',
};
const KEY = 'fixed-key'; const token = makeToken(); const identity = { principal_id: 'o1', org_id: 'org1', role: 'human', kind: 'local_owner' };

/** The two reads that reduce their reply refuse an empty one. */
const facts = (url: string): unknown => (url.includes('/memory-records') ? { total: 0, quota: { active_records: 0, by_kind: {} }, records: [] } : url.includes('/agent-contexts') ? { contexts: [] } : {});
function recorder(answer: (url: string) => unknown = facts) {
  const sent: Sent[] = [];
  const fetchImpl = async (url: string, init: { method: string; headers: Record<string, string>; body?: string }) => {
    expect(url.startsWith(`${ORIGIN}/`)).toBe(true);
    sent.push({ method: init.method, path: url.slice(ORIGIN.length), headers: init.headers, body: init.body === undefined ? undefined : JSON.parse(init.body) });
    return response({ json: url.endsWith('/me') ? identity : answer(url), stream: true });
  };
  return { sent, fetchImpl };
}
function mobile(role = 'human', kind = 'local_owner', answer = facts) {
  const { sent, fetchImpl } = recorder(answer);
  const client = new ControlClient({ fetchImpl, newCommandId: () => 'generated', setTimer: () => 0, clearTimer: () => {} }, { isCurrent: () => true, onUnauthorized: () => {}, onHealth: () => {} });
  const connection = { profileId: 'p', origin: ORIGIN, token, generation: 1, identity: { ...identity, role, kind } };
  return { sent, api: createApi(client, () => connection) };
}
type Functions = Record<string, (...args: unknown[]) => Promise<unknown>>;
const call = async (target: unknown, name: string, args: unknown[]) => (target as Functions)[name]!(...args);

describe('requests of every API function', () => {
  it.each(READS)('GET %s %j', async (name, args, line) => {
    const { api, sent } = mobile(); await call(api, name, args);
    expect(sent).toHaveLength(1); expect(sent[0]).toMatchObject({ method: 'GET', path: line, body: undefined });
  });
  it.each(COMMANDS)('command %s %j', async (name, args, line, body) => {
    const { api, sent } = mobile(); await call(api, name, [...args, KEY]);
    const [method, path] = /^(PUT|DELETE) /.test(line) ? line.split(' ') : ['POST', line];
    expect(sent).toHaveLength(1); expect(sent[0]).toMatchObject({ method, path }); expect(sent[0]!.body).toEqual(body ?? args.at(-1));
    expect(sent[0]!.headers['Idempotency-Key']).toBe(KEY);
  });
  it.each(TRADING)('GET trading.%s %j', async (name, args, line) => {
    const { api, sent } = mobile(); await call(api.trading, name, args);
    expect(sent).toHaveLength(1); expect(sent[0]).toMatchObject({ method: 'GET', path: line, body: undefined });
  });
  it('covers every function', () => {
    const { api } = mobile();
    expect(new Set([...READS, ...COMMANDS].map(([name]) => name))).toEqual(new Set(Object.keys(api).filter(name => name !== 'trading')));
    expect(new Set(TRADING.map(([name]) => name))).toEqual(new Set(Object.keys(api.trading)));
  });
  it('reaches no credential, enrollment, administration-decision or Trading write route', () => {
    for (const [, , line] of COMMANDS) if (!PROJECT_MODULE_COMMANDS.includes(line)) expect(line).not.toMatch(/\/(credentials|enrollment|admin|modules|experiment-definitions|trading)(\/|$)/);
    for (const [, , line] of READS) expect(line).not.toMatch(/\/(credentials|enrollment)(\/|$)/);
  });
  it('changes modules only by activating or deactivating one for a project', () => {
    const lines = COMMANDS.map(([, , line]) => line).filter(line => /\/modules(\/|$)/.test(line));
    expect([...new Set(lines)]).toEqual(PROJECT_MODULE_COMMANDS);
  });
  it('changes MCP state only by revoking a connection or grant, or deciding one call', () => {
    const lines = COMMANDS.map(([, , line]) => line).filter(line => /mcp|agent-tool-approvals/.test(line));
    expect([...new Set(lines)]).toEqual(['/mcp-connections/link_1/revoke', '/projects/p1/mcp-grants/grant_1/revoke', '/projects/p1/agent-tool-approvals/appr_1/decide']);
  });
});

describe.skipIf(!hasDesktop)('parity with desktop/connection.mjs', () => {
  const load = async (answer = facts) => {
    const { ControlConnection } = await desktop('connection.mjs'); const { sent, fetchImpl } = recorder(answer);
    const connection = new ControlConnection(fetchImpl);
    await connection.connect({ id: 'p', name: 'Lab', endpoint: ORIGIN, token });
    sent.length = 0;
    return { ControlConnection, connection, sent };
  };
  const own = (methods: Record<string, unknown>, rows: Row[]) => rows.filter(([name]) => name in methods);
  /** The desktop has no method for these two reads, so only the literal table covers them. */
  const MOBILE_ONLY = ['campaignLogs', 'campaignOutputs'];

  it('sends the same method, address, body and header names', async () => {
    const { ControlConnection, connection, sent } = await load(); let compared = 0;
    const rows: [Row, boolean][] = [...own(ControlConnection.prototype, READS).map((row): [Row, boolean] => [row, false]), ...own(ControlConnection.prototype, COMMANDS).map((row): [Row, boolean] => [row, true])];
    for (const [[name, args], command] of rows) {
      const phone = mobile(); const all = command ? [...args, KEY] : args; sent.length = 0;
      await call(phone.api, name, all); await call(connection, name, all);
      const [left, right] = [phone.sent[0]!, sent[0]!];
      expect({ method: left.method, path: left.path, body: left.body }, name).toEqual({ method: right.method, path: right.path, body: right.body });
      expect(Object.keys(left.headers).filter(header => header !== 'Accept').sort(), name).toEqual(Object.keys(right.headers).sort());
      if (command) expect([left.headers['X-Tessera-Automation'], right.headers['X-Tessera-Automation']]).toEqual(['mobile-owner', 'desktop-owner']);
      compared++;
    }
    expect(compared).toBe(READS.length + COMMANDS.length - MOBILE_ONLY.length);
  });
  it('sends the same Trading reads', async () => {
    const { connection, sent } = await load(); let compared = 0;
    const address = ({ method, path }: Sent) => { const url = new URL(path, ORIGIN); return { method, path: url.pathname, query: [...url.searchParams].sort() }; };
    for (const [desktopName, name] of Object.entries(TRADING_READS)) {
      for (const [, args] of TRADING.filter(row => row[0] === name)) {
        // The desktop does not send this one key: with a locked plan it can only repeat the plan's value.
        if (JSON.stringify(args).includes('acceptAssumed')) continue;
        const phone = mobile(); sent.length = 0;
        await call(phone.api.trading, name, args); await call(connection, desktopName, args);
        expect(address(phone.sent[0]!), desktopName).toEqual(address(sent[0]!)); compared++;
      }
    }
    expect(compared).toBe(TRADING.length - 1);
    expect(new Set(Object.values(TRADING_READS))).toEqual(new Set(TRADING.map(([name]) => name)));
  });
  it('classifies every desktop method', async () => {
    const { ControlConnection } = await load(); const table = new Set([...READS, ...COMMANDS].map(([name]) => name));
    const names = Object.getOwnPropertyNames(ControlConnection.prototype).filter(name => name !== 'constructor');
    expect(names.filter(name => !table.has(name) && !(name in DESKTOP_ONLY) && !(name in TRADING_READS))).toEqual([]);
    expect(names.filter(name => name.startsWith('trading'))).toHaveLength(36);
    expect(Object.keys(TRADING_READS).filter(name => !names.includes(name) || name in DESKTOP_ONLY)).toEqual([]);
    expect(Object.keys(DESKTOP_ONLY).filter(name => !names.includes(name) || table.has(name))).toEqual([]);
    expect([...table].filter(name => !names.includes(name)).sort()).toEqual(MOBILE_ONLY);
  });
  it('keeps the same facts of private memory and context replies, and nothing else', async () => {
    const PRIVATE = 'PRIVATE_SENTINEL'; const at = '2030-01-01T00:00:00.123456Z'; const quota = { active_records: 3, max_records: 2000, by_kind: { fact: { active_records: 2, bytes: 9 }, lesson: { active_records: 0 }, [PRIVATE]: { active_records: 1 } }, note: PRIVATE };
    const record = { project_id: 'p1', memory_id: PRIVATE, title: PRIVATE, body: PRIVATE, updated_at: at }; const memory = { total: 4, quota_warning: true, quota_warning_kinds: [PRIVATE], quota, records: [record] };
    const shared = { project_id: 'p1', context_id: PRIVATE, purpose: PRIVATE, text: PRIVATE, created_at: at, classification: 'project' };
    const memories: unknown[] = [memory, { ...memory, records: [] }, { ...memory, records: [{ ...record, updated_at: PRIVATE }] }, { ...memory, quota_warning: 'yes', quota: { ...quota, max_records: PRIVATE, by_kind: { fact: 7, lesson: null, decision: { active_records: '1' } } } }];
    const contexts: unknown[] = [{ contexts: [shared, { ...shared, classification: 'public', artifact_id: PRIVATE, content_base64: PRIVATE }, { ...shared, created_at: PRIVATE, classification: PRIVATE, artifact: true }, { ...shared, project_id: 'p2' }, null, PRIVATE, []], next: PRIVATE }, ...[{}, { next_offset: null }, { next_offset: 40 }, { next_offset: 0 }, { next_offset: -1 }, { next_offset: 1.5 }, { next_offset: true }, { next_offset: PRIVATE }, { next_offset: [PRIVATE] }].map(next => ({ contexts: [], ...next }))];
    const broken = [null, [], {}, PRIVATE, { ...memory, total: -1 }, { ...memory, quota: null }, { ...memory, quota: { ...quota, by_kind: [] } }, { ...memory, records: PRIVATE }, { ...memory, records: [record, record] }, { ...memory, records: [null] }, { ...memory, records: [{ ...record, project_id: 'p2' }] }];
    let reply: unknown; const { connection } = await load(() => reply); const { api } = mobile('human', 'local_owner', () => reply as object);
    for (const [name, args, replies] of [['agentMemoryCounts', ['p1', 'pinned'], memories], ['agentContextFacts', ['p1'], contexts]] as const) for (reply of replies) {
      const mine = await call(api, name, [...args]); expect({ ok: true, value: mine }).toEqual(await call(connection, name, [...args])); expect(JSON.stringify(mine)).not.toContain(PRIVATE);
    }
    for (const [name, args, replies] of [['agentMemoryCounts', ['p1', 'pinned'], broken], ['agentContextFacts', ['p1'], [...broken, { contexts: {} }]]] as const) for (reply of replies) {
      await expect(call(api, name, [...args])).rejects.toMatchObject({ kind: 'protocol', status: null, message: expect.not.stringContaining(PRIVATE) }); await expect(call(connection, name, [...args])).rejects.toThrow('usable');
    }
  });
  it('refuses the same input', async () => {
    const { ControlConnection, connection, sent } = await load(); let compared = 0;
    for (const [name, args] of BAD) {
      if (!(name in ControlConnection.prototype)) continue;
      sent.length = 0; await expect(call(connection, name, [...args, KEY]), `${name} ${JSON.stringify(args).slice(0, 80)}`).rejects.toThrow();
      expect(sent).toHaveLength(0); compared++;
    }
    expect(compared).toBe(BAD.length);
  });
});

const terms = (change: Record<string, unknown>) => ['p1', { ...DELEGATION, terms: { ...DELEGATION.terms, ...change } }];
const BAD: [name: string, args: unknown[]][] = [
  ...['', 'a/b', '..', 'a b', 'a'.repeat(129), 7, null, undefined].map((bad): [string, unknown[]] => ['experiment', [bad]]),
  ['remoteWorkflow', ['xyz']], ['remoteWorkflow', [HEX32.toUpperCase()]], ['taskPlan', ['t1', 'abc']], ['moduleStatus', ['trading']], ['listProjectModules', ['../x']], ['activateProjectModule', ['p1', 'trading', null]], ['activateProjectModule', ['p1', 'tessera.trading', { config: [] }]], ['deactivateProjectModule', ['p1', 'trading']], ['experimentDefinition', [HEX32]],
  ['projects', [{ offset: -1 }]], ['projects', [{ limit: 0 }]], ['projects', [{ limit: 201 }]], ['projects', [{ offset: 1.5 }]], ['threads', ['p1', { limit: 101 }]], ['threads', ['p1', { offset: 100001 }]],
  ['recentCampaigns', ['../x']], ['recentCampaigns', ['p1', { offset: -1 }]], ['recentCampaigns', ['p1', { limit: 0 }]], ['recentCampaigns', ['p1', { limit: 201 }]],
  ['campaignWaveDigest', ['p1', 'w', { limit: 65 }]], ['campaignWaveDigest', ['p1', '.hidden']], ['campaignWaveDigest', ['p1', 'a/b']], ['labbook', ['p1', -1]], ['adminAudit', ['p1', 0.5]],
  ['artifactPreview', ['m1', 'a1', 0]], ['artifactPreview', ['m1', 'a1', 65537]], ['approvalDelegations', ['p1', { status: 'other' }]], ['listModuleProposals', ['x']], ['listExperimentDefinitions', ['run']],
  ...['', 'other', 'constructor', null, undefined, ['pinned']].map((bad): [string, unknown[]] => ['agentMemoryCounts', ['p1', bad]]), ['agentMemoryCounts', ['../x', 'pinned']],
  ...[{ limit: 41 }, { limit: 0 }, { offset: -1 }, { status: 'x' }].map((bad): [string, unknown[]] => ['agentContextFacts', ['p1', bad]]), ['agentContextFacts', ['a/b']],
  ['hostedAgent', ['p1', 'Scout']], ['agentLog', ['p1', 'scout', { after: -1 }]], ['agentLog', ['p1', 'scout', { limit: 201 }]], ['agentLog', ['p1', 'scout', { runId: '..' }]],
  ['answerAgentQuestion', ['p1', '.', 'q', { answer: 'x' }]], ['answerAgentQuestion', ['p1', 'r', '..', { answer: 'x' }]], ['answerAgentQuestion', ['p1', 'r', 'q', { answer: ' ' }]], ['answerAgentQuestion', ['p1', 'r', 'q', { answer: 'x'.repeat(8001) }]],
  ['answerAgentQuestion', ['p1', 'r', 'q', { answer: 'x', extra: 1 }]], ['sayToAgent', ['p1', 'scout', { text: 'x'.repeat(8001) }]], ['sayToAgent', ['p1', 'scout', { text: 'x', to: 'y' }]],
  ['pauseAgent', ['p1', 'scout', { reason: 'x'.repeat(201) }]], ['stopAgent', ['p1', 'scout', {}]], ['resumeAgent', ['p1', 'scout', { reason: 'x', force: true }]],
  ['approveCampaign', ['c1', { ...APPROVAL, extra: 1 }]], ['approveCampaign', ['c1', { ...APPROVAL, expected_revision: 0 }]], ['approveCampaign', ['c1', { ...APPROVAL, expected_spec_digest: 'abc' }]], ['approveCampaign', ['c1', null]],
  ['approveCampaign', ['c1', { ...APPROVAL, no_review_delegation: true, review_delegation_id: 'd1' }]], ['approveCampaign', ['c1', { ...APPROVAL, no_review_delegation: false }]], ['approveCampaign', ['c1', { ...APPROVAL, review_delegation_id: 'a/b' }]],
  ['cancelCampaign', ['c1', { expected_revision: 1, reason: '' }]], ['cancelCampaign', ['c1', { expected_revision: 1, reason: 'x'.repeat(1001) }]], ['rejectCampaign', ['c1', { expected_revision: 1, reason: 'x'.repeat(991) }]],
  ['createApprovalDelegation', terms({ per_run_cap_cents: 501 })], ['createApprovalDelegation', terms({ budget_ceiling_cents: 10000001 })], ['createApprovalDelegation', terms({ allowed_providers: [] })],
  ['createApprovalDelegation', terms({ allowed_providers: ['a', 'a'] })], ['createApprovalDelegation', terms({ max_approvals: 1001 })], ['createApprovalDelegation', terms({ review_rule: {} })],
  ...['tomorrow', '2030-01-08', '2030-13-08T00:00:00Z', 7].map((expires_at): [string, unknown[]] => ['createApprovalDelegation', ['p1', { ...DELEGATION, expires_at }]]),
  ...['', 'c1', '..', 'a:b/c', 'a:b?c', `a:${'x'.repeat(521)}`].map((bad): [string, unknown[]] => ['decideInboxItem', [bad, DECISION]]), ['acknowledgeInboxItem', ['..']],
  ['ownerInbox', ['a/b']], ['ownerInbox', [null, { limit: 201 }]], ['ownerInbox', [null, { cursor: '' }]], ['ownerInbox', [null, { cursor: 'a&limit=1' }]], ['ownerInbox', [null, { cursor: 'x'.repeat(1997) }]], ['ownerInbox', [null, { kind: 'A' }]], ['ownerInbox', [null, { includeSnoozed: 'yes' }]], ['ownerInbox', [null, { state: 'open' }]],
  ['decideInboxItem', [ITEM, { ...DECISION, confirmed: true }]], ['decideInboxItem', [ITEM, { ...DECISION, subject_digest: '' }]], ['decideInboxItem', [ITEM, { ...DECISION, expected_revision: undefined }]], ['decideInboxItem', [ITEM, { ...DECISION, agent: 'Not A Name' }]],
  ['snoozeInboxItem', [ITEM, { snoozed_until: 'tomorrow' }]], ['involvement', ['p1', { agent: 'Scout' }]], ['involvement', ['p1', { campaignId: 'a/b' }]],
  ['setInvolvement', ['p1', { ...LEVEL, level: 'other' }]], ['setInvolvement', ['p1', { ...LEVEL, reason: ' ' }]], ['setInvolvement', ['p1', { ...LEVEL, scope_id: 'p1' }]], ['setInvolvement', ['p1', { ...LEVEL, scope_kind: 'agent' }]], ['setInvolvement', ['p1', { ...LEVEL, expected_revision: undefined }]],
  ['revokeApprovalDelegation', ['d1', {}]], ['revokeApprovalDelegation', ['d1', { expected_revision: 1, reason: 'x' }]],
  ['recordArtifactDisposition', ['m1', { ...DISPOSITION, disposition: 'release' }]], ['recordArtifactDisposition', ['m1', { ...DISPOSITION, extra: 1 }]], ['recordArtifactDisposition', ['m1', { ...DISPOSITION, rationale: 'x'.repeat(8001) }]],
  ['getMcpConnector', ['../me']], ['listMcpConnectorSnapshots', ['..']], ['listMcpConnections', [{ limit: 201 }]], ['listMcpConnections', [{ connectorId: 'a&b' }]], ['listMcpConnections', [{ connectorId: '' }]],
  ['listProjectMcpGrants', ['p1', { status: 'active&x=1' }]], ['listProjectMcpGrants', ['p1', { status: '' }]], ['listProjectMcpGrants', ['p1', { connectionId: '../x' }]],
  ['listProjectAgentToolApprovals', ['p1', { status: 'all' }]], ['listProjectAgentToolApprovals', ['p1', { status: null }]], ['listProjectAgentToolApprovals', ['p1', { offset: -1 }]],
  ['listProjectMcpCalls', ['../p']], ['listProjectMcpCalls', ['p1', { outcome: 'ok' }]], ...['agentId', 'personId', 'connectorId'].map((name): [string, unknown[]] => ['listProjectMcpCalls', ['p1', { [name]: 'a/b' }]]),
  ...[null, {}, { reason: ' ' }, { reason: 'x'.repeat(501) }, { reason: 'x', token: 'y' }].flatMap((body): [string, unknown[]][] => [['revokeMcpConnection', ['link_1', body]], ['revokeProjectMcpGrant', ['p1', 'grant_1', body]]]),
  ['revokeMcpConnection', ['a/b', REASON]], ['revokeProjectMcpGrant', ['p1', '..', REASON]], ['decideProjectAgentToolApproval', ['p1', '..', DECIDE]],
  ...[null, { decision: 'approve' }, { ...DECIDE, decision: 'approved' }, { ...DECIDE, expected_args_sha256: D.toUpperCase() }, { ...DECIDE, reason: ' ' }, { ...DECIDE, reason: 'x'.repeat(501) }, { ...DECIDE, always: true }]
    .map((body): [string, unknown[]] => ['decideProjectAgentToolApproval', ['p1', 'appr_1', body]]),
];
const BAD_TRADING: [keyof Api['trading'], unknown[]][] = [['universe', ['2026-02-30']], ['universe', ['2026-1-2']], ['universe', ['2026-01-02&x=1']], ['audit', ['2026-01-02']], ['resolve', ['A B', '2026-01-02']],
  ['proposals', ['order']], ['proposal', ['smp_1']], ['security', ['../status']], ['finalReturn', [SM, { policyRef: 'base' }]], ['finalReturn', [SM, { planPinDigest: 'x' }]],
  ['preview', [{ scenario: '' }]], ['preview', [{ scenario: 'a&mode=live' }]], ['preview', [{ scenario: 'Baseline' }]], ['preview', [{ limit: 101 }]], ['preview', [{ offset: -1 }]],
  ['stress', [{ limit: 0 }]], ['evaluation', [{ limit: 1.5 }]], ['tournamentSeasons', [{ offset: 0.5 }]], ['tournamentRankings', ['']], ['tournamentRankings', ['..']], ['tournamentRankings', ['a/b']],
  ['tournamentRankings', ['Season']], ['tournamentRankings', ['a'.repeat(65)]], ['tournamentRankings', ['season-1', { limit: 101 }]]];

describe('validation before any request', () => {
  it.each(BAD)('refuses %s %j', async (name, args) => {
    const { api, sent } = mobile();
    await expect(call(api, name, [...args, KEY])).rejects.toMatchObject({ kind: 'invalid' }); expect(sent).toHaveLength(0);
  });
  it.each(BAD_TRADING)('refuses trading.%s %j', async (name, args) => {
    const { api, sent } = mobile();
    await expect(call(api.trading, name, args)).rejects.toMatchObject({ kind: 'invalid' }); expect(sent).toHaveLength(0);
  });
  it('sends no MCP request for anyone but the owner or an enrolled person', async () => {
    const rows = [...READS, ...COMMANDS.map(([name, args]): [string, unknown[]] => [name, [...args, KEY]])].filter(([name]) => /Mcp|AgentTool/.test(name));
    expect(new Set(rows.map(([name]) => name)).size).toBe(10);
    for (const [name, args] of rows) {
      for (const [role, kind] of [['agent', 'local_owner'], ['human', 'agent_session']] as const) {
        const { api, sent } = mobile(role, kind); await expect(call(api, name, args), name).rejects.toMatchObject({ kind: 'invalid' }); expect(sent).toHaveLength(0);
      }
      const { api, sent } = mobile('human', 'human_session'); await call(api, name, args); expect(sent).toHaveLength(1);
    }
  });
  it('refuses a disposition from anything but a person, and any call without a session', async () => {
    const { api, sent } = mobile('agent'); await expect(call(api, 'recordArtifactDisposition', ['m1', DISPOSITION])).rejects.toThrow('Human artifact disposition'); expect(sent).toHaveLength(0);
    const none = createApi(new ControlClient({ fetchImpl: async () => { throw new Error('sent'); }, newCommandId: () => 'x', setTimer: () => 0, clearTimer: () => {} }, { isCurrent: () => true, onUnauthorized: () => {}, onHealth: () => {} }), () => null);
    await expect(call(none, 'projects', [])).rejects.toMatchObject({ kind: 'stale' });
  });
});

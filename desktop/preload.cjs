const { contextBridge, ipcRenderer } = require('electron');
// Sandboxed Electron preloads deliberately cannot load local CommonJS modules.
// Keep this bridge self-contained; ipc-contract.test.mjs checks this exact list
// against the main-process contract.
const methods = Object.freeze([
  'autonomySessions',
  'campaigns', 'recentCampaigns', 'campaign', 'campaignModule', 'campaignResultsDigest', 'campaignWaveDigest', 'approveCampaign', 'rejectCampaign', 'cancelCampaign',
  'approvalDelegations', 'createApprovalDelegation', 'revokeApprovalDelegation', 'unattendedAuthority', 'pendingCampaigns',
  'hostedAgents', 'hostedAgent', 'agentQuestions', 'answerAgentQuestion', 'sayToAgent', 'pauseAgent', 'resumeAgent', 'stopAgent', 'agentLog', 'agentMemoryCounts', 'agentContextFacts',
  'operatorHealth',
  'ownerInbox', 'decideInboxItem', 'acknowledgeInboxItem', 'snoozeInboxItem', 'involvement', 'setInvolvement',
  'tradingSummary', 'tradingRiskRegime', 'tradingPromotionReadiness', 'tradingPaperActivity', 'tradingRiskLimits', 'tradingPolicyHistory', 'tradingExposure', 'tradingExecutionHealth', 'tradingPerformance', 'tradingContestants', 'tradingPreview',
  'tradingInspectDiagnosticsPrereg', 'tradingInspectDiagnosticsTimingIc', 'tradingInspectDiagnosticsPersistence', 'tradingInspectEvaluation', 'tradingInspectStress', 'tradingInspectParity',
  'tradingInspectShiftbench', 'tradingInspectTournamentSeasons', 'tradingInspectTournamentRankings',
  'tradingSecmasterStatus', 'tradingSecmasterAudit', 'tradingSecmasterReview', 'tradingSecmasterPolicies', 'tradingSecmasterProposals', 'tradingSecmasterProposal',
  'tradingSecmasterUniverse', 'tradingSecmasterResolve', 'tradingSecmasterSecurity', 'tradingSecmasterFinalReturn', 'tradingArchiveStatus',
  'tradingRunBuild', 'tradingApprovePolicy', 'tradingResolveReviewItem', 'tradingApproveResolution', 'tradingRejectProposal',
  'listMcpConnectors', 'getMcpConnector', 'createMcpConnector', 'admitMcpConnector', 'revokeMcpConnector', 'testMcpConnector',
  'listMcpConnectorSnapshots', 'reviewMcpConnectorSnapshot', 'updateMcpConnectorToolPolicy',
  'listMcpConnections', 'createMcpConnection', 'confirmMcpConnection', 'revokeMcpConnection', 'startMcpOAuth', 'confirmMcpOAuthFlow', 'openMcpOAuthUrl',
  'listProjectMcpGrants', 'createProjectMcpGrant', 'revokeProjectMcpGrant',
  'listProjectAgentToolApprovals', 'decideProjectAgentToolApproval', 'listProjectMcpCalls',
  'artifactDispositions', 'recordArtifactDisposition',
  'remoteExecutions', 'remoteExecution', 'remoteExecutionCommand',
  'adminWorkspace', 'adminCreate', 'adminCommand', 'adminAudit',
  'listModules', 'moduleStatus', 'listModuleProposals',
  'proposeModuleEnable', 'proposeModuleConfigure', 'proposeModuleDisable',
  'approveModuleProposal', 'rejectModuleProposal',
  'listProjectModules', 'activateProjectModule', 'deactivateProjectModule',
  'listExperimentDefinitions', 'experimentDefinition', 'lockExperimentVersion', 'rejectExperimentVersion',
  'issueOperatorControlCredential',
  'secretContext', 'protectedSecret',
  'status', 'connect', 'disconnect', 'recovery', 'projects', 'tasks', 'workers', 'revisions', 'taskPlan', 'reviseTaskPlan',
  'threads', 'messages', 'decisions', 'programContext', 'experiments', 'experiment', 'createExperiment', 'reviseExperiment', 'admitExperimentAttempt', 'dispatchAdmittedAttempt', 'resolveAdmittedAttempt', 'linkAttemptArtifacts', 'recordMeasurement', 'createConclusion', 'updateConclusion', 'reviewConclusion', 'amendConclusion', 'remoteWorkflows', 'remoteWorkflow', 'executionGrant', 'revokeExecutionGrant', 'recoveryReconciliations', 'reconcileLostWorkerOperation', 'studies', 'study', 'artifacts', 'artifactManifests', 'recordArtifactCustodyRelease', 'releasedArtifactManifest', 'artifactPreview', 'saveReleasedArtifact', 'exportReproductionBundle', 'reproductionBundle', 'studySelection', 'saveStudyExport', 'saveExperimentExport', 'createStudy', 'registerVariant', 'recordVariant', 'closeStudy', 'createSource', 'assessSource', 'correctSource', 'createFinding', 'acceptFinding', 'reaffirmFinding', 'retractFinding', 'reviseFinding', 'labbook', 'createProject', 'createTask',
  'createThread', 'sendMessage', 'harnessSessionBinding', 'enqueueHarnessDelivery', 'cancelHarnessDelivery', 'astraConversation', 'astraProposals', 'coordinatorConsumerStatus', 'requestCoordinatorTurn', 'explainStatusTurns', 'requestExplainStatusTurn', 'registerProposalDesign', 'resolveDecision', 'createDecision', 'approve', 'commandId',
  'namespaceSelectKubeconfig', 'namespaceInspect', 'namespacePlanUseExisting', 'namespacePlanCreate', 'namespaceCreate', 'namespaceStatus', 'namespaceReconcile', 'namespaceClear',
]);
// Electron rejects invoke with "Error invoking remote method '<channel>': <name>: <message>".
// Only that transport prefix is removed; the main process owns the message itself.
const TRANSPORT_PREFIX = /^Error invoking remote method 'tessera:[A-Za-z]+': (?:[A-Za-z]*Error(?: \[[A-Z0-9_]+\])?(?:: |$))?/;
async function request(method, args) {
  try {
    return await ipcRenderer.invoke(`tessera:${method}`, ...args);
  } catch (error) {
    const message = String(error?.message ?? '').replace(TRANSPORT_PREFIX, '').trim();
    throw new Error(message || 'The request could not be completed.');
  }
}
// Each bridge method represents one supported operation. Never expose send,
// invoke, fetch, arbitrary filesystem reads, or the owner credential itself.
contextBridge.exposeInMainWorld('tessera', Object.fromEntries(methods.map(method => [method,
  (...args) => request(method, args)])));

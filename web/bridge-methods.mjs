// How the web bridge handles every name in desktop/ipc-contract.cjs. The lists are closed:
// test/bridge-contract.test.mjs fails when the desktop contract gains or loses a method.

// Passed straight to the method of the same name on ControlConnection, as main.mjs does.
export const proxiedMethods = Object.freeze([
  'autonomySessions', 'campaigns', 'recentCampaigns', 'campaign', 'campaignModule', 'campaignResultsDigest', 'campaignWaveDigest',
  'approveCampaign', 'rejectCampaign', 'cancelCampaign', 'approvalDelegations', 'createApprovalDelegation',
  'revokeApprovalDelegation', 'unattendedAuthority', 'pendingCampaigns', 'hostedAgents', 'hostedAgent',
  'agentQuestions', 'answerAgentQuestion', 'sayToAgent', 'pauseAgent', 'resumeAgent', 'stopAgent', 'agentLog',
  'agentMemoryCounts', 'agentContextFacts',
  'operatorHealth', 'artifactDispositions', 'recordArtifactDisposition', 'adminWorkspace', 'adminCreate',
  'adminCommand', 'adminAudit', 'listModules', 'moduleStatus', 'listModuleProposals', 'proposeModuleEnable',
  'proposeModuleConfigure', 'proposeModuleDisable', 'approveModuleProposal', 'rejectModuleProposal',
  'listProjectModules', 'activateProjectModule', 'deactivateProjectModule',
  'listExperimentDefinitions', 'experimentDefinition', 'lockExperimentVersion', 'rejectExperimentVersion',
  'remoteExecutions', 'remoteExecution', 'remoteExecutionCommand', 'recovery', 'projects', 'tasks', 'workers',
  'revisions', 'taskPlan', 'reviseTaskPlan', 'threads', 'messages', 'decisions', 'programContext',
  'experiments', 'experiment', 'createExperiment', 'reviseExperiment', 'admitExperimentAttempt',
  'dispatchAdmittedAttempt', 'resolveAdmittedAttempt', 'linkAttemptArtifacts', 'recordMeasurement',
  'createConclusion', 'updateConclusion', 'reviewConclusion', 'amendConclusion', 'remoteWorkflows',
  'remoteWorkflow', 'executionGrant', 'revokeExecutionGrant', 'recoveryReconciliations',
  'reconcileLostWorkerOperation', 'studies', 'study', 'artifacts', 'artifactManifests',
  'recordArtifactCustodyRelease', 'releasedArtifactManifest', 'artifactPreview', 'exportReproductionBundle',
  'reproductionBundle', 'createStudy', 'registerVariant', 'recordVariant', 'closeStudy', 'createSource',
  'assessSource', 'correctSource', 'createFinding', 'acceptFinding', 'reaffirmFinding', 'retractFinding',
  'reviseFinding', 'labbook', 'createProject', 'createTask', 'createThread', 'sendMessage',
  'harnessSessionBinding', 'enqueueHarnessDelivery', 'cancelHarnessDelivery', 'astraConversation',
  'astraProposals', 'coordinatorConsumerStatus', 'requestCoordinatorTurn', 'explainStatusTurns',
  'requestExplainStatusTurn', 'registerProposalDesign', 'resolveDecision', 'createDecision', 'approve',
  'ownerInbox', 'decideInboxItem', 'acknowledgeInboxItem', 'snoozeInboxItem', 'involvement', 'setInvolvement',
  'tradingSummary', 'tradingRiskRegime', 'tradingPromotionReadiness', 'tradingPaperActivity', 'tradingRiskLimits', 'tradingPolicyHistory', 'tradingExposure', 'tradingExecutionHealth', 'tradingPerformance', 'tradingContestants', 'tradingPreview',
  'tradingInspectDiagnosticsPrereg', 'tradingInspectDiagnosticsTimingIc', 'tradingInspectDiagnosticsPersistence', 'tradingInspectEvaluation', 'tradingInspectStress', 'tradingInspectParity',
  'tradingInspectShiftbench', 'tradingInspectTournamentSeasons', 'tradingInspectTournamentRankings',
  'tradingSecmasterStatus', 'tradingSecmasterAudit', 'tradingSecmasterReview', 'tradingSecmasterPolicies', 'tradingSecmasterProposals', 'tradingSecmasterProposal',
  'tradingSecmasterUniverse', 'tradingSecmasterResolve', 'tradingSecmasterSecurity', 'tradingSecmasterFinalReturn', 'tradingArchiveStatus',
  'tradingRunBuild', 'tradingApprovePolicy', 'tradingResolveReviewItem', 'tradingApproveResolution', 'tradingRejectProposal',
  'listMcpConnectors', 'getMcpConnector', 'createMcpConnector', 'admitMcpConnector', 'revokeMcpConnector',
  'testMcpConnector', 'listMcpConnectorSnapshots', 'reviewMcpConnectorSnapshot', 'updateMcpConnectorToolPolicy',
  'listMcpConnections', 'createMcpConnection', 'confirmMcpConnection', 'revokeMcpConnection', 'startMcpOAuth', 'confirmMcpOAuthFlow', 'listProjectMcpGrants',
  'createProjectMcpGrant', 'revokeProjectMcpGrant', 'listProjectAgentToolApprovals',
  'decideProjectAgentToolApproval', 'listProjectMcpCalls',
]);

// Handled by the bridge itself, without a control-plane route: page state, and leaving for an
// MCP provider's sign-in page.
export const localMethods = Object.freeze([
  'status', 'connect', 'disconnect', 'commandId', 'studySelection', 'secretContext', 'openMcpOAuthUrl',
]);

// The desktop writes these through a native save dialog; the browser downloads them.
export const downloadMethods = Object.freeze([
  'saveStudyExport', 'saveExperimentExport', 'saveReleasedArtifact',
]);

const NAMESPACE = 'Desktop-only: Kubernetes namespace setup needs the native kubeconfig picker in the Tessera desktop app.';

// Refused with the reason shown to the user.
export const desktopOnlyMethods = Object.freeze({
  protectedSecret: 'Desktop-only: secret enrollment needs the native OS-keychain helper on the control host.',
  issueOperatorControlCredential: 'Desktop-only: issuing a credential here would put a new bearer token in the browser.',
  namespaceInspect: NAMESPACE,
  namespacePlanUseExisting: NAMESPACE,
  namespacePlanCreate: NAMESPACE,
  namespaceCreate: NAMESPACE,
  namespaceStatus: NAMESPACE,
  namespaceReconcile: NAMESPACE,
  namespaceClear: NAMESPACE,
});

// Left undefined on purpose: renderer.mjs disables its own button when the name is missing.
export const undefinedMethods = Object.freeze([
  'namespaceSelectKubeconfig',
]);

// Called without a leading connection ID, matching `connectionFree` in desktop/main.mjs.
export const connectionFreeMethods = Object.freeze([
  'status', 'connect', 'disconnect', 'commandId',
  'namespaceInspect', 'namespacePlanUseExisting', 'namespacePlanCreate', 'namespaceCreate', 'namespaceStatus',
  'namespaceReconcile', 'namespaceClear',
]);

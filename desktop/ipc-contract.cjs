'use strict';

// This is the complete renderer-to-main capability list.  Keep it deliberately
// operation-shaped: adding a name here is a security review, not a convenience.
const rendererMethods = Object.freeze([
  'autonomySessions',
  'campaigns', 'recentCampaigns', 'campaign', 'campaignModule', 'campaignResultsDigest', 'campaignWaveDigest', 'approveCampaign', 'rejectCampaign', 'cancelCampaign',
  'approvalDelegations', 'createApprovalDelegation', 'revokeApprovalDelegation', 'unattendedAuthority', 'pendingCampaigns',
  'hostedAgents', 'hostedAgent', 'agentQuestions', 'answerAgentQuestion', 'sayToAgent', 'pauseAgent', 'resumeAgent', 'stopAgent', 'agentLog', 'agentMemoryCounts', 'agentContextFacts',
  'operatorHealth',
  // Owner inbox and involvement levels: named operations only.
  'ownerInbox', 'decideInboxItem', 'acknowledgeInboxItem', 'snoozeInboxItem', 'involvement', 'setInvolvement',
  // Trading reads, then the owner's Trading data decisions. No generic Trading request.
  'tradingSummary', 'tradingRiskRegime', 'tradingPromotionReadiness', 'tradingPaperActivity', 'tradingRiskLimits', 'tradingPolicyHistory', 'tradingExposure', 'tradingExecutionHealth', 'tradingPerformance', 'tradingContestants', 'tradingPreview',
  'tradingInspectDiagnosticsPrereg', 'tradingInspectDiagnosticsTimingIc', 'tradingInspectDiagnosticsPersistence', 'tradingInspectEvaluation', 'tradingInspectStress', 'tradingInspectParity',
  'tradingInspectShiftbench', 'tradingInspectTournamentSeasons', 'tradingInspectTournamentRankings',
  'tradingSecmasterStatus', 'tradingSecmasterAudit', 'tradingSecmasterReview', 'tradingSecmasterPolicies', 'tradingSecmasterProposals', 'tradingSecmasterProposal',
  'tradingSecmasterUniverse', 'tradingSecmasterResolve', 'tradingSecmasterSecurity', 'tradingSecmasterFinalReturn', 'tradingArchiveStatus',
  'tradingRunBuild', 'tradingApprovePolicy', 'tradingResolveReviewItem', 'tradingApproveResolution', 'tradingRejectProposal',
  // Third-party MCP connectors: named operations only, and no method takes a credential.
  'listMcpConnectors', 'getMcpConnector', 'createMcpConnector', 'admitMcpConnector', 'revokeMcpConnector', 'testMcpConnector',
  'listMcpConnectorSnapshots', 'reviewMcpConnectorSnapshot', 'updateMcpConnectorToolPolicy',
  'listMcpConnections', 'createMcpConnection', 'confirmMcpConnection', 'revokeMcpConnection', 'startMcpOAuth', 'confirmMcpOAuthFlow', 'openMcpOAuthUrl',
  'listProjectMcpGrants', 'createProjectMcpGrant', 'revokeProjectMcpGrant',
  'listProjectAgentToolApprovals', 'decideProjectAgentToolApproval', 'listProjectMcpCalls',
  'artifactDispositions', 'recordArtifactDisposition',
  'adminWorkspace', 'adminCreate', 'adminCommand', 'adminAudit',
  'listModules', 'moduleStatus', 'listModuleProposals',
  'proposeModuleEnable', 'proposeModuleConfigure', 'proposeModuleDisable',
  'approveModuleProposal', 'rejectModuleProposal',
  'listProjectModules', 'activateProjectModule', 'deactivateProjectModule',
  'listExperimentDefinitions', 'experimentDefinition', 'lockExperimentVersion', 'rejectExperimentVersion',
  'issueOperatorControlCredential',
  'secretContext', 'protectedSecret',
  'remoteExecutions', 'remoteExecution', 'remoteExecutionCommand',
  'status', 'connect', 'disconnect', 'recovery', 'projects', 'tasks', 'workers', 'revisions', 'taskPlan', 'reviseTaskPlan',
  'threads', 'messages', 'decisions', 'programContext', 'experiments', 'experiment', 'createExperiment', 'reviseExperiment', 'admitExperimentAttempt', 'dispatchAdmittedAttempt', 'resolveAdmittedAttempt', 'linkAttemptArtifacts', 'recordMeasurement', 'createConclusion', 'updateConclusion', 'reviewConclusion', 'amendConclusion', 'remoteWorkflows', 'remoteWorkflow', 'executionGrant', 'revokeExecutionGrant', 'recoveryReconciliations', 'reconcileLostWorkerOperation', 'studies', 'study', 'artifacts', 'artifactManifests', 'recordArtifactCustodyRelease', 'releasedArtifactManifest', 'artifactPreview', 'saveReleasedArtifact', 'exportReproductionBundle', 'reproductionBundle', 'studySelection', 'saveStudyExport', 'saveExperimentExport', 'createStudy', 'registerVariant', 'recordVariant', 'closeStudy', 'createSource', 'assessSource', 'correctSource', 'createFinding', 'acceptFinding', 'reaffirmFinding', 'retractFinding', 'reviseFinding', 'labbook', 'createProject', 'createTask',
  'createThread', 'sendMessage', 'harnessSessionBinding', 'enqueueHarnessDelivery', 'cancelHarnessDelivery', 'astraConversation', 'astraProposals', 'coordinatorConsumerStatus', 'requestCoordinatorTurn', 'explainStatusTurns', 'requestExplainStatusTurn', 'registerProposalDesign', 'resolveDecision', 'createDecision', 'approve', 'commandId',
  // Namespace lifecycle: opaque native kubeconfig references only.  These are
  // not a shell, kubectl, filesystem, apply, patch, delete, or Secret bridge.
  'namespaceSelectKubeconfig', 'namespaceInspect', 'namespacePlanUseExisting', 'namespacePlanCreate', 'namespaceCreate', 'namespaceStatus', 'namespaceReconcile', 'namespaceClear',
]);

module.exports = { rendererMethods };

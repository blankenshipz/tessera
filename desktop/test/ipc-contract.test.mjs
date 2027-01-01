import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { test } from 'node:test';
import contract from '../ipc-contract.cjs';

test('namespace IPC is operation-specific and cannot expose credential or shell custody', () => {
  const namespace = contract.rendererMethods.filter(method => method.startsWith('namespace'));
  assert.deepEqual(namespace, ['namespaceSelectKubeconfig', 'namespaceInspect', 'namespacePlanUseExisting', 'namespacePlanCreate', 'namespaceCreate', 'namespaceStatus', 'namespaceReconcile', 'namespaceClear']);
  for (const forbidden of ['shell', 'argv', 'kubectl', 'apply', 'patch', 'delete', 'secret', 'readFile', 'writeFile', 'filesystem']) {
    assert.ok(!contract.rendererMethods.includes(forbidden));
  }
  const preload = readFileSync(new URL('../preload.cjs', import.meta.url), 'utf8');
  assert.doesNotMatch(preload, /require\(['"]\.\//);
  assert.doesNotMatch(preload, /ipcRenderer\.(send|on)|contextBridge\.exposeInMainWorld\([^,]+,\s*ipcRenderer/);
});

test('experiment export is one read-only operation, listed identically in preload and contract', () => {
  const preload = readFileSync(new URL('../preload.cjs', import.meta.url), 'utf8');
  const listed = (source) => source.match(/'saveStudyExport', 'saveExperimentExport', 'createStudy'/) !== null;
  assert.ok(listed(preload) && listed(readFileSync(new URL('../ipc-contract.cjs', import.meta.url), 'utf8')));
  assert.equal(contract.rendererMethods.filter(method => method === 'saveExperimentExport').length, 1);
  const names = new Set(contract.rendererMethods);
  const preloadNames = [...preload.matchAll(/'([A-Za-z]+)'/g)].map(match => match[1]).filter(name => names.has(name));
  assert.deepEqual([...new Set(preloadNames)].sort(), [...names].sort());
});

test('campaign, delegation, agent and health IPC is a closed list of named operations', () => {
  const methods = contract.rendererMethods.filter(method => /campaign|delegation|agent|unattended|operatorHealth/i.test(method));
  assert.deepEqual([...methods].sort(), ['agentContextFacts', 'agentLog', 'agentMemoryCounts', 'agentQuestions', 'answerAgentQuestion', 'approvalDelegations', 'approveCampaign',
    'campaign', 'campaignModule', 'campaignResultsDigest', 'campaignWaveDigest', 'campaigns', 'cancelCampaign', 'createApprovalDelegation',
    'decideProjectAgentToolApproval', 'hostedAgent', 'hostedAgents', 'listProjectAgentToolApprovals', 'operatorHealth', 'pauseAgent', 'pendingCampaigns', 'recentCampaigns', 'rejectCampaign', 'resumeAgent', 'revokeApprovalDelegation',
    'sayToAgent', 'stopAgent', 'unattendedAuthority']);
  assert.equal(new Set(contract.rendererMethods).size, contract.rendererMethods.length);
});

test('Trading IPC is a closed list of 31 named reads and 5 named owner decisions', () => {
  const methods = contract.rendererMethods.filter(method => /trading/i.test(method));
  assert.deepEqual(methods, ['tradingSummary', 'tradingRiskRegime', 'tradingPromotionReadiness', 'tradingPaperActivity', 'tradingRiskLimits', 'tradingPolicyHistory', 'tradingExposure', 'tradingExecutionHealth', 'tradingPerformance', 'tradingContestants', 'tradingPreview',
    'tradingInspectDiagnosticsPrereg', 'tradingInspectDiagnosticsTimingIc', 'tradingInspectDiagnosticsPersistence',
    'tradingInspectEvaluation', 'tradingInspectStress', 'tradingInspectParity', 'tradingInspectShiftbench',
    'tradingInspectTournamentSeasons', 'tradingInspectTournamentRankings',
    'tradingSecmasterStatus', 'tradingSecmasterAudit', 'tradingSecmasterReview', 'tradingSecmasterPolicies',
    'tradingSecmasterProposals', 'tradingSecmasterProposal', 'tradingSecmasterUniverse', 'tradingSecmasterResolve',
    'tradingSecmasterSecurity', 'tradingSecmasterFinalReturn', 'tradingArchiveStatus',
    'tradingRunBuild', 'tradingApprovePolicy', 'tradingResolveReviewItem', 'tradingApproveResolution', 'tradingRejectProposal']);
  // No generic request, and nothing that places, submits or sends an order.
  assert.ok(!methods.some(method => /request|fetch|send|order|broker|live/i.test(method)));
});

test('owner inbox and involvement IPC is a closed list of two reads and four commands', () => {
  assert.deepEqual(contract.rendererMethods.filter(method => /inbox|involvement/i.test(method)),
    ['ownerInbox', 'decideInboxItem', 'acknowledgeInboxItem', 'snoozeInboxItem', 'involvement', 'setInvolvement']);
});

test('MCP connector IPC is a closed list of named operations with no credential or generic call', () => {
  const methods = contract.rendererMethods.filter(method => /mcp|oauth|toolApproval/i.test(method));
  assert.deepEqual(methods, ['listMcpConnectors', 'getMcpConnector', 'createMcpConnector', 'admitMcpConnector', 'revokeMcpConnector', 'testMcpConnector',
    'listMcpConnectorSnapshots', 'reviewMcpConnectorSnapshot', 'updateMcpConnectorToolPolicy',
    'listMcpConnections', 'createMcpConnection', 'confirmMcpConnection', 'revokeMcpConnection', 'startMcpOAuth', 'confirmMcpOAuthFlow', 'openMcpOAuthUrl',
    'listProjectMcpGrants', 'createProjectMcpGrant', 'revokeProjectMcpGrant',
    'listProjectAgentToolApprovals', 'decideProjectAgentToolApproval', 'listProjectMcpCalls']);
  for (const method of methods) assert.doesNotMatch(method, /token|secret|credential|callTool|callback/i);
  for (const generic of ['openExternal', 'openUrl', 'callMcpTool']) assert.ok(!contract.rendererMethods.includes(generic));
  const preload = readFileSync(new URL('../preload.cjs', import.meta.url), 'utf8');
  for (const method of methods) assert.equal(preload.split(`'${method}'`).length, 2, `${method} is listed once in preload`);
});

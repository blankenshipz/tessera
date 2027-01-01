// One valid call of every Trading bridge method, with every argument given.
const digest = 'a'.repeat(64);
const at = '2026-01-02T03:04:05Z';
const page = { offset: 100, limit: 25 };
const proposal = `smp_${'0'.repeat(32)}`;
const security = `sm_${'0'.repeat(16)}`;
const item = `rv_${'0'.repeat(16)}`;
const decision = { expected_digest: digest, rationale: 'Reviewed.' };
export const TRADING_CALLS = [
  ['tradingSummary', [], 'GET'],
  ['tradingRiskRegime', [], 'GET'],
  ['tradingPromotionReadiness', [], 'GET'],
  ['tradingPaperActivity', [], 'GET'],
  ['tradingRiskLimits', [], 'GET'],
  ['tradingPolicyHistory', [], 'GET'],
  ['tradingExposure', [], 'GET'],
  ['tradingExecutionHealth', [], 'GET'],
  ['tradingPerformance', [], 'GET'],
  ['tradingContestants', [], 'GET'],
  ['tradingPreview', [{ scenario: 'baseline', ...page }], 'GET'],
  ['tradingInspectDiagnosticsPrereg', [page], 'GET'],
  ['tradingInspectDiagnosticsTimingIc', [page], 'GET'],
  ['tradingInspectDiagnosticsPersistence', [page], 'GET'],
  ['tradingInspectEvaluation', [page], 'GET'],
  ['tradingInspectStress', [page], 'GET'],
  ['tradingInspectParity', [page], 'GET'],
  ['tradingInspectShiftbench', [page], 'GET'],
  ['tradingInspectTournamentSeasons', [page], 'GET'],
  ['tradingInspectTournamentRankings', ['season-1', page], 'GET'],
  ['tradingSecmasterStatus', [], 'GET'],
  ['tradingSecmasterAudit', [at], 'GET'],
  ['tradingSecmasterReview', [at], 'GET'],
  ['tradingSecmasterPolicies', [], 'GET'],
  ['tradingSecmasterProposals', ['policy'], 'GET'],
  ['tradingSecmasterProposal', [proposal], 'GET'],
  ['tradingSecmasterUniverse', ['2026-01-02', at], 'GET'],
  ['tradingSecmasterResolve', ['BRK.B', '2026-01-02', at], 'GET'],
  ['tradingSecmasterSecurity', [security, at], 'GET'],
  ['tradingSecmasterFinalReturn', [security, { asOf: at, policyRef: `base@${digest}`, planPinDigest: digest }], 'GET'],
  ['tradingArchiveStatus', [], 'GET'],
  ['tradingRunBuild', [proposal, decision, 'key-1'], 'POST'],
  ['tradingApprovePolicy', [proposal, decision, 'key-1'], 'POST'],
  ['tradingResolveReviewItem', [item, { values: { reason: 'acquired', cash_per_share: 12.5, accepted: true }, rationale: 'Read the filing.' }, 'key-1'], 'POST'],
  ['tradingApproveResolution', [proposal, decision, 'key-1'], 'POST'],
  ['tradingRejectProposal', [proposal, decision, 'key-1'], 'POST'],
];

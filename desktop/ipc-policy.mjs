/** Policy for renderer IPC: sender authentication, Trading and inbox arguments, and errors safe to return. */
import { inboxValidators as inbox, tradingValidators as check } from './connection.mjs';

export function validateSender(event, window) {
  if (!window || event.sender !== window.webContents ||
      event.senderFrame !== window.webContents.mainFrame ||
      event.senderFrame.url !== 'tessera://app/index.html') {
    throw new Error('Untrusted desktop message.');
  }
}

/** Node system errors (EACCES, ENOENT, ELOOP...) quote local paths. Keep only the
 * code; errors this application words itself have no such code and pass through. */
export function safeIpcError(error) {
  if (typeof error?.code !== 'string' || !/^E[A-Z0-9]+$/.test(error.code)) return error;
  return new Error(`The file could not be read or written (${error.code}). Check its permissions and location, then try again.`);
}

const optional = validate => value => { if (value != null) validate(value); };
const page = [optional(check.page)];
// Command identifiers are checked by ControlConnection, for Trading as for every other command.
const decision = [check.proposalId, check.decisionBody, () => {}];
/** Every Trading operation with its arguments, in order. */
const TRADING_ARGUMENTS = Object.freeze({
  tradingSummary: [], tradingRiskRegime: [], tradingPromotionReadiness: [], tradingPaperActivity: [], tradingRiskLimits: [], tradingPolicyHistory: [], tradingExposure: [], tradingExecutionHealth: [], tradingPerformance: [], tradingContestants: [], tradingPreview: [optional(check.previewQuery)],
  tradingInspectDiagnosticsPrereg: page, tradingInspectDiagnosticsTimingIc: page, tradingInspectDiagnosticsPersistence: page,
  tradingInspectEvaluation: page, tradingInspectStress: page, tradingInspectParity: page, tradingInspectShiftbench: page,
  tradingInspectTournamentSeasons: page, tradingInspectTournamentRankings: [check.seasonId, ...page],
  tradingSecmasterStatus: [], tradingSecmasterAudit: [optional(check.instant)], tradingSecmasterReview: [optional(check.instant)],
  tradingSecmasterPolicies: [], tradingSecmasterProposals: [optional(check.kind)], tradingSecmasterProposal: [check.proposalId],
  tradingSecmasterUniverse: [check.day, optional(check.instant)],
  tradingSecmasterResolve: [check.ticker, check.day, optional(check.instant)],
  tradingSecmasterSecurity: [check.securityId, optional(check.instant)],
  tradingSecmasterFinalReturn: [check.securityId, optional(check.finalReturnQuery)],
  tradingArchiveStatus: [],
  tradingRunBuild: decision, tradingApprovePolicy: decision, tradingApproveResolution: decision, tradingRejectProposal: decision,
  tradingResolveReviewItem: [check.itemId, check.resolutionBody, () => {}],
});

/** Refuse a Trading call whose arguments are not exactly its operation's. Other methods pass. */
export function validateTradingArguments(method, args) {
  if (!method.startsWith('trading')) return;
  const checks = Object.hasOwn(TRADING_ARGUMENTS, method) ? TRADING_ARGUMENTS[method] : null;
  if (!checks || args.length > checks.length) throw new Error('Unsupported Trading request.');
  checks.forEach((validate, index) => validate(args[index]));
}

const INBOX_ARGUMENTS = Object.freeze({
  ownerInbox: [value => { if (value !== null) inbox.projectId(value); }, optional(inbox.query)],
  decideInboxItem: [inbox.itemId, inbox.decisionBody, () => {}],
  acknowledgeInboxItem: [inbox.itemId, () => {}],
  snoozeInboxItem: [inbox.itemId, inbox.snoozeBody, () => {}],
  involvement: [inbox.projectId, optional(inbox.involvementQuery)],
  setInvolvement: [inbox.projectId, inbox.levelBody, () => {}],
});

/** The same rule for the owner inbox and involvement operations. Other methods pass. */
export function validateInboxArguments(method, args) {
  if (!Object.hasOwn(INBOX_ARGUMENTS, method)) return;
  const checks = INBOX_ARGUMENTS[method];
  if (args.length > checks.length) throw new Error('Unsupported inbox request.');
  checks.forEach((validate, index) => validate(args[index]));
}

// Words and states shared by every Trading screen. Pure: no DOM, no Node APIs and no imports,
// so the Electron renderer and a browser load the same file. Nothing here grants anything.
const CODE = /^[a-z0-9_]{1,64}$/;
const own = (table, key) => (typeof key === 'string' && Object.hasOwn(table, key) ? table[key] : null);
const table = entries => Object.freeze(Object.fromEntries(
  Object.entries(entries).map(([key, value]) => [key, Object.freeze(value)])));

export const MODULE_DISABLED = 'trading_module_disabled';

export const TRADING_READINESS = table({
  ready: { label: 'Ready', tone: 'good', detail: 'The Trading module is enabled and this account can read it.' },
  disabled: { label: 'Not enabled', tone: 'warn', detail: 'The Trading module is installed but not enabled on this instance.' },
  not_installed: { label: 'Not installed', tone: 'neutral', detail: 'The Trading module is not installed on this instance.' },
  forbidden: { label: 'No permission', tone: 'warn', detail: 'The signed-in account does not have permission to read or decide Trading data.' },
  unreachable: { label: 'Unreachable', tone: 'bad', detail: 'The control plane did not answer. Check that it is running, then refresh.' },
  unknown: { label: 'Not known', tone: 'neutral', detail: 'Trading has not been checked, or its answer did not say whether the module is ready.' },
});

/** The readiness a Trading result shows. Use the result of `tradingSummary`: another read can be
 * refused for a reason of its own, which says nothing certain about the module. */
export function tradingReadiness(result) {
  if (!result || typeof result !== 'object') return 'unknown';
  if (result.ok === true) return 'ready';
  if (result.ok !== false) return 'unknown';
  // 502 and 504 come from a proxy in front of a control plane that is not answering.
  if (result.status === null || [502, 503, 504].includes(result.status)) return 'unreachable';
  if (result.status === 403) return 'forbidden';
  if (result.status === 409 && result.code === MODULE_DISABLED) return 'disabled';
  // Only a missing route answers 404 without a code. With one, a record is missing instead.
  if (result.status === 404 && result.code == null) return 'not_installed';
  return 'unknown';
}

const REFUSALS = Object.freeze({
  // The module, the caller and the request.
  trading_module_disabled: TRADING_READINESS.disabled.detail,
  live_execution_refused: 'Live execution was refused. Only paper and dry-run modes exist.',
  mode_invalid: 'That mode does not exist. Only paper and dry-run modes exist.',
  scenario_unknown: 'That preview scenario does not exist on this instance.',
  unauthorized: 'The session has expired or was revoked. Reconnect to continue.',
  forbidden: TRADING_READINESS.forbidden.detail,
  owner_route_denied: 'Only the instance owner may make this decision.',
  outside_delegation: 'This request is outside the owner’s written delegation rule; the owner has been asked.',
  already_decided: 'Another delegated request already decided this proposal. Refresh to see its state.',
  trading_data_kind_unknown: 'No decision exists for this kind of Trading data proposal.',
  not_applied: 'The recorded decision was closed without running the build.',
  not_found: 'The record was not found, or this account cannot see it.',
  conflict: 'The request conflicts with the current state. Refresh before trying again.',
  invalid: 'The request was refused as invalid.',
  invalid_request: 'The request was refused as invalid. Check the fields, then try again.',
  invalid_state: 'The record is not in a state that allows this. Refresh before trying again.',
  // Decisions.
  restore_hold: 'Control state is held after a restore, so Trading data decisions are disabled.',
  restore_hold_active: 'Control state is held after a restore, so Trading data decisions are disabled.',
  idempotency_conflict: 'That command identifier was already used for a different decision.',
  idempotency_key_reused: 'That command identifier was already used for a different proposal.',
  build_in_progress: 'A build is already running. Wait for it to finish.',
  outcome_unknown: 'An earlier command stopped without recording its outcome. Read the reconciliation before deciding again.',
  digest_mismatch: 'The digest does not match the stored record. Refresh and review it again.',
  stale_digest: 'The record changed after it was shown. Refresh and review it again.',
  proposal_digest_stale: 'The digest does not match the stored proposal. Refresh and review it again.',
  proposal_not_pending: 'The proposal was already decided or withdrawn.',
  proposal_kind_mismatch: 'This decision does not apply to that kind of proposal.',
  proposal_not_yours: 'Only the proposer may withdraw a proposal.',
  proposal_invalid: 'The proposed values were refused as invalid.',
  proposal_unknown: 'The proposal was not found.',
  review_item_unknown: 'The review item was not found.',
  review_not_recorded: 'The decision could not be written to the review log.',
  // Data and reads.
  data_not_configured: 'The operator has not configured research data.',
  data_config_invalid: 'The research data configuration is unsafe or invalid.',
  connector_not_configured: 'The operator has not configured a security master source.',
  security_unknown: 'The security was not found.',
  policy_unknown: 'No built-in or approved policy has that reference.',
  policy_digest_mismatch: 'The policy content does not match the digest in its reference.',
  policy_ref_required: 'A policy reference or a plan pin digest is required for this read.',
  policy_unpinned: 'No owner-approved policy has the pinned digest.',
  policy_is_resolver_default: 'The plan pins the built-in default policy, not one the owner approved.',
  accept_assumed_not_planned: 'The request differs from the locked plan on whether assumed values are accepted.',
  plan_unreadable: 'The locked Trading plan cannot be read.',
  plan_seal_unreadable: 'The sealed windows cannot be read, so every dated read is refused.',
  sealed_window_refused: 'That date is inside a window the locked plan seals, so the read was refused.',
  cursor_moved: 'The data changed during the read. Refresh to read it again.',
  cursor_unstable: 'The data kept changing during the read. Try again.',
  archive_not_configured: 'The operator has not configured a vendor archive.',
  archive_missing: 'The configured vendor archive folder does not exist on the server.',
  archive_unreadable: 'The server cannot list the configured vendor archive.',
  manifest_missing: 'The vendor archive has no manifest to verify against.',
  archive_status_busy: 'Another archive status read is running. Try again later.',
});
export const TRADING_REFUSAL_CODES = Object.freeze(Object.keys(REFUSALS));

/** Fixed text for a refusal code. An unlisted code is shown by name only if it is well formed. */
export function tradingRefusalText(code) {
  const known = own(REFUSALS, code);
  if (known) return known;
  return typeof code === 'string' && CODE.test(code) ? `Trading refused the request (${code}).` : 'Trading refused the request.';
}

const STATUS_TEXT = Object.freeze({
  400: REFUSALS.invalid, 401: REFUSALS.unauthorized, 403: TRADING_READINESS.forbidden.detail,
  404: TRADING_READINESS.not_installed.detail, 409: REFUSALS.conflict, 422: REFUSALS.invalid_request,
});
/** Fixed text for a failed Trading result, or null for a successful one. Pass `command: true` for
 * a decision: if no reply arrived, it may still have been recorded. */
export function tradingFailureText(result, { command = false } = {}) {
  if (result?.ok === true) return null;
  if (command && result?.sent === false) return 'The decision was not sent. Reconnect, then try again.';
  if (command && (result?.status == null || result.status >= 500)) {
    return 'The outcome of this decision is unknown. Refresh and read the record before trying again.';
  }
  if (result?.code != null) return tradingRefusalText(result.code);
  if (tradingReadiness(result) === 'unreachable') return TRADING_READINESS.unreachable.detail;
  return STATUS_TEXT[result?.status] ?? 'The Trading request failed. Refresh to try again.';
}

export const TRADING_POSTURE = Object.freeze({
  badges: Object.freeze([
    Object.freeze({ key: 'research_only', label: 'Research only', tone: 'neutral' }),
    Object.freeze({ key: 'paper_only', label: 'Paper only', tone: 'neutral' }),
    Object.freeze({ key: 'no_broker', label: 'No broker connection', tone: 'neutral' }),
  ]),
  summary: 'Trading is for research and paper simulation only. It has no broker connection and cannot place live orders.',
});

const surface = (group, label, route, evidence, description, paged = true) => ({ group, label, route, evidence, description, paged });
/** The overview, preview and inspection reads, keyed by bridge method. */
export const TRADING_SURFACES = table({
  tradingSummary: surface('overview', 'Summary', '/trading/summary', 'instance',
    'Installed packages, vendor data freshness, paper posture and kill switch state.', false),
  tradingPreview: surface('preview', 'Dry-run preview', '/trading/preview', 'synthetic',
    'Target weights, risk, turnover and cost for a named synthetic scenario. It makes no order.'),
  tradingInspectDiagnosticsPrereg: surface('diagnostics', 'Pre-registration', '/trading/inspect/diagnostics/prereg', 'synthetic',
    'The illustrative pre-registration that the timing and persistence views use.'),
  tradingInspectDiagnosticsTimingIc: surface('diagnostics', 'Timing IC', '/trading/inspect/diagnostics/timing-ic', 'synthetic',
    'Rank information coefficient by lead, beside random rankings.'),
  tradingInspectDiagnosticsPersistence: surface('diagnostics', 'Persistence', '/trading/inspect/diagnostics/persistence', 'synthetic',
    'Information coefficient, turnover, cost and break-even of each objective.'),
  tradingInspectEvaluation: surface('evaluation', 'Evaluation', '/trading/inspect/evaluation', 'synthetic',
    'Evaluation record of a scored panel: fixed views, factor controls and cohorts. It gives no verdict.'),
  tradingInspectStress: surface('evaluation', 'Stress', '/trading/inspect/stress', 'synthetic',
    'Resampled paths and injected faults run through the reference engine.'),
  tradingInspectParity: surface('evaluation', 'Parity', '/trading/inspect/parity', 'synthetic',
    'Training forecasts against serving forecasts of the built-in models. It gives no verdict.'),
  tradingInspectShiftbench: surface('evaluation', 'Shift benchmark', '/trading/inspect/shiftbench', 'synthetic',
    'What each contestant loses by adapting when nothing has shifted. It gives no verdict.'),
  tradingInspectTournamentSeasons: surface('tournament', 'Paper seasons', '/trading/inspect/tournament/seasons', 'paper',
    'The paper seasons recorded on this instance.'),
  tradingInspectTournamentRankings: surface('tournament', 'Season rankings', '/trading/inspect/tournament/seasons/{season_id}', 'paper',
    'One paper season: its verified record and its contestants by mean daily score. It decides nothing.'),
});
export const TRADING_EVIDENCE = table({
  instance: { label: 'This instance', tone: 'neutral' },
  synthetic: { label: 'Synthetic data', tone: 'warn' },
  paper: { label: 'Paper record', tone: 'neutral' },
});

/** Security master proposal states, by the server's `status`. */
const PROPOSAL_STATUS = table({
  proposed: { label: 'Waiting for the owner', tone: 'warn' },
  approved: { label: 'Approved', tone: 'good' },
  succeeded: { label: 'Build succeeded', tone: 'good' },
  failed: { label: 'Build failed', tone: 'bad' },
  rejected: { label: 'Rejected', tone: 'neutral' },
  withdrawn: { label: 'Withdrawn', tone: 'neutral' },
  outcome_unknown: { label: 'Outcome unknown', tone: 'bad' },
});
const UNKNOWN_STATUS = Object.freeze({ label: 'Unrecognised state', tone: 'neutral' });
export const secmasterProposalStatus = status => own(PROPOSAL_STATUS, status) ?? UNKNOWN_STATUS;

const PROPOSAL_KINDS = Object.freeze({ build: 'Build', policy: 'Final-return policy', resolution: 'Review resolution' });
export const secmasterProposalKind = kind => own(PROPOSAL_KINDS, kind) ?? 'Unrecognised proposal';

/** The owner's security master decisions, keyed by bridge method. */
export const SECMASTER_DECISIONS = table({
  tradingRunBuild: { label: 'Run build', tone: 'warn', kind: 'build',
    detail: 'Ingests the proposed sources, then rebuilds the security master. It can take minutes.' },
  tradingApprovePolicy: { label: 'Approve policy', tone: 'good', kind: 'policy',
    detail: 'Approves this final-return policy, so experiments can cite it.' },
  tradingResolveReviewItem: { label: 'Resolve item', tone: 'good', kind: null,
    detail: 'Records your own resolution. It takes effect from now and never changes the past.' },
  tradingApproveResolution: { label: 'Approve resolution', tone: 'good', kind: 'resolution',
    detail: 'Records the proposed resolution. It takes effect from now and never changes the past.' },
  tradingRejectProposal: { label: 'Reject', tone: 'bad', kind: null,
    detail: 'Closes the proposal without acting on it.' },
});

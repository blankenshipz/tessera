// Words and states shared by every Trading screen. Pure: no DOM, no Node APIs and no imports,
// so the Electron renderer and a browser load the same file. Nothing here grants anything.
const CODE = /^[a-z0-9_]{1,64}$/;
const own = (table, key) => (typeof key === 'string' && Object.hasOwn(table, key) ? table[key] : null);
const table = entries => Object.freeze(Object.fromEntries(
  Object.entries(entries).map(([key, value]) => [key, Object.freeze(value)])));

export const MODULE_DISABLED = 'trading_module_disabled';

export const TRADING_READINESS = table({
  ready: { label: 'Ready', tone: 'good', detail: 'Market data is set up and a Trading plan is locked.' },
  setup: { label: 'Setup needed', tone: 'neutral', detail: 'Trading is enabled, but its setup is not complete.' },
  disabled: { label: 'Not enabled', tone: 'warn', detail: 'The Trading module is installed but not enabled on this instance.' },
  not_installed: { label: 'Not installed', tone: 'neutral', detail: 'The Trading module is not installed on this instance.' },
  forbidden: { label: 'No permission', tone: 'warn', detail: 'The signed-in account does not have permission to read or decide Trading data.' },
  unreachable: { label: 'Unreachable', tone: 'bad', detail: 'The control plane did not answer. Check that it is running, then refresh.' },
  unknown: { label: 'Not known', tone: 'neutral', detail: 'Trading has not been checked, or its answer could not be used.' },
});

/** What each part of the setup is, by what the summary reports. `next` is empty when nothing is
 * left to do. Only what the summary says counts; nothing is assumed to be set up. */
const DATA_GUIDE = 'The steps are in the “Research data” guide of the Tessera documentation (docs/research-data.md).';
const PLAN_GUIDE = 'The steps are in the “Trading module” guide of the Tessera documentation (docs/trading-module-v1.md).';
const MARKET_DATA = table({
  configured: { done: true, value: 'Set up', next: '' },
  no_source: { done: false, value: 'No Trading source yet', next: `Market data sources are added on the server by its owner. ${DATA_GUIDE}` },
  not_configured: { done: false, value: 'Not set up yet', next: `Market data is set up on the server by its owner, not in this app. ${DATA_GUIDE}` },
  invalid: { done: false, value: 'Settings cannot be used', next: `The market data settings on the server are unsafe or invalid. The server’s owner corrects them there. ${DATA_GUIDE}` },
  unknown: { done: false, value: 'Not known', next: 'The server did not say whether market data is set up. Refresh to ask again.' },
});
const PLAN = table({
  locked: { done: true, value: 'Locked', next: '' },
  none: { done: false, value: 'None (data-only mode)', next: `When a strategy is ready to test, lock an experiment plan with a Trading section. The owner then selects it in the Trading module’s settings. ${PLAN_GUIDE}` },
  no_trading_extension: { done: false, value: 'The selected plan has no Trading section', next: `The owner selects a locked plan that has a Trading section in the Trading module’s settings. ${PLAN_GUIDE}` },
  unreadable: { done: false, value: 'The selected plan cannot be read', next: 'It may have been replaced by a newer version. The owner selects the current locked plan in the Trading module’s settings.' },
  unknown: { done: false, value: 'Not known', next: 'The server did not say whether a plan is locked. Refresh to ask again.' },
});
const SWITCH = table({
  engaged: { value: 'Engaged', next: '' },
  disengaged: { value: 'Not engaged', next: '' },
  not_configured: { value: 'Not reported here', next: 'It only stops simulated paper actions. Whoever runs the server can check it there.' },
  unknown: { value: 'Not known', next: 'Its state could not be read. Whoever runs the server can check it there.' },
});
const record = value => (value !== null && typeof value === 'object' && !Array.isArray(value) ? value : {});

// An answer that does not say is not the same as a part that is missing.
const partState = (part, unknown) => (part.done ? 'done' : part === unknown ? 'unknown' : 'missing');

/** What is set up and what is missing, from a Trading summary. `ready` needs both market data and
 * a locked plan. Without a plan the module can only load data, which is its data-only mode. */
export function tradingSetup(summary) {
  const value = record(summary); const vendor = record(value.vendor_data); const plan = record(value.posture).plan;
  const sources = Array.isArray(vendor.sources) ? vendor.sources.filter(item => record(item).configured === true).length : 0;
  const data = vendor.config === 'configured' && !sources ? MARKET_DATA.no_source : own(MARKET_DATA, vendor.config) ?? MARKET_DATA.unknown;
  const chosen = own(PLAN, plan) ?? PLAN.unknown; const stop = own(SWITCH, record(value.kill_switch).state) ?? SWITCH.unknown;
  const dataOnly = plan === 'none'; const ready = data.done && chosen.done;
  const dataState = partState(data, MARKET_DATA.unknown); const planState = partState(chosen, PLAN.unknown);
  const named = state => [...(dataState === state ? ['market data'] : []), ...(planState === state ? ['a locked Trading plan'] : [])].join(' and ');
  const missing = named('missing'); const unknown = named('unknown');
  return {
    ready, dataOnly,
    detail: ready ? TRADING_READINESS.ready.detail :
      `${dataOnly ? 'Trading runs in data-only mode: data can be loaded, but nothing that needs a plan can run. ' : ''}${[missing && `Still needed: ${missing}.`, unknown && `Not known: ${unknown}.`].filter(Boolean).join(' ')}`,
    items: [
      { key: 'module', label: 'Trading module', state: 'done', value: 'Enabled', next: '' },
      { key: 'data', label: 'Market data', state: dataState, next: data.next,
        value: data.done ? `${data.value} (${sources} ${sources === 1 ? 'source' : 'sources'})` : data.value },
      { key: 'plan', label: 'Trading plan', state: planState, value: chosen.value, next: chosen.next },
      { key: 'kill_switch', label: 'Kill switch', state: 'optional', value: stop.value, next: stop.next },
    ],
  };
}

/** The refusal that every market data read of this instance would give, or null. */
export const DATA_SETUP = table({
  data_not_configured: { title: 'Market data is not set up yet', next: MARKET_DATA.not_configured.next,
    detail: 'The security master, proposals, lookup and vendor archive all read market data, and this server has none yet.' },
  data_config_invalid: { title: 'Market data settings cannot be used', next: MARKET_DATA.invalid.next,
    detail: 'The security master, proposals, lookup and vendor archive cannot be read until the settings are corrected.' },
});
export function tradingDataProblem(summary) {
  const { config } = record(record(summary).vendor_data);
  return config === 'not_configured' ? 'data_not_configured' : config === 'invalid' ? 'data_config_invalid' : null;
}

const ISSUES = Object.freeze({
  data_not_configured: 'Market data is not set up yet', data_invalid: 'The market data settings cannot be used',
  plan_none: 'No Trading plan is selected, so the module runs in data-only mode',
  plan_no_trading_extension: 'The selected plan has no Trading section', plan_unreadable: 'The selected Trading plan cannot be read',
  kill_switch_not_configured: 'The kill switch state is not reported here', kill_switch_unknown: 'The kill switch state could not be read',
  kill_switch_engaged: 'The kill switch is engaged, so simulated paper actions are refused',
  plugin_failed: 'An extension failed to load', connector_unavailable: 'The package for a data source is not installed',
  archive_missing: 'The archive folder does not exist', archive_unreadable: 'The archive folder cannot be read',
  archive_manifest_missing: 'The archive has no manifest',
});
/** The issues in plain words, with an honest count. Anything not marked as information is a warning. */
export function tradingIssues(summary) {
  const value = record(summary); const issues = Array.isArray(value.issues) ? value.issues.map(record) : [];
  const lines = issues.map(({ severity, code, subject }) => {
    const text = own(ISSUES, code) ?? (typeof code === 'string' && CODE.test(code) ? code.charAt(0).toUpperCase() + code.slice(1).replaceAll('_', ' ') : 'Unrecognised issue');
    // The parts of the summary itself are already named by the sentence.
    const about = typeof subject === 'string' && subject && !['vendor_data', 'posture', 'kill_switch'].includes(subject) ? ` (${subject})` : '';
    return { warning: severity !== 'info', text: `${severity === 'info' ? 'Note' : 'Warning'}: ${text}${about}` };
  });
  const warnings = lines.filter(line => line.warning).length; const notes = lines.length - warnings;
  const count = (total, name) => (total ? [`${total} ${name}${total === 1 ? '' : 's'}`] : []);
  const label = [...count(warnings, 'warning'), ...count(notes, 'note')].join(', ');
  const unexplained = !lines.length && value.health !== 'ok';
  return { label: label || (unexplained ? 'Needs attention' : 'None'), tone: warnings || unexplained ? 'warn' : 'neutral', lines: lines.map(line => line.text) };
}

/** The readiness a Trading result shows. Use the result of `tradingSummary`: another read can be
 * refused for a reason of its own, which says nothing certain about the module. */
export function tradingReadiness(result) {
  if (!result || typeof result !== 'object') return 'unknown';
  if (result.ok === true) return tradingSetup(result.value).ready ? 'ready' : 'setup';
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
  outside_delegation: 'The delegation or the involvement level does not cover this proposal, so it waits for the owner.',
  already_decided: 'Another delegated request already named this proposal.',
  trading_data_kind_unknown: 'No decision exists for this kind of proposal.',
  not_applied: 'The recorded decision was closed without running the build.',
  review_item_unknown: 'The review item was not found.',
  review_not_recorded: 'The decision could not be written to the review log.',
  // Data and reads.
  data_not_configured: 'Market data is not set up yet. The server’s owner sets it up on the server.',
  data_config_invalid: 'The research data configuration is unsafe or invalid.',
  connector_not_configured: 'No security master source is set up yet. The server’s owner adds one on the server.',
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
  archive_not_configured: 'No vendor archive is set up yet. The server’s owner adds one on the server.',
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

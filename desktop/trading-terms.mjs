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
  unusable: { done: false, value: 'No usable source', next: `The server’s owner corrects this on the server. ${DATA_GUIDE}` },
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

/** Why none of the configured sources can be used, or an empty text when one can. A server that
 * does not report whether a source is available or has a problem says nothing against it. */
function sourceBlockers(sources) {
  if (sources.some(item => item.available !== false && item.problem == null)) return '';
  // The licence of a package that is not installed is unknown, so its custody problem says nothing.
  const reasons = sources.map(item => `${issueText(item.available === false ? 'connector_unavailable' : item.problem)}${typeof item.connector_id === 'string' && item.connector_id ? ` (${item.connector_id})` : ''}`);
  return [...new Set(reasons)].join('; ');
}

/** What is set up and what is missing, from a Trading summary. `ready` needs both market data and
 * a locked plan. Without a plan the module can only load data, which is its data-only mode. */
export function tradingSetup(summary) {
  const value = record(summary); const vendor = record(value.vendor_data); const plan = record(value.posture).plan;
  const sources = Array.isArray(vendor.sources) ? vendor.sources.map(record).filter(item => item.configured === true) : [];
  const blockers = vendor.config === 'configured' ? sourceBlockers(sources) : '';
  const data = vendor.config === 'configured' && !sources.length ? MARKET_DATA.no_source : blockers ? MARKET_DATA.unusable : own(MARKET_DATA, vendor.config) ?? MARKET_DATA.unknown;
  const chosen = own(PLAN, plan) ?? PLAN.unknown; const stop = own(SWITCH, record(value.kill_switch).state) ?? SWITCH.unknown;
  const dataOnly = plan === 'none'; const ready = data.done && chosen.done;
  const dataState = partState(data, MARKET_DATA.unknown); const planState = partState(chosen, PLAN.unknown);
  const named = state => [...(dataState === state ? ['market data'] : []), ...(planState === state ? ['a locked Trading plan'] : [])].join(' and ');
  const missing = named('missing'); const unknown = named('unknown');
  return {
    ready, dataOnly,
    detail: ready ? TRADING_READINESS.ready.detail :
      `${dataOnly ? 'Trading runs in data-only mode: data can be loaded, but nothing that needs a plan can run. ' : ''}${[missing && `Still needed: ${missing}.`, blockers && `${blockers}.`, unknown && `Not known: ${unknown}.`].filter(Boolean).join(' ')}`,
    items: [
      { key: 'module', label: 'Trading module', state: 'done', value: 'Enabled', next: '' },
      { key: 'data', label: 'Market data', state: dataState, next: data.next,
        value: data.done ? `${data.value} (${sources.length} ${sources.length === 1 ? 'source' : 'sources'})` : blockers ? `${data.value}. ${blockers}` : data.value },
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
  custody_tier_mismatch: 'The data class set for a data source does not match its licence, so it cannot be used',
  archive_missing: 'The archive folder does not exist', archive_unreadable: 'The archive folder cannot be read',
  archive_manifest_missing: 'The archive has no manifest',
});
function issueText(code) {
  return own(ISSUES, code) ?? (typeof code === 'string' && CODE.test(code) ? code.charAt(0).toUpperCase() + code.slice(1).replaceAll('_', ' ') : 'Unrecognised issue');
}
/** The issues in plain words, with an honest count. Anything not marked as information is a warning. */
export function tradingIssues(summary) {
  const value = record(summary); const issues = Array.isArray(value.issues) ? value.issues.map(record) : [];
  const lines = issues.map(({ severity, code, subject }) => {
    const text = issueText(code);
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

// -- risk and regime guardrails ------------------------------------------------------------

const NOT_RECORDED = 'Not recorded';
const LIMIT_STATES = Object.freeze({ not_configured: 'Not configured', owner_only: 'Owner only', unreadable: 'Unreadable' });
const PLAN_STATES = Object.freeze({ no_plan: 'Not planned', owner_only: 'Owner only', unreadable: 'Unreadable' });
const PAPER_STATES = Object.freeze({
  no_paper_runs: 'No paper run is recorded on this instance yet.',
  data_not_configured: 'Market data is not set up yet, so there is no paper record to show.',
  config_invalid: 'The market data settings on the server cannot be used, so the paper record cannot be read.',
  not_installed: 'A package that the paper record needs is not installed on this instance',
  refused: 'The paper record was refused and is not shown',
});
const LIMITS = Object.freeze([['Drawdown cap', 'drawdown_cap'], ['Max position weight', 'max_position_weight'], ['Planned gross exposure', 'max_gross_exposure'],
  ['Max net exposure', 'max_net_exposure'], ['Max daily turnover', 'max_daily_turnover']]);
const finite = value => typeof value === 'number' && Number.isFinite(value);
const words = value => (typeof value === 'string' && value ? value : NOT_RECORDED);
const whole = value => (finite(value) ? String(value) : NOT_RECORDED);
const percent = value => (finite(value) ? `${Number((value * 100).toPrecision(6))}%` : NOT_RECORDED);
const codeWords = value => (typeof value === 'string' && CODE.test(value) ? value.charAt(0).toUpperCase() + value.slice(1).replaceAll('_', ' ') : NOT_RECORDED);

function limitText(value) {
  const { state, value: limit } = record(value);
  if (state !== 'configured') return own(LIMIT_STATES, state) ?? NOT_RECORDED;
  return finite(limit) ? `${percent(limit)} of equity` : NOT_RECORDED;
}
function planText(value) {
  const { state, start, end, test_years: years } = record(value);
  if (state !== 'planned') return own(PLAN_STATES, state) ?? NOT_RECORDED;
  if (!start || !end) return NOT_RECORDED;
  return `${words(start)} to ${words(end)}${Array.isArray(years) && years.length ? `, test years ${years.map(whole).join(', ')}` : ''}`;
}
function paperMessage({ state, problem }) {
  if (state === 'ok') return null;
  const text = own(PAPER_STATES, state) ?? 'The paper record reported an unrecognised state, so it is not shown.';
  if (text.endsWith('.')) return text;
  return `${text}${typeof problem === 'string' && /^[A-Za-z0-9_.-]{1,64}$/.test(problem) ? ` (${problem})` : ''}.`;
}

/** Whose drawdown is shown: the worst of every contestant's latest check. */
function checkText({ contestant_id: contestant, contestants_checked: checked, contestants_without_drawdown: missing }) {
  if (!finite(checked)) return words(contestant);
  const count = `${checked} contestant${checked === 1 ? '' : 's'} checked${finite(missing) && missing > 0 ? `, ${missing} without a drawdown` : ''}`;
  return `${typeof contestant === 'string' && contestant ? contestant : 'Contestant not recorded'} (${count})`;
}
/** The server's own word first. A drawdown at the cap is a breach too. */
const capBreached = ({ breached, headroom }) => (typeof breached === 'boolean' ? breached : finite(headroom) && headroom <= 0);

/** The guardrails card as [label, text] rows, or null for an answer that cannot be used. A value
 * that was not reported is named as such and never becomes a number. Without a usable paper run,
 * `paperMessage` replaces every paper row. */
export function tradingRiskRegime(answer) {
  const { guardrails, latest_paper_run: latest, walk_forward_plan: plan } = record(answer);
  if (record(guardrails) !== guardrails || record(latest) !== latest) return null;
  const guardrailRows = [
    ['Execution', codeWords(guardrails.execution)], ['Live execution', codeWords(record(guardrails.live_execution).status)],
    ['Kill switch', (own(SWITCH, record(guardrails.kill_switch).state) ?? SWITCH.unknown).value],
    ...LIMITS.map(([label, name]) => [label, limitText(guardrails[name])]), ['Walk-forward plan', planText(plan)],
  ];
  const message = paperMessage(latest);
  if (message) return { guardrailRows, paperMessage: message, paperRows: [], paperNotes: [] };
  const coverage = record(latest.coverage); const drawdown = record(latest.drawdown); const seen = drawdown.state === 'recorded';
  const { scored_days: scored, scheduled_days: scheduled, scored_share: share, first_scored_day: first, last_scored_day: last } = coverage;
  const skipped = latest.unreadable_seasons;
  return { guardrailRows, paperMessage: null,
    paperRows: [
      ['Season', words(latest.season_id)], ['Last recorded', words(latest.last_recorded_at)],
      ['Sessions scored', finite(scored) && finite(scheduled) ? `${scored} of ${scheduled} scheduled${finite(share) ? ` (${percent(share)})` : ''}` : NOT_RECORDED],
      ['Void sessions', whole(coverage.void_days)], ['Scored period', first && last ? `${words(first)} to ${words(last)}` : NOT_RECORDED],
      ['Regimes covered', whole(record(latest.regimes).regimes_covered)],
      ['Worst drawdown check', seen || finite(drawdown.contestants_checked) ? checkText(drawdown) : NOT_RECORDED],
      ['Drawdown', seen ? percent(drawdown.drawdown) : NOT_RECORDED], ['Drawdown cap of the run', percent(drawdown.drawdown_cap)],
      ['Drawdown headroom', seen ? `${percent(drawdown.headroom)}${capBreached(drawdown) ? ' (cap breached)' : ''}` : NOT_RECORDED],
    ],
    paperNotes: [
      ...(finite(skipped) && skipped > 0 ? [`Paper seasons that could not be read: ${skipped}. One of them could be newer than this one.`] : []),
      ...(latest.truncated === true ? ['There are more paper seasons than were checked, so a newer one could exist.'] : []),
    ] };
}

/** Why the guardrails could not be read. An older server has no such route. */
export function tradingRiskRegimeFailure(result) {
  return result?.status === 404 && result.code == null ? 'Risk and regime guardrails are unavailable: this server does not provide them.'
    : `Risk and regime guardrails are unavailable. ${tradingFailureText(result)}`;
}

// -- promotion readiness -------------------------------------------------------------------

const PROMOTION = Object.freeze({ eligible: 'Eligible on the paper record', blocked: 'Blocked', not_determined: 'Not determined' });
const PROMOTION_TONES = Object.freeze({ eligible: 'good', blocked: 'warn', not_determined: 'neutral' });
const PROMOTION_MODES = Object.freeze({ data_only: 'Data only, without a Trading plan', paper: 'Paper, with a locked Trading plan', not_determined: 'Not determined' });
const GATE_STATES = Object.freeze({ passed: 'Passed', failed: 'Failed', not_recorded: 'Not recorded', not_determined: 'Not determined' });
const GATES = Object.freeze([['Primary comparison', 'primary_comparison'], ['Coverage', 'coverage'], ['Scored sessions', 'scored_sessions'],
  ['Drawdown', 'drawdown'], ['Stop monitors', 'stop_monitors'], ['Planned test', 'planned_test']]);
const records = value => (Array.isArray(value) ? value.filter(item => record(item) === item) : []);
const sentence = value => (typeof value === 'string' ? value.slice(0, 300) : '');

/** The state first, then its figures, the server's own sentence and when a monitor result was recorded. A gate
 * the answer leaves out is not recorded. */
function gateText(gate) {
  const { gate: name, state, value, required, detail, recorded_at: at } = record(gate);
  const figures = name === 'coverage' && finite(value) && finite(required) ? `${percent(value)}, ${percent(required)} needed.`
    : name === 'drawdown' && finite(value) ? `${percent(value)}, cap ${percent(required).toLowerCase()}.` : '';
  return [`${own(GATE_STATES, state) ?? NOT_RECORDED}.`, figures, sentence(detail), typeof at === 'string' && at ? `Result recorded ${at.slice(0, 40)}.` : ''].filter(Boolean).join(' ');
}
function contestantView(item, overall) {
  const gates = records(item.gates); const found = GATES.map(([label, name]) => [label, gates.find(gate => gate.gate === name)]);
  const named = states => found.filter(([, gate]) => states(record(gate).state)).map(([label]) => label.toLowerCase()).join(', ');
  const failed = named(state => state === 'failed'); const open = named(state => state !== 'failed' && state !== 'passed');
  // Never better than its own gates or than the whole answer.
  const state = failed || item.state === 'blocked' ? 'blocked' : !open && item.state === 'eligible' && overall === 'eligible' ? 'eligible' : 'not_determined';
  const why = [failed && `failed: ${failed}`, open && `no usable record: ${open}`].filter(Boolean).join('; ');
  const name = sentence(item.label) || NOT_RECORDED;
  return { title: `${name}: ${PROMOTION[state]}${why ? ` (${why})` : state === 'eligible' ? '' : ' (every gate passed, but see the reasons above)'}`,
    rows: [['Contestant', words(item.contestant_id)], ...found.map(([label, gate]) => [label, gateText(gate)])] };
}

/** The promotion readiness card, or null for an answer that cannot be used. It says eligible only
 * when every part of the answer agrees. Without a usable season, `seasonMessage` replaces the
 * season's rows and contestants. */
export function tradingPromotionReadiness(answer) {
  const { posture, promotion, live_execution: live, live_approval: approval, latest_paper_season: season } = record(answer);
  if ([posture, promotion, season].some(part => record(part) !== part)) return null;
  const given = records(promotion.reasons).map(reason => sentence(reason.detail) || codeWords(reason.code));
  const sound = posture.state === 'paper' && season.state === 'ok' && season.promotable === true && season.unreadable_seasons === 0 && season.truncated === false
    && given.length === 0 && finite(season.contestants_eligible) && season.contestants_eligible > 0;
  const state = promotion.state === 'blocked' ? 'blocked' : promotion.state === 'eligible' && sound ? 'eligible' : 'not_determined';
  const reasons = given.length || state === 'eligible' ? given : ['The server gave no usable reason.'];
  const postureRows = [['Mode', own(PROMOTION_MODES, posture.state) ?? PROMOTION_MODES.not_determined], ['Live execution', codeWords(record(live).status)],
    ['Live approval', record(approval).state === 'none' ? 'None. Live execution is disabled; no live approval exists.' : NOT_RECORDED]];
  const view = { status: PROMOTION[state], tone: PROMOTION_TONES[state], reasons, postureRows };
  const message = paperMessage(season);
  if (message) return { ...view, seasonMessage: message, seasonRows: [], contestants: [], notes: [] };
  const { scored_days: scored, scheduled_days: scheduled, contestants_total: total, unreadable_seasons: skipped } = season;
  const contestants = records(season.contestants).map(item => contestantView(item, state));
  const counts = [['eligible', season.contestants_eligible], ['blocked', season.contestants_blocked], ['not determined', season.contestants_not_determined]];
  return { ...view, seasonMessage: null, contestants,
    seasonRows: [
      ['Season', words(season.season_id)], ['Last recorded', words(season.last_recorded_at)],
      ['Names a primary comparison', season.promotable === true ? 'Yes' : season.promotable === false ? 'No, so it promotes nothing' : NOT_RECORDED],
      ['Sessions scored', finite(scored) && finite(scheduled) ? `${scored} of ${scheduled} scheduled` : NOT_RECORDED],
      ['Contestants', finite(total) ? `${total}${counts.every(([, count]) => finite(count)) ? ` (${counts.map(([label, count]) => `${count} ${label}`).join(', ')})` : ''}` : NOT_RECORDED],
    ],
    notes: [
      ...(season.contestants_truncated === true ? [`Showing the first ${contestants.length} contestants${finite(total) ? ` of ${total}` : ''}.`] : []),
      ...(finite(skipped) && skipped > 0 ? [`Paper seasons that could not be read: ${skipped}. One of them could be newer than this one.`] : []),
      ...(season.truncated === true ? ['There are more paper seasons than were checked, so a newer one could exist.'] : []),
    ] };
}

/** Why the readiness could not be read. An older server has no such route. */
export function tradingPromotionReadinessFailure(result) {
  if (result?.unusable) return 'Promotion readiness is unavailable. The control plane did not return a usable record.';
  return result?.status === 404 && result.code == null ? 'Promotion readiness is unavailable: this server does not provide it.'
    : `Promotion readiness is unavailable. ${tradingFailureText(result)}`;
}
// -- recent paper activity -----------------------------------------------------------------

const SESSION_STATES = Object.freeze({ scored: 'Scored', void: 'Void', not_scored: 'Not scored' });
/** Said on the card itself, so that an entry is not read as a trade. */
export const PAPER_ACTIVITY_NOTE = 'From the ledger of the latest paper season. An entry is a forecast recorded for a session, not an order or a fill.';
export const PAPER_ACTIVITY_HEADS = Object.freeze({ activity: Object.freeze(['What happened', 'Session', 'Contestant', 'Recorded']),
  sessions: Object.freeze(['Session', 'State', 'Entries', 'Missed the cutoff', 'Contestants scored']) });
const has = value => typeof value === 'string' && value !== '';

/** The recent paper activity card, or null for an answer that cannot be used. A usable season has
 * both lists, so a missing one is never shown as an empty one. Without a usable season,
 * `seasonMessage` replaces the season's rows and lists. */
export function tradingPaperActivity(answer) {
  const { latest_paper_season: season } = record(answer);
  if (record(season) !== season || (season.state === 'ok' && !(Array.isArray(season.activity) && Array.isArray(season.sessions)))) return null;
  const message = paperMessage(season);
  if (message) return { seasonMessage: message, seasonRows: [], activity: [], sessions: [], notes: [] };
  const { scored_days: scored, scheduled_days: scheduled, activity_total: rows, sessions_total: days, unreadable_seasons: skipped } = season;
  // A record without a session or a contestant is about the whole season or session.
  const activity = records(season.activity).map(item => [sentence(item.detail) || codeWords(item.kind), has(item.trading_date) ? sentence(item.trading_date) : 'None',
    sentence(item.contestant) || (has(item.contestant_id) ? sentence(item.contestant_id) : 'None'), words(item.recorded_at)]);
  const sessions = records(season.sessions).map(item => [words(item.trading_date), own(SESSION_STATES, item.state) ?? NOT_RECORDED,
    whole(item.entries_committed), whole(item.missed_cutoffs), whole(item.contestants_scored)]);
  return { seasonMessage: null, activity, sessions,
    seasonRows: [
      ['Season', words(season.season_id)], ['Last recorded', words(season.last_recorded_at)], ['Contestants', whole(season.contestants_total)],
      ['Sessions scored', finite(scored) && finite(scheduled) ? `${scored} of ${scheduled} scheduled` : NOT_RECORDED], ['Void sessions', whole(season.void_days)],
      ['Entries before the cutoff', whole(season.entries_committed)], ['Entries that missed the cutoff', whole(season.missed_cutoffs)],
    ],
    notes: [
      ...(finite(rows) && rows > activity.length ? [`Showing the newest ${activity.length} of ${rows} records.`] : []),
      ...(finite(days) && days > sessions.length ? [`Showing the latest ${sessions.length} of ${days} sessions with a record.`] : []),
      ...(finite(skipped) && skipped > 0 ? [`Paper seasons that could not be read: ${skipped}. One of them could be newer than this one.`] : []),
      ...(season.truncated === true ? ['There are more paper seasons than were checked, so a newer one could exist.'] : []),
    ] };
}

/** Why the activity could not be read. An older server has no such route. */
export function tradingPaperActivityFailure(result) {
  if (result?.unusable) return 'Recent paper activity is unavailable. The control plane did not return a usable record.';
  return result?.status === 404 && result.code == null ? 'Recent paper activity is unavailable: this server does not provide it.'
    : `Recent paper activity is unavailable. ${tradingFailureText(result)}`;
}

// -- risk and guardrails: the active limits ------------------------------------------------

const POLICY_STATES = Object.freeze({ ...LIMIT_STATES, not_recorded: NOT_RECORDED });
const NOTICE_GROUPS = Object.freeze([['block', 'Blocks'], ['warning', 'Warnings'], ['info', 'Information']]);
/** The server's own sentence, with what it is about when the sentence does not name it. The advice
 * about a switch that is not reported is replaced, because it names a command of the server. */
function noticeText({ code, subject, detail }) {
  if (code === 'kill_switch_not_configured') return 'The kill switch state is not reported here. It only stops simulated paper actions. Whoever runs the server can check it there.';
  const text = sentence(detail) || codeWords(code);
  return has(subject) && !['vendor_data', 'posture', 'kill_switch'].includes(subject) ? `${text.replace(/\.$/, '')} (${sentence(subject)}).` : text;
}

/** The Risk & guardrails card, or null for an answer that cannot be used. A limit without a value is
 * named by its state and never becomes a number. A notice of an unknown severity is a warning. */
export function tradingRiskLimits(answer) {
  const { posture, guardrails, policy, notices, live_execution: live } = record(answer);
  if ([posture, guardrails, policy].some(part => record(part) !== part) || !Array.isArray(notices)) return null;
  const planRows = policy.state === 'configured' ? [['Locked plan', words(policy.experiment_id)], ['Plan digest', words(policy.digest)]]
    : [['Locked plan', own(POLICY_STATES, policy.state) ?? NOT_RECORDED]];
  const severity = item => (item.severity === 'block' || item.severity === 'info' ? item.severity : 'warning');
  const given = notices.map(record);
  return {
    rows: [
      ['Mode', own(PROMOTION_MODES, posture.state) ?? PROMOTION_MODES.not_determined], ['Execution', codeWords(posture.execution)], ['Live execution', codeWords(record(live).status)],
      ['Kill switch', (own(SWITCH, record(guardrails.kill_switch).state) ?? SWITCH.unknown).value],
      ...LIMITS.map(([label, name]) => [label, limitText(guardrails[name])]), ...planRows,
    ],
    notices: NOTICE_GROUPS.map(([name, label]) => ({ label, lines: given.filter(item => severity(item) === name).map(noticeText) })).filter(group => group.lines.length),
  };
}

/** Why the limits could not be read. An older server has no such route. */
export function tradingRiskLimitsFailure(result) {
  if (result?.unusable) return 'Risk & guardrails are unavailable. The control plane did not return a usable record.';
  return result?.status === 404 && result.code == null ? 'Risk & guardrails are unavailable: this server does not provide them.'
    : `Risk & guardrails are unavailable. ${tradingFailureText(result)}`;
}

// -- policy and change history -------------------------------------------------------------

export const POLICY_HISTORY_NOTE = 'The Trading policy in force and the stored changes of the module and its plans. When the kill switch was changed is not stored.';
const MAX_POLICY_CHANGES = 20;
const OWNER_ONLY = 'Shown to the owner only';
const MODULE_STATES = Object.freeze({ not_recorded: NOT_RECORDED, restricted: 'Not shown to this account', unreadable: 'Unreadable' });
const HISTORY_MESSAGES = Object.freeze({ restricted: 'This account may not read module changes, so none are shown.', unreadable: 'The stored changes could not be read.' });
const CHANGE_KINDS = Object.freeze({ module_enable: 'Enable the module', module_disable: 'Disable the module',
  module_configure: 'Change the module’s configuration or version', plan_lock: 'Trading plan version' });
const CHANGE_MODES = Object.freeze({ data_only: 'data only', plan: 'with a Trading plan' });
const CHANGE_STATUS = Object.freeze({ proposed: 'Proposed, not decided yet', approved: 'Approved', locked: 'Locked', rejected: 'Rejected', withdrawn: 'Withdrawn', superseded: 'Superseded' });
// The kind of account, which does not show that a person acted.
const CHANGE_ACTORS = Object.freeze({ human: 'Human account', agent: 'Agent account', system: 'System', unknown: 'Not known' });

function moduleRows({ state, enabled, revision, module_version: version, updated_at: at }) {
  if (state !== 'recorded') return [['Module', own(MODULE_STATES, state) ?? NOT_RECORDED]];
  return [['Module', enabled === true ? 'Enabled' : enabled === false ? 'Disabled' : NOT_RECORDED], ['Module revision', whole(revision)],
    ['Module version', words(version)], ['Module updated', words(at)]];
}
function changeRow({ at, kind, status, actor, actor_id: actorId, configured_mode: mode, experiment_id: experiment, version, digest }) {
  const sets = own(CHANGE_MODES, mode); const by = own(CHANGE_ACTORS, actor) ?? CHANGE_ACTORS.unknown;
  const plan = [has(experiment) && sentence(experiment), finite(version) && `version ${version}`, has(digest) && sentence(digest)].filter(Boolean).join(', ');
  return { plan, cells: [words(at), `${own(CHANGE_KINDS, kind) ?? codeWords(kind)}${sets ? ` (${sets})` : ''}`, own(CHANGE_STATUS, status) ?? codeWords(status),
    has(actorId) ? `${by} (${sentence(actorId)})` : by] };
}

/** The Policy & change history card, or null for an answer that cannot be used. A list that
 * contradicts its own state is not usable, so a missing change is never shown as no change.
 * `message` replaces the list. The plan column is there only when a change names a plan. */
export function tradingPolicyHistory(answer) {
  const { posture, policy, kill_switch: stop, module, history } = record(answer);
  if ([posture, policy, stop, module, history].some(part => record(part) !== part)) return null;
  const { state, plan_changes: plans, total, truncated, changes } = history;
  if (!['included', 'owner_only'].includes(plans) || !Array.isArray(changes) || changes.some(item => record(item) !== item)) return null;
  const recorded = state === 'recorded';
  if (recorded ? !changes.length || !finite(total) || total < changes.length : changes.length || !(state === 'none_recorded' || own(HISTORY_MESSAGES, state))) return null;
  const found = changes.slice(0, MAX_POLICY_CHANGES).map(changeRow); const named = found.some(({ plan }) => plan);
  const planRows = policy.state === 'configured' ? [['Active plan', words(policy.experiment_id)], ['Plan digest', words(policy.digest)]]
    : [['Active plan', policy.state === 'owner_only' ? OWNER_ONLY : own(POLICY_STATES, policy.state) ?? NOT_RECORDED]];
  // Without the plans, an empty list says nothing about them.
  const none = plans === 'included' ? 'No policy or configuration changes are recorded yet.' : 'No module changes are recorded yet.';
  return {
    rows: [['Mode', own(PROMOTION_MODES, posture.state) ?? PROMOTION_MODES.not_determined], ...planRows, ['Kill switch', (own(SWITCH, stop.state) ?? SWITCH.unknown).value], ...moduleRows(module)],
    message: recorded ? null : own(HISTORY_MESSAGES, state) ?? none,
    heads: ['When', 'Change', 'Status', 'By', ...(named ? ['Plan'] : [])],
    changes: found.map(({ cells, plan }) => (named ? [...cells, plan || 'None'] : cells)),
    notes: [
      ...(recorded && (truncated === true || total > found.length) ? [`Only the newest ${found.length} of ${total} changes are shown.`] : []),
      ...(plans === 'owner_only' ? ['Changes of Trading plans are shown to the owner only.'] : []),
    ],
  };
}

/** Why the history could not be read. An older server has no such route. Both codes of a disabled
 * module say the same here; the general text for the second one is about campaigns. */
export function tradingPolicyHistoryFailure(result) {
  if (result?.unusable) return 'Policy & change history is unavailable. The control plane did not return a usable record.';
  if (result?.status === 404 && result.code == null) return 'Policy & change history is unavailable: this server does not provide it.';
  const disabled = result?.status === 409 && result.code === 'module_disabled_on_server';
  return `Policy & change history is unavailable. ${disabled ? tradingRefusalText(MODULE_DISABLED) : tradingFailureText(result)}`;
}

// -- paper positions and exposure ----------------------------------------------------------

/** Said on the card itself, so that no book is read as an account and no mark as a price. */
export const EXPOSURE_NOTE = 'Simulated books of the latest paper season, never live positions. Quantities are in adjusted-tape units, not shares, and marks are recorded adjusted tape values, not prices. Each contestant has a separate book, so nothing is added up over them.';
export const EXPOSURE_HEADS = Object.freeze(['Symbol', 'Side', 'Quantity (adjusted-tape units)', 'Mark (adjusted tape value)', 'Notional', 'Cost basis']);
const UNAVAILABLE = 'Unavailable';
const SIDES = Object.freeze({ long: 'Long', short: 'Short' });
const BOOK_LIMIT_STATES = Object.freeze({ recorded: UNAVAILABLE, not_set: 'No limit set', owner_only: 'Owner only', not_recorded: UNAVAILABLE });
const BOOK_PROBLEMS = Object.freeze({
  day_folder_unreadable: 'its folder cannot be read',
  day_folder_too_large: 'its folder has too many files, so the newest day is not known',
  day_file_unreadable: 'the day file cannot be read',
  day_file_too_large: 'the day file is too large',
  day_record_damaged: 'the day file is not a completed paper day or does not match its own digest',
  day_record_foreign: 'the day file is of another season or contestant',
  day_not_committed: 'the season ledger has no committed entry for that session',
  book_invalid: 'the book in the day file is not usable',
});
const BOOK_FIGURES = Object.freeze(['gross_exposure', 'net_exposure', 'cash', 'equity']);
const count = value => Number.isSafeInteger(value) && value >= 0;
const orNull = value => value == null || finite(value);
/** A number with at most `digits` decimals. A small one keeps its first digits, so only 0 reads as 0. */
function figure(value, digits = 2) {
  if (!finite(value)) return UNAVAILABLE;
  const small = value !== 0 && Math.abs(value) < 10 ** -digits;
  return (value === 0 ? 0 : value).toLocaleString('en-US', small ? { maximumSignificantDigits: 3 } : { maximumFractionDigits: digits });
}
const usablePosition = item => record(item) === item && has(item.symbol) && own(SIDES, item.side) !== null && finite(item.quantity)
  && [item.mark, item.notional, item.cost_basis].every(orNull);
const usableLimit = item => record(item) === item && own(BOOK_LIMIT_STATES, item.state) !== null && [item.limit, item.used, item.headroom].every(orNull);
function usableBook(book) {
  if (record(book) !== book || !['recorded', 'no_paper_days', 'damaged'].includes(book.state)) return false;
  const { positions, positions_total: total } = book;
  return book.state !== 'recorded' || (book.price_basis === 'adjusted_tape' && Array.isArray(positions) && positions.every(usablePosition)
    && count(total) && total >= positions.length && (total === 0 || positions.length > 0)
    && BOOK_FIGURES.every(name => orNull(book[name])) && usableLimit(book.max_gross) && usableLimit(book.max_position_weight));
}
function bookLimitText({ state, limit, used, headroom }) {
  if (state === 'owner_only') return BOOK_LIMIT_STATES.owner_only;
  const share = value => (finite(value) ? percent(value) : UNAVAILABLE.toLowerCase());
  if (state === 'recorded' && finite(limit)) return `${percent(limit)} of equity, used ${share(used)}, headroom ${share(headroom)}${finite(headroom) && headroom < 0 ? ' (limit breached)' : ''}`;
  return state === 'not_set' && finite(used) ? `${BOOK_LIMIT_STATES.not_set}, used ${percent(used)} of equity` : BOOK_LIMIT_STATES[state];
}
function bookView(book) {
  const { state, positions_total: total, positions_without_mark: unmarked, unfinished_session: later } = book;
  const name = sentence(book.contestant) || sentence(book.contestant_id) || NOT_RECORDED;
  const session = has(book.session) ? ` (${sentence(book.session)})` : '';
  const started = has(later) ? `A later paper day (${sentence(later)}) was started but is not finished.` : '';
  if (state !== 'recorded') {
    const damaged = state === 'damaged'; const problem = own(BOOK_PROBLEMS, book.problem) ?? codeWords(book.problem).toLowerCase();
    return { title: `${name}: ${damaged ? 'Damaged record' : 'No paper days'}`, rows: [], positions: [], notes: started ? [started] : [],
      message: damaged ? `The newest paper day${session} cannot be used: ${problem}. No earlier day is shown in its place.` : 'No completed paper day is recorded for this contestant yet.' };
  }
  const positions = book.positions.map(item => [sentence(item.symbol), SIDES[item.side], figure(item.quantity, 4), figure(item.mark, 4), figure(item.notional), figure(item.cost_basis)]);
  return {
    title: `${name}: ${total === 0 ? 'No open paper positions' : `${total} open paper position${total === 1 ? '' : 's'}`}`,
    message: total === 0 ? 'No open paper positions.' : null, positions,
    rows: [
      ['Decided in session', words(book.session)], ['Marked in session', words(book.marked_session)], ['Open positions', String(total)],
      ['Gross exposure', figure(book.gross_exposure)], ['Net exposure', figure(book.net_exposure)], ['Cash', figure(book.cash)], ['Equity', figure(book.equity)],
      ['Max gross exposure', bookLimitText(book.max_gross)], ['Max position weight', bookLimitText(book.max_position_weight)],
      ...(has(book.record_digest) ? [['Record digest', sentence(book.record_digest)]] : []),
    ],
    notes: [
      ...(book.synthetic === true ? ['The prices of this book are synthetic.'] : []),
      ...(total > positions.length ? [`Showing the largest ${positions.length} of ${total} positions. The totals cover all of them.`] : []),
      ...(count(unmarked) && unmarked > 0 ? [`Positions without a recorded mark: ${unmarked}. Totals that need it are unavailable.`] : []),
      ...(started ? [`${started} This book is the one from before that day.`] : []),
    ],
  };
}

/** The Paper positions & exposure card, or null for an answer that cannot be used. One that does not
 * say that it is paper with live execution disabled is not usable, nor is a list that contradicts its
 * own count. A figure without a value is unavailable, never 0. `message` replaces the books. */
export function tradingExposure(answer) {
  const { mode, posture, live_execution: live, latest_paper_season: season } = record(answer);
  if (mode !== 'paper' || record(live).status !== 'disabled' || [posture, season].some(part => record(part) !== part)) return null;
  const rows = [['Mode', own(PROMOTION_MODES, posture.state) ?? PROMOTION_MODES.not_determined], ['Live execution', 'Disabled']];
  const message = paperMessage(season);
  if (message) return { rows, message, books: [], notes: [] };
  const { books, contestants_total: total, unreadable_seasons: skipped } = season;
  if (!Array.isArray(books) || !books.every(usableBook) || !count(total) || total < books.length || (total > 0 && !books.length)) return null;
  return {
    rows: [...rows, ['Season', words(season.season_id)], ['Last recorded', words(season.last_recorded_at)], ['Contestants', String(total)]],
    message: books.length ? null : 'No contestant has joined this season yet.',
    books: books.map(bookView),
    notes: [
      ...(total > books.length ? [`Showing the first ${books.length} of ${total} contestants.`] : []),
      ...(finite(skipped) && skipped > 0 ? [`Paper seasons that could not be read: ${skipped}. One of them could be newer than this one.`] : []),
      ...(season.truncated === true ? ['There are more paper seasons than were checked, so a newer one could exist.'] : []),
    ],
  };
}

/** Why the positions could not be read. An older server has no such route. Both codes of a disabled
 * module say the same here, as for the policy history. */
export function tradingExposureFailure(result) {
  if (result?.unusable) return 'Paper positions & exposure are unavailable. The control plane did not return a usable record.';
  if (result?.status === 404 && result.code == null) return 'Paper positions & exposure are unavailable: this server does not provide them.';
  const disabled = result?.status === 409 && result.code === 'module_disabled_on_server';
  return `Paper positions & exposure are unavailable. ${disabled ? tradingRefusalText(MODULE_DISABLED) : tradingFailureText(result)}`;
}

// -- paper order and execution health ------------------------------------------------------

/** Said on the card itself, so that no count is read as one of real orders. */
export const ORDER_HEALTH_NOTE = 'Simulated orders of the latest paper season, never live orders: none was sent anywhere, so this does not show how a real order would fill. Order and fill times are not recorded, so no latency is shown. Each contestant is counted alone, so nothing is added up over them.';
export const ABANDONED_HEADS = Object.freeze(['Session', 'Reason']);
const REASON_LENGTH = 500;
const DAY_PROBLEMS = Object.freeze({
  ...BOOK_PROBLEMS,
  day_folder_too_large: 'its folder has too many files',
  day_record_damaged: 'the day file is not a valid record of that day or does not match its own digest',
  day_orders_invalid: 'the orders in the day file are not usable',
  day_orders_too_many: 'the day file has too many orders to count',
});
const ORDER_OUTCOMES = Object.freeze(['filled', 'partially_filled', 'unfilled']);
const ORDER_SIDES = Object.freeze(['buys', 'sells']);
const UNRECORDED_ORDERS = Object.freeze(['skipped', 'blocked', 'rejected']);
const flag = value => typeof value === 'boolean';
const textOrNull = value => value == null || has(value);
const usableAbandoned = item => record(item) === item && has(item.session) && textOrNull(item.reason) && (item.reason_truncated == null || flag(item.reason_truncated));
/** The counts must agree with each other, and an order that a paper day cannot record has no count. */
function usableOrders(orders) {
  const sum = names => names.reduce((total, name) => total + orders[name], 0);
  return record(orders) === orders && ['submitted', ...ORDER_OUTCOMES, ...ORDER_SIDES].every(name => count(orders[name]))
    && sum(ORDER_OUTCOMES) === orders.submitted && sum(ORDER_SIDES) === orders.submitted && UNRECORDED_ORDERS.every(name => orders[name] == null);
}
function usableOrderContestant(item) {
  if (record(item) !== item || !['recorded', 'no_paper_days', 'not_read', 'damaged'].includes(item.state)) return false;
  if (item.state === 'damaged') return true;
  const { paper_days: days, abandoned_days: abandoned, recent_abandoned: recent } = item;
  // Without a count, there are days and none was read.
  const unread = (value, more) => value === null && more === true;
  if (!(item.state === 'not_read' ? unread(days, item.paper_days_truncated) : count(days)) || !(count(abandoned) || unread(abandoned, item.abandoned_days_truncated))
    || !flag(item.paper_days_truncated) || !flag(item.abandoned_days_truncated) || !Array.isArray(recent) || !recent.every(usableAbandoned)
    || recent.length > abandoned || (abandoned > 0 && !recent.length)) return false;
  if (item.state === 'not_read') return true;
  const daysOrNull = value => value == null || (count(value) && value <= days);
  return item.state === 'no_paper_days' ? days === 0 : days > 0 && has(item.last_session) && textOrNull(item.last_fill_session) && usableOrders(item.orders)
    && daysOrNull(item.days_without_orders) && daysOrNull(item.guard_trimmed_days) && (item.guard_interventions == null || count(item.guard_interventions));
}
function abandonedReason({ reason, reason_truncated: cut }) {
  if (reason == null) return 'Owner only';
  const characters = Array.from(reason); // code points, as the server counts them
  return cut === true || characters.length > REASON_LENGTH ? `${characters.slice(0, REASON_LENGTH).join('')}… (shortened)` : reason;
}
const dayCount = (total, kind) => `${total} ${kind} day${total === 1 ? '' : 's'}`;
function orderContestantView(item) {
  const { state, orders, paper_days: days, abandoned_days: given, unfinished_session: later } = item;
  const name = sentence(item.contestant) || sentence(item.contestant_id) || NOT_RECORDED;
  if (state === 'damaged') {
    const problem = own(DAY_PROBLEMS, item.problem) ?? codeWords(item.problem).toLowerCase();
    const about = has(item.problem_session) ? `The paper day of ${sentence(item.problem_session)}` : 'The record of paper days';
    return { title: `${name}: Damaged record`, message: `${about} cannot be used: ${problem}. No count is shown, because one without it would be wrong.`, rows: [], abandoned: [], notes: [] };
  }
  const abandoned = item.recent_abandoned.map(day => [sentence(day.session), abandonedReason(day)]);
  const notes = [
    ...(item.synthetic === true ? ['The prices of the newest paper day are synthetic.'] : []),
    ...(item.paper_days_truncated && state === 'recorded' ? [`The counts cover only the newest ${dayCount(days, 'paper')}. There are older ones.`] : []),
    ...(given > abandoned.length ? [`Showing the newest ${abandoned.length} of ${given} abandoned days.`] : []),
    ...(given === null ? ['There are abandoned days, but none was read, because one answer reads a limited amount of data.'] : item.abandoned_days_truncated ? [`Only the newest ${dayCount(given, 'abandoned')} ${given === 1 ? 'was' : 'were'} read. There are older ones.`] : []),
    ...(has(later) ? [`A later paper day (${sentence(later)}) was started but is not finished.${state === 'recorded' ? ' It is not counted.' : ''}`] : []),
  ];
  const abandonedRow = ['Abandoned days', given === null ? 'Not read' : figure(given)];
  if (state === 'not_read') return { title: `${name}: Paper days not read`, message: 'This contestant has completed paper days, but none was read, because one answer reads a limited amount of data. No count is shown.', rows: given === 0 ? [] : [abandonedRow], abandoned, notes };
  if (state !== 'recorded') return { title: `${name}: No paper days`, message: 'No completed paper day is recorded for this contestant yet.', rows: given === 0 ? [] : [abandonedRow], abandoned, notes };
  const none = orders.submitted === 0;
  return {
    title: `${name}: ${none ? 'No paper orders recorded' : `${figure(orders.submitted)} paper order${orders.submitted === 1 ? '' : 's'}`}`,
    message: none ? 'No paper orders recorded in the days read.' : null, abandoned, notes,
    rows: [
      ['Paper days read', figure(days)], ['Days without orders', figure(item.days_without_orders)],
      ['Last session', sentence(item.last_session)], ['Last fill session', sentence(item.last_fill_session) || UNAVAILABLE],
      ['Submitted', figure(orders.submitted)], ['Filled', figure(orders.filled)], ['Partially filled', figure(orders.partially_filled)], ['Unfilled', figure(orders.unfilled)],
      ['Buys', figure(orders.buys)], ['Sells', figure(orders.sells)], ['Skipped', NOT_RECORDED], ['Blocked', NOT_RECORDED], ['Rejected', NOT_RECORDED],
      ['Days trimmed by the guard', figure(item.guard_trimmed_days)], ['Guard interventions', figure(item.guard_interventions)], abandonedRow,
      ...(has(item.record_digest) ? [['Newest record digest', sentence(item.record_digest)]] : []),
    ],
  };
}

/** The Paper order & execution health card, or null for an answer that cannot be used: one that does
 * not say that it is paper with live execution disabled, or whose counts contradict each other.
 * `message` replaces the contestants. */
export function tradingOrderHealth(answer) {
  const { mode, posture, live_execution: live, latest_paper_season: season } = record(answer);
  if (mode !== 'paper' || record(live).status !== 'disabled' || [posture, season].some(part => record(part) !== part)) return null;
  const rows = [['Mode', own(PROMOTION_MODES, posture.state) ?? PROMOTION_MODES.not_determined], ['Live execution', 'Disabled']];
  const message = paperMessage(season);
  if (message) return { rows, message, contestants: [], notes: [] };
  const { contestants, contestants_total: total, unreadable_seasons: skipped } = season;
  if (!Array.isArray(contestants) || !contestants.every(usableOrderContestant) || !count(total) || total < contestants.length || (total > 0 && !contestants.length)) return null;
  return {
    rows: [...rows, ['Season', words(season.season_id)], ['Last recorded', words(season.last_recorded_at)], ['Contestants', String(total)]],
    message: contestants.length ? null : 'No contestant has joined this season yet.',
    contestants: contestants.map(orderContestantView),
    notes: [
      ...(total > contestants.length ? [`Showing the first ${contestants.length} of ${total} contestants.`] : []),
      ...(finite(skipped) && skipped > 0 ? [`Paper seasons that could not be read: ${skipped}. One of them could be newer than this one.`] : []),
      ...(season.truncated === true ? ['There are more paper seasons than were checked, so a newer one could exist.'] : []),
    ],
  };
}

/** Why the order health could not be read, by the same rules as for the exposure. */
export function tradingOrderHealthFailure(result) {
  if (result?.unusable) return 'Paper order & execution health is unavailable. The control plane did not return a usable record.';
  if (result?.status === 404 && result.code == null) return 'Paper order & execution health is unavailable: this server does not provide it.';
  const disabled = result?.status === 409 && result.code === 'module_disabled_on_server';
  return `Paper order & execution health is unavailable. ${disabled ? tradingRefusalText(MODULE_DISABLED) : tradingFailureText(result)}`;
}

// -- paper performance and drawdown --------------------------------------------------------

/** Said on the card itself, so that no figure is read as one of a real account. */
export const PERFORMANCE_NOTE = 'Simulated results of the latest paper season, never live results: no order was sent anywhere, so this does not show how a live account would do. Amounts are simulated, and marks are recorded adjusted tape values, not prices in dollars and not current. The return is measured from the starting equity, and the drawdown is the size of the largest fall from an earlier peak. Each contestant is measured alone, so nothing is added up over them.';
const PERFORMANCE_PROBLEMS = Object.freeze({
  ...DAY_PROBLEMS,
  day_chain_broken: 'it does not follow the paper day recorded before it, so a day file is missing or was replaced',
  book_invalid: 'the book or the starting cash in the day file is not usable',
});
const CURVE_FIGURES = Object.freeze(['cumulative_return_pct', 'max_drawdown_pct', 'winning_days', 'losing_days', 'flat_days']);
const NOT_SHOWN = 'Not shown';
const ROUNDING_PCT = 1e-7;
/** The return, the drawdown and the counts of days are there together when every day was read, and not at all otherwise. */
function usableCurve(item) {
  if (item.paper_days_truncated) return item.paper_days > 1 && CURVE_FIGURES.every(name => item[name] == null);
  const days = [item.winning_days, item.losing_days, item.flat_days];
  return finite(item.cumulative_return_pct) && finite(item.max_drawdown_pct) && item.max_drawdown_pct >= 0
    && days.every(count) && days.reduce((total, value) => total + value, 0) === item.paper_days;
}
function usablePerformanceContestant(item) {
  if (record(item) !== item || !['recorded', 'no_paper_days', 'not_read', 'day_missing', 'damaged'].includes(item.state)) return false;
  if (item.state === 'damaged') return true;
  const { state, paper_days: days, paper_days_truncated: truncated, budget_reached: budget } = item;
  if (!count(days) || !flag(truncated) || !flag(budget) || (budget && !truncated)) return false;
  if (state === 'day_missing') return has(item.missing_session) && !truncated && (days === 0 || has(item.last_session)) && ['starting_equity', 'latest_equity', ...CURVE_FIGURES].every(name => item[name] == null);
  if (item.missing_session != null) return false;
  if (state === 'no_paper_days') return days === 0 && !truncated;
  if (days === 0 || !has(item.last_session)) return false;
  return state === 'not_read' ? budget : textOrNull(item.marked_session) && orNull(item.starting_equity) && orNull(item.latest_equity) && usableCurve(item);
}
/** The server gives percentages, not fractions. A size that is only float rounding, which the server counts as flat, is 0. */
function percentText(value) {
  return finite(value) ? `${figure(Math.abs(value) < ROUNDING_PCT ? 0 : value)}%` : NOT_SHOWN;
}
function performanceContestantView(item) {
  const { state, paper_days: days, paper_days_truncated: truncated, unfinished_session: later } = item;
  const name = sentence(item.contestant) || sentence(item.contestant_id) || NOT_RECORDED;
  if (state === 'damaged') {
    const problem = own(PERFORMANCE_PROBLEMS, item.problem) ?? codeWords(item.problem).toLowerCase();
    const about = has(item.problem_session) ? `The paper day of ${sentence(item.problem_session)}` : 'The record of paper days';
    return { title: `${name}: Damaged record`, message: `${about} cannot be used: ${problem}. No figure is shown, because one without it would be wrong.`, rows: [], notes: [] };
  }
  const recorded = state === 'recorded';
  const notes = [
    ...(item.synthetic === true ? ['The prices of the newest paper day are synthetic.'] : []),
    ...(recorded && truncated ? [`Only the newest of ${dayCount(days, 'paper')} was read, because ${item.budget_reached ? 'one answer reads a limited amount of data' : 'there are more paper days than one answer reads'}. The return, the drawdown and the winning, losing and flat days need every day, so they are not shown.`] : []),
    ...(has(later) ? [`A later paper day (${sentence(later)}) was started but is not finished.${recorded ? ' It is not counted.' : ''}`] : []),
  ];
  if (state === 'no_paper_days') return { title: `${name}: No paper days`, message: 'No completed paper day is recorded for this contestant yet.', rows: [], notes };
  const known = [['Paper days', figure(days)], ['Last session', sentence(item.last_session)]];
  if (state === 'day_missing') return { title: `${name}: Paper day missing`, message: `The season's ledger has an entry for ${sentence(item.missing_session)}, but there is no paper day file for it: the file is missing, or that day was not run as a paper day. So the latest equity is not known, and no figure is shown.`, rows: days === 0 ? [] : known, notes };
  if (!recorded) return { title: `${name}: Paper days not read`, message: `This contestant has ${dayCount(days, 'completed paper')}, but ${days === 1 ? 'it was not' : 'none was'} read, because one answer reads a limited amount of data. No figure is shown.`, rows: known, notes };
  const countOf = value => (truncated ? NOT_SHOWN : figure(value));
  return {
    title: `${name}: ${truncated ? 'Return not shown' : `${percentText(item.cumulative_return_pct)} return`}, ${figure(days)} paper day${days === 1 ? '' : 's'}`, message: null, notes,
    rows: [
      ...known, ['Marked in session', words(item.marked_session)],
      ['Starting equity', finite(item.starting_equity) ? figure(item.starting_equity) : NOT_RECORDED], ['Latest equity', finite(item.latest_equity) ? figure(item.latest_equity) : NOT_RECORDED],
      ['Cumulative return', percentText(item.cumulative_return_pct)], ['Maximum drawdown', percentText(item.max_drawdown_pct)],
      ['Winning days', countOf(item.winning_days)], ['Losing days', countOf(item.losing_days)], ['Flat days', countOf(item.flat_days)],
      ...(has(item.record_digest) ? [['Newest record digest', sentence(item.record_digest)]] : []),
    ],
  };
}

/** The Paper performance & drawdown card, or null for an answer that cannot be used: one that does not
 * say that it is paper with live execution disabled, or whose figures contradict each other. A figure
 * without a value is never 0. `message` replaces the contestants. */
export function tradingPerformance(answer) {
  const { mode, posture, live_execution: live, latest_paper_season: season } = record(answer);
  if (mode !== 'paper' || record(live).status !== 'disabled' || [posture, season].some(part => record(part) !== part)) return null;
  const rows = [['Mode', own(PROMOTION_MODES, posture.state) ?? PROMOTION_MODES.not_determined], ['Live execution', 'Disabled']];
  const message = paperMessage(season);
  if (message) return { rows, message, contestants: [], notes: [] };
  const { contestants, contestants_total: total, unreadable_seasons: skipped } = season;
  if (!Array.isArray(contestants) || !contestants.every(usablePerformanceContestant) || !count(total) || total < contestants.length || (total > 0 && !contestants.length)) return null;
  return {
    rows: [...rows, ['Season', words(season.season_id)], ['Last recorded', words(season.last_recorded_at)], ['Contestants', String(total)]],
    message: contestants.length ? null : 'No contestant has joined this season yet.',
    contestants: contestants.map(performanceContestantView),
    notes: [
      ...(total > contestants.length ? [`Showing the first ${contestants.length} of ${total} contestants.`] : []),
      ...(finite(skipped) && skipped > 0 ? [`Paper seasons that could not be read: ${skipped}. One of them could be newer than this one.`] : []),
      ...(season.truncated === true ? ['There are more paper seasons than were checked, so a newer one could exist.'] : []),
    ],
  };
}

/** Why the performance could not be read, by the same rules as for the exposure. */
export function tradingPerformanceFailure(result) {
  if (result?.unusable) return 'Paper performance & drawdown are unavailable. The control plane did not return a usable record.';
  if (result?.status === 404 && result.code == null) return 'Paper performance & drawdown are unavailable: this server does not provide them.';
  const disabled = result?.status === 409 && result.code === 'module_disabled_on_server';
  return `Paper performance & drawdown are unavailable. ${disabled ? tradingRefusalText(MODULE_DISABLED) : tradingFailureText(result)}`;
}

// -- paper contestants and promotion readiness ---------------------------------------------

/** Said on the card itself, so that no posture is read as an approval. */
export const CONTESTANTS_NOTE = 'Where each contestant of the latest paper season stands. Promotion readiness is a statement about the paper record: it approves nothing, and live promotion is disabled. The promotion gates are judged by the season ledger only, not by the paper-day files, so the two can differ for one contestant.';
const PAPER_PROMOTION = Object.freeze({ eligible: 'Eligible on paper record', blocked: 'Blocked', not_determined: 'Not determined' });
const CONTESTANT_STATES = Object.freeze({
  active: 'Active', waiting_on_paper_day: 'Waiting on paper day', day_missing: 'Paper day missing', damaged: 'Damaged record', abandoned: 'Abandoned', not_read: 'Paper days not read',
});
const DAY_COUNTS = Object.freeze(['completed_days', 'abandoned_days', 'pending_days', 'missing_days']);
const DAY_SESSIONS = Object.freeze(['last_session', 'last_abandoned_session', 'unfinished_session', 'missing_session']); // in the order of DAY_COUNTS
const usableReason = item => record(item) === item && ['blocks', 'unknown'].includes(item.effect) && (has(item.detail) || has(item.code));
const usableGate = item => record(item) === item && own(GATE_STATES, item.state) !== null && textOrNull(item.detail);
/** The state must follow from its reasons, and no answer may leave out that live promotion is disabled. */
const usablePosture = item => record(item) === item && own(PAPER_PROMOTION, item.state) !== null && record(item.live_promotion).state === 'disabled'
  && Array.isArray(item.reasons) && item.reasons.every(usableReason) && (item.state === 'eligible') === (item.reasons.length === 0)
  && (item.state !== 'blocked' || item.reasons.some(reason => reason.effect === 'blocks'));
function usableContestantPosture(item) {
  if (!usablePosture(item) || !Array.isArray(item.gates) || item.gates.length !== GATES.length || !item.gates.every(usableGate)
    || !GATES.every(([, name]) => item.gates.some(gate => gate.gate === name))) return false;
  return item.gates.some(gate => gate.state === 'failed') ? item.state === 'blocked' : item.state !== 'eligible' || item.gates.every(gate => gate.state === 'passed');
}
/** The counts, the sessions and the status must agree with each other. */
function usableContestant(item) {
  if (record(item) !== item || own(CONTESTANT_STATES, item.state) === null || !usableContestantPosture(item.promotion)
    || ![item.last_entry_session, item.last_entry_at, item.record_digest, item.problem, item.problem_session].every(textOrNull)) return false;
  if (item.state === 'damaged') return [...DAY_COUNTS, ...DAY_SESSIONS, 'days_verified', 'record_digest'].every(name => item[name] == null);
  const { state, days_verified: verified, verification_truncated: truncated, budget_reached: budget } = item;
  if (!DAY_COUNTS.every((name, index) => count(item[name]) && (item[name] > 0 ? has(item[DAY_SESSIONS[index]]) : item[DAY_SESSIONS[index]] == null))) return false;
  const [completed, abandoned, pending, missing] = DAY_COUNTS.map(name => item[name]); const files = completed + abandoned;
  if (!count(verified) || verified > files || !flag(truncated) || !flag(budget) || truncated !== (verified < files) || (budget && !truncated)) return false;
  if (state === 'day_missing' || missing > 0) return state === 'day_missing' && missing > 0;
  if (state === 'not_read' || (files > 0 && verified === 0)) return state === 'not_read' && budget && verified === 0;
  if (state === 'waiting_on_paper_day') return pending > 0 || files === 0;
  return state === 'active' ? completed > 0 && pending === 0 : abandoned > 0;
}
/** The counts are of every contestant, listed or not, so no fewer than those listed. */
function usablePromotionCounts(promotion, contestants, total) {
  const counts = Object.keys(PAPER_PROMOTION).map(state => [state, promotion[`contestants_${state}`]]);
  return counts.every(([, value]) => count(value)) && counts.reduce((sum, [, value]) => sum + value, 0) === total
    && counts.every(([state, value]) => contestants.filter(item => item.promotion.state === state).length <= value)
    && (promotion.state === 'eligible') === (promotion.contestants_eligible > 0);
}
/** The server's own sentence. A gate is named, because its sentence alone may not say which one it is. */
function reasonText({ code, detail }) {
  const gate = GATES.find(([, name]) => name === code);
  const text = sentence(detail) || codeWords(code);
  return gate ? `${gate[0]}: ${text}` : text;
}
function paperContestantView(item) {
  const { state, promotion, problem_session: session, days_verified: verified } = item;
  const name = sentence(item.contestant) || sentence(item.contestant_id) || NOT_RECORDED;
  const damaged = state === 'damaged'; const files = item.completed_days + item.abandoned_days; const posture = PAPER_PROMOTION[promotion.state];
  const limited = item.budget_reached ? 'one answer reads a limited amount of data' : 'there are more paper days than one answer reads';
  const message = {
    active: () => null,
    waiting_on_paper_day: () => (has(item.unfinished_session) ? `The paper day of ${sentence(item.unfinished_session)} was started but is not finished.` : 'No paper day is recorded for this contestant yet.'),
    day_missing: () => `The season's ledger has an entry for ${sentence(item.missing_session)}, but there is no paper day file for it: the file is missing, or that day was not run as a paper day.`,
    damaged: () => `${has(session) ? `The paper day of ${sentence(session)}` : 'The record of paper days'} cannot be used: ${own(PERFORMANCE_PROBLEMS, item.problem) ?? codeWords(item.problem).toLowerCase()}. No count of paper days is shown, because the files cannot be relied on.`,
    abandoned: () => `The latest paper day, ${sentence(item.last_abandoned_session)}, was abandoned by the operator.`,
    not_read: () => `This contestant has ${dayCount(files, 'completed or abandoned paper')}, but ${files === 1 ? 'it was not' : 'none was'} read, because one answer reads a limited amount of data. The counts are complete, but the condition of the files is not known.`,
  }[state]();
  const dayRow = (label, key) => [label, damaged ? NOT_SHOWN : figure(item[key])];
  return {
    title: `${name}: ${CONTESTANT_STATES[state]}${damaged ? '' : `, ${dayCount(item.completed_days, 'completed paper')}`}. Promotion: ${posture}`, message,
    rows: [
      dayRow('Completed paper days', 'completed_days'), dayRow('Abandoned paper days', 'abandoned_days'), dayRow('Pending paper days', 'pending_days'), dayRow('Missing paper days', 'missing_days'),
      ['Latest completed session', damaged ? NOT_SHOWN : words(item.last_session)], ['Latest ledger entry', words(item.last_entry_session)], ['Ledger entry recorded', words(item.last_entry_at)],
      ['Paper-day files verified', damaged ? NOT_SHOWN : `${verified} of ${files}`],
      ['Promotion posture', posture], ['Promotion gates passed', `${promotion.gates.filter(gate => gate.state === 'passed').length} of ${GATES.length}`], ['Live promotion', 'Disabled'],
      ...(has(item.record_digest) ? [['Newest record digest', sentence(item.record_digest)]] : []),
    ],
    reasons: promotion.reasons.map(reasonText),
    notes: [
      ...(has(item.unfinished_session) && state !== 'waiting_on_paper_day' ? [`A paper day (${sentence(item.unfinished_session)}) was started but is not finished.`] : []),
      ...(state === 'day_missing' && files > 0 ? ['No paper-day file was read, because a paper day is missing.'] : []),
      ...(verified > 0 && item.verification_truncated ? [`Only the newest ${verified} of ${dayCount(files, 'completed or abandoned paper')} ${verified === 1 ? 'was' : 'were'} read and verified, because ${limited}.`] : []),
      ...(promotion.state === 'eligible' && ['damaged', 'day_missing', 'not_read'].includes(state) ? ['Eligible is judged by the season ledger only. It does not mean that the paper-day files are in order.'] : []),
    ],
  };
}

/** The Paper contestants & promotion readiness card, or null for an answer that cannot be used: one
 * that does not say that it is paper with live execution, live approval and live promotion off, or that
 * contradicts itself. A count without a value is never 0. `message` replaces the contestants. */
export function tradingContestants(answer) {
  const { mode, posture, promotion, live_execution: live, live_approval: approval, latest_paper_season: season } = record(answer);
  if (mode !== 'paper' || record(live).status !== 'disabled' || record(approval).state !== 'none' || [posture, season].some(part => record(part) !== part)
    || !usablePosture(promotion) || (promotion.state !== 'blocked' && promotion.reasons.some(reason => reason.effect === 'blocks')) || !has(promotion.summary)) return null;
  // The server never says eligible without a locked plan or while a newer season could exist.
  if (promotion.state === 'eligible' && !(posture.state === 'paper' && season.state === 'ok' && season.unreadable_seasons === 0 && season.truncated === false)) return null;
  const head = {
    summary: sentence(promotion.summary), reasons: promotion.reasons.map(reasonText),
    rows: [['Mode', own(PROMOTION_MODES, posture.state) ?? PROMOTION_MODES.not_determined], ['Live execution', 'Disabled'], ['Live promotion', 'Disabled'], ['Promotion readiness', PAPER_PROMOTION[promotion.state]]],
  };
  const message = paperMessage(season);
  if (message) return { ...head, message, contestants: [], notes: [] };
  const { contestants, contestants_total: total, unreadable_seasons: skipped } = season;
  if (!Array.isArray(contestants) || !contestants.every(usableContestant) || !count(total) || total < contestants.length || (total > 0 && !contestants.length)
    || !usablePromotionCounts(promotion, contestants, total)) return null;
  return {
    ...head,
    rows: [...head.rows, ['Season', words(season.season_id)], ['Last recorded', words(season.last_recorded_at)], ['Contestants', String(total)],
      ['Promotion by contestant', `${total} contestant${total === 1 ? '' : 's'}: ${promotion.contestants_eligible} eligible on paper record, ${promotion.contestants_blocked} blocked, ${promotion.contestants_not_determined} not determined`]],
    message: contestants.length ? null : 'No contestant has joined this season yet.',
    contestants: contestants.map(paperContestantView),
    notes: [
      ...(total > contestants.length ? [`Showing the first ${contestants.length} of ${total} contestants.`] : []),
      ...(finite(skipped) && skipped > 0 ? [`Paper seasons that could not be read: ${skipped}. One of them could be newer than this one.`] : []),
      ...(season.truncated === true ? ['There are more paper seasons than were checked, so a newer one could exist.'] : []),
    ],
  };
}

/** Why the contestants could not be read, by the same rules as for the exposure. */
export function tradingContestantsFailure(result) {
  if (result?.unusable) return 'Paper contestants & promotion readiness are unavailable. The control plane did not return a usable record.';
  if (result?.status === 404 && result.code == null) return 'Paper contestants & promotion readiness are unavailable: this server does not provide them.';
  const disabled = result?.status === 409 && result.code === 'module_disabled_on_server';
  return `Paper contestants & promotion readiness are unavailable. ${disabled ? tradingRefusalText(MODULE_DISABLED) : tradingFailureText(result)}`;
}

/** Whether asking again could give another answer, so what was shown before may stay, marked as old. */
export const tradingTransient = result => result?.ok !== true && (result?.status == null || result.status >= 500 || [408, 429].includes(result.status));

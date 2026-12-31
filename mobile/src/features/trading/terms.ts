/** Words shared by the Trading screens, aligned with desktop/trading-terms.mjs. These screens
 * only read, so decision-only refusals are left out. */
export const PAGE = 25;
export const PREVIEW_SCENARIOS: Readonly<Record<string, string>> = {
  baseline: 'Baseline', tight_limits: 'Tight limits', high_cost: 'High cost', stale_inputs: 'Stale inputs', price_shock: 'Price shock',
};
export const DEFAULT_SCENARIO = 'baseline';

export const POSTURE = {
  badges: ['Research only', 'Paper only', 'No broker connection'],
  summary: 'Trading is for research and paper simulation only. It has no broker connection and cannot place live orders.',
  readOnly: 'These screens only read. Trading data decisions that wait for you are made in the inbox, or on the desktop or in Remote Web.',
  killSwitch: 'It governs simulated paper actions only. There is no broker connection and there are no live orders to stop.',
} as const;

const KILL_SWITCH: Record<string, string> = { engaged: 'Engaged', disengaged: 'Not engaged', not_configured: 'Not reported here' };
export const killSwitchLabel = (state: unknown): string => own(KILL_SWITCH, state) ?? 'Not known';
const PACKAGE_STATES: Record<string, string> = { installed: 'Installed', source_only: 'Source only, no version', not_installed: 'Not installed' };
export const packageState = (state: unknown): string | null => own(PACKAGE_STATES, state);

const REFUSALS: Record<string, string> = {
  trading_module_disabled: 'The Trading module is installed but not enabled on this instance.',
  live_execution_refused: 'Live execution was refused. Only paper and dry-run modes exist.',
  mode_invalid: 'That mode does not exist. Only paper and dry-run modes exist.',
  scenario_unknown: 'That preview scenario does not exist on this instance.',
  not_found: 'The record was not found, or this account cannot see it.',
  invalid_request: 'The request was refused as invalid. Check the fields, then try again.',
  outside_delegation: 'The delegation or the involvement level does not cover this proposal, so it waits for the owner.',
  already_decided: 'Another delegated request already named this proposal.',
  trading_data_kind_unknown: 'No decision exists for this kind of proposal.',
  not_applied: 'The recorded decision was closed without running the build.',
  restore_hold: 'Control state is held after a restore, so Trading data decisions are disabled.',
  restore_hold_active: 'Control state is held after a restore, so Trading data decisions are disabled.',
  build_in_progress: 'A build is already running. Wait for it to finish.',
  outcome_unknown: 'An earlier command stopped without recording its outcome. Read the reconciliation before deciding again.',
  proposal_unknown: 'The proposal was not found.',
  review_item_unknown: 'The review item was not found.',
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
};
export const TRADING_REFUSAL_CODES = Object.keys(REFUSALS);

function own(table: Readonly<Record<string, string>>, key: unknown): string | null {
  return typeof key === 'string' && Object.hasOwn(table, key) ? table[key]! : null;
}
/** Fixed text for a refusal code. The client has already bounded an unlisted code. */
export const tradingRefusalText = (code: string): string => own(REFUSALS, code) ?? `Trading refused the request (${code}).`;
export const scenarioLabel = (name: string): string => own(PREVIEW_SCENARIOS, name) ?? fieldLabel(name);

/** The inspection reads, keyed by their controller action. */
export const INSPECTIONS = [
  { name: 'diagnosticsPrereg', group: 'Diagnostics', label: 'Pre-registration', evidence: 'Synthetic data', text: 'The illustrative pre-registration that the timing and persistence views use.' },
  { name: 'diagnosticsTimingIc', group: 'Diagnostics', label: 'Timing IC', evidence: 'Synthetic data', text: 'Rank information coefficient by lead, beside random rankings.' },
  { name: 'diagnosticsPersistence', group: 'Diagnostics', label: 'Persistence', evidence: 'Synthetic data', text: 'Information coefficient, turnover, cost and break-even of each objective.' },
  { name: 'evaluation', group: 'Evaluation', label: 'Evaluation', evidence: 'Synthetic data', text: 'Evaluation record of a scored panel: fixed views, factor controls and cohorts. It gives no verdict.' },
  { name: 'stress', group: 'Evaluation', label: 'Stress', evidence: 'Synthetic data', text: 'Resampled paths and injected faults run through the reference engine.' },
  { name: 'parity', group: 'Evaluation', label: 'Parity', evidence: 'Synthetic data', text: 'Training forecasts against serving forecasts of the built-in models. It gives no verdict.' },
  { name: 'shiftbench', group: 'Evaluation', label: 'Shift benchmark', evidence: 'Synthetic data', text: 'What each contestant loses by adapting when nothing has shifted. It gives no verdict.' },
  { name: 'tournamentSeasons', group: 'Paper tournament', label: 'Paper seasons', evidence: 'Paper record', text: 'The paper seasons recorded on this instance.' },
] as const;
export const RANKINGS = { label: 'Season rankings', evidence: 'Paper record',
  text: 'One paper season: its verified record and its contestants by mean daily score. It decides nothing.' } as const;

/** A field name as a label. Identifiers are left as they are. */
export function fieldLabel(key: string): string {
  if (!/^[a-z0-9_]+$/.test(key)) return key;
  const text = key.replaceAll('_', ' ');
  return text.charAt(0).toUpperCase() + text.slice(1);
}

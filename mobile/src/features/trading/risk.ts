/** The risk and regime guardrails card, aligned with desktop/trading-terms.mjs. */
import type { Open } from '../../api/types';
import { isRiskRegime } from '../../api/validators';
import { isRecord } from '../../core/format';
import { killSwitchLabel } from './terms';

export type Row = [string, string];
export interface RiskRegimeView { guardrailRows: Row[]; paperMessage: string | null; paperRows: Row[]; paperNotes: string[] }

const CODE = /^[a-z0-9_]{1,64}$/;
export const record = (value: unknown): Open => (isRecord(value) ? value : {});
export const own = (table: Readonly<Record<string, string>>, key: unknown): string | null => (typeof key === 'string' && Object.hasOwn(table, key) ? table[key]! : null);
export const NOT_RECORDED = 'Not recorded';
export const LIMIT_STATES = { not_configured: 'Not configured', owner_only: 'Owner only', unreadable: 'Unreadable' };
const PLAN_STATES = { no_plan: 'Not planned', owner_only: 'Owner only', unreadable: 'Unreadable' };
const PAPER_STATES = {
  no_paper_runs: 'No paper run is recorded on this instance yet.',
  data_not_configured: 'Market data is not set up yet, so there is no paper record to show.',
  config_invalid: 'The market data settings on the server cannot be used, so the paper record cannot be read.',
  not_installed: 'A package that the paper record needs is not installed on this instance',
  refused: 'The paper record was refused and is not shown',
};
export const LIMITS = [['Drawdown cap', 'drawdown_cap'], ['Max position weight', 'max_position_weight'], ['Planned gross exposure', 'max_gross_exposure'],
  ['Max net exposure', 'max_net_exposure'], ['Max daily turnover', 'max_daily_turnover']] as const;
export const finite = (value: unknown): value is number => typeof value === 'number' && Number.isFinite(value);
export const words = (value: unknown): string => (typeof value === 'string' && value ? value : NOT_RECORDED);
export const whole = (value: unknown): string => (finite(value) ? String(value) : NOT_RECORDED);
export const percent = (value: unknown): string => (finite(value) ? `${Number((value * 100).toPrecision(6))}%` : NOT_RECORDED);
export const codeWords = (value: unknown): string => (typeof value === 'string' && CODE.test(value) ? value.charAt(0).toUpperCase() + value.slice(1).replaceAll('_', ' ') : NOT_RECORDED);

export function limitText(value: unknown): string {
  const { state, value: limit } = record(value);
  if (state !== 'configured') return own(LIMIT_STATES, state) ?? NOT_RECORDED;
  return finite(limit) ? `${percent(limit)} of equity` : NOT_RECORDED;
}
function planText(value: unknown): string {
  const { state, start, end, test_years: years } = record(value);
  if (state !== 'planned') return own(PLAN_STATES, state) ?? NOT_RECORDED;
  if (!start || !end) return NOT_RECORDED;
  return `${words(start)} to ${words(end)}${Array.isArray(years) && years.length ? `, test years ${years.map(whole).join(', ')}` : ''}`;
}
export function paperMessage({ state, problem }: Open): string | null {
  if (state === 'ok') return null;
  const text = own(PAPER_STATES, state) ?? 'The paper record reported an unrecognised state, so it is not shown.';
  if (text.endsWith('.')) return text;
  return `${text}${typeof problem === 'string' && /^[A-Za-z0-9_.-]{1,64}$/.test(problem) ? ` (${problem})` : ''}.`;
}

/** Whose drawdown is shown: the worst of every contestant's latest check. */
function checkText({ contestant_id: contestant, contestants_checked: checked, contestants_without_drawdown: missing }: Open): string {
  if (!finite(checked)) return words(contestant);
  const count = `${checked} contestant${checked === 1 ? '' : 's'} checked${finite(missing) && missing > 0 ? `, ${missing} without a drawdown` : ''}`;
  return `${typeof contestant === 'string' && contestant ? contestant : 'Contestant not recorded'} (${count})`;
}
/** The server's own word first. A drawdown at the cap is a breach too. */
const capBreached = ({ breached, headroom }: Open): boolean => (typeof breached === 'boolean' ? breached : finite(headroom) && headroom <= 0);

/** The guardrails card as [label, text] rows, or null for an answer that cannot be used. A value
 * that was not reported is named as such and never becomes a number. Without a usable paper run,
 * `paperMessage` replaces every paper row. */
export function tradingRiskRegime(answer: unknown): RiskRegimeView | null {
  if (!isRiskRegime(answer)) return null;
  const { guardrails, latest_paper_run: latest, walk_forward_plan: plan } = answer;
  const guardrailRows: Row[] = [
    ['Execution', codeWords(guardrails.execution)], ['Live execution', codeWords(record(guardrails.live_execution).status)],
    ['Kill switch', killSwitchLabel(record(guardrails.kill_switch).state)],
    ...LIMITS.map(([label, name]): Row => [label, limitText(guardrails[name])]), ['Walk-forward plan', planText(plan)],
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

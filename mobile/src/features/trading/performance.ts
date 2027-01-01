/** The Paper performance & drawdown card, aligned with desktop/trading-terms.mjs. */
import type { Open } from '../../api/types';
import { isPerformance } from '../../api/validators';
import { figure } from './exposure';
import { records } from './model';
import { DAY_PROBLEMS, dayCount } from './order_health';
import { has } from './paper_activity';
import { PROMOTION_MODES, sentence } from './promotion';
import { codeWords, finite, NOT_RECORDED, own, paperMessage, words, type Row } from './risk';

export interface ContestantView { title: string; message: string | null; rows: Row[]; notes: string[] }
export interface PerformanceView { rows: Row[]; message: string | null; contestants: ContestantView[]; notes: string[] }

/** Said on the card itself, so that no figure is read as one of a real account. */
export const PERFORMANCE_NOTE = 'Simulated results of the latest paper season, never live results: no order was sent anywhere, so this does not show how a live account would do. Amounts are simulated, and marks are recorded adjusted tape values, not prices in dollars and not current. The return is measured from the starting equity, and the drawdown is the size of the largest fall from an earlier peak. Each contestant is measured alone, so nothing is added up over them.';
export const PERFORMANCE_PROBLEMS = {
  ...DAY_PROBLEMS,
  day_chain_broken: 'it does not follow the paper day recorded before it, so a day file is missing or was replaced',
  book_invalid: 'the book or the starting cash in the day file is not usable',
};
export const NOT_SHOWN = 'Not shown';
const ROUNDING_PCT = 1e-7;
/** The server gives percentages, not fractions. A size that is only float rounding, which the server counts as flat, is 0. */
function percentText(value: unknown): string {
  return finite(value) ? `${figure(Math.abs(value) < ROUNDING_PCT ? 0 : value)}%` : NOT_SHOWN;
}
function contestantView(item: Open): ContestantView {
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
  const known: Row[] = [['Paper days', figure(days)], ['Last session', sentence(item.last_session)]];
  if (state === 'day_missing') return { title: `${name}: Paper day missing`, message: `The season's ledger has an entry for ${sentence(item.missing_session)}, but there is no paper day file for it: the file is missing, or that day was not run as a paper day. So the latest equity is not known, and no figure is shown.`, rows: days === 0 ? [] : known, notes };
  if (!recorded) return { title: `${name}: Paper days not read`, message: `This contestant has ${dayCount(days, 'completed paper')}, but ${days === 1 ? 'it was not' : 'none was'} read, because one answer reads a limited amount of data. No figure is shown.`, rows: known, notes };
  const countOf = (value: unknown) => (truncated ? NOT_SHOWN : figure(value));
  return {
    title: `${name}: ${truncated ? 'Return not shown' : `${percentText(item.cumulative_return_pct)} return`}, ${figure(days)} paper day${days === 1 ? '' : 's'}`, message: null, notes,
    rows: [
      ...known, ['Marked in session', words(item.marked_session)],
      ['Starting equity', finite(item.starting_equity) ? figure(item.starting_equity) : NOT_RECORDED], ['Latest equity', finite(item.latest_equity) ? figure(item.latest_equity) : NOT_RECORDED],
      ['Cumulative return', percentText(item.cumulative_return_pct)], ['Maximum drawdown', percentText(item.max_drawdown_pct)],
      ['Winning days', countOf(item.winning_days)], ['Losing days', countOf(item.losing_days)], ['Flat days', countOf(item.flat_days)],
      ...(has(item.record_digest) ? [['Newest record digest', sentence(item.record_digest)] as Row] : []),
    ],
  };
}

/** The Paper performance & drawdown card, or null for an answer that cannot be used. A figure without a value is never
 * 0. `message` replaces the contestants. */
export function tradingPerformance(answer: unknown): PerformanceView | null {
  if (!isPerformance(answer)) return null;
  const { posture, latest_paper_season: season } = answer;
  const rows: Row[] = [['Mode', own(PROMOTION_MODES, posture.state) ?? PROMOTION_MODES.not_determined], ['Live execution', 'Disabled']];
  const message = paperMessage(season);
  if (message) return { rows, message, contestants: [], notes: [] };
  const { contestants_total: total, unreadable_seasons: skipped } = season; const contestants = records(season.contestants).map(contestantView);
  return {
    rows: [...rows, ['Season', words(season.season_id)], ['Last recorded', words(season.last_recorded_at)], ['Contestants', String(total)]],
    message: contestants.length ? null : 'No contestant has joined this season yet.',
    contestants,
    notes: [
      ...(finite(total) && total > contestants.length ? [`Showing the first ${contestants.length} of ${total} contestants.`] : []),
      ...(finite(skipped) && skipped > 0 ? [`Paper seasons that could not be read: ${skipped}. One of them could be newer than this one.`] : []),
      ...(season.truncated === true ? ['There are more paper seasons than were checked, so a newer one could exist.'] : []),
    ],
  };
}

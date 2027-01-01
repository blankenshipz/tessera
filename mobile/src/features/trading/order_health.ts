/** The Paper order & execution health card, aligned with desktop/trading-terms.mjs. */
import type { Open } from '../../api/types';
import { isOrderHealth } from '../../api/validators';
import { BOOK_PROBLEMS, figure, UNAVAILABLE } from './exposure';
import { records } from './model';
import { has } from './paper_activity';
import { PROMOTION_MODES, sentence } from './promotion';
import { codeWords, finite, NOT_RECORDED, own, paperMessage, record, words, type Row } from './risk';

export interface ContestantView { title: string; message: string | null; rows: Row[]; abandoned: string[][]; notes: string[] }
export interface OrderHealthView { rows: Row[]; message: string | null; contestants: ContestantView[]; notes: string[] }

/** Said on the card itself, so that no count is read as one of real orders. */
export const ORDER_HEALTH_NOTE = 'Simulated orders of the latest paper season, never live orders: none was sent anywhere, so this does not show how a real order would fill. Order and fill times are not recorded, so no latency is shown. Each contestant is counted alone, so nothing is added up over them.';
export const ABANDONED_HEADS = ['Session', 'Reason'];
const REASON_LENGTH = 500;
export const DAY_PROBLEMS = {
  ...BOOK_PROBLEMS,
  day_folder_too_large: 'its folder has too many files',
  day_record_damaged: 'the day file is not a valid record of that day or does not match its own digest',
  day_orders_invalid: 'the orders in the day file are not usable',
  day_orders_too_many: 'the day file has too many orders to count',
};

function abandonedReason({ reason, reason_truncated: cut }: Open): string {
  if (typeof reason !== 'string') return 'Owner only';
  const characters = Array.from(reason); // code points, as the server counts them
  return cut === true || characters.length > REASON_LENGTH ? `${characters.slice(0, REASON_LENGTH).join('')}… (shortened)` : reason;
}
export const dayCount = (total: unknown, kind: string) => `${String(total)} ${kind} day${total === 1 ? '' : 's'}`;
function contestantView(item: Open): ContestantView {
  const { state, paper_days: days, abandoned_days: given, unfinished_session: later } = item;
  const name = sentence(item.contestant) || sentence(item.contestant_id) || NOT_RECORDED;
  if (state === 'damaged') {
    const problem = own(DAY_PROBLEMS, item.problem) ?? codeWords(item.problem).toLowerCase();
    const about = has(item.problem_session) ? `The paper day of ${sentence(item.problem_session)}` : 'The record of paper days';
    return { title: `${name}: Damaged record`, message: `${about} cannot be used: ${problem}. No count is shown, because one without it would be wrong.`, rows: [], abandoned: [], notes: [] };
  }
  const abandoned = records(item.recent_abandoned).map(day => [sentence(day.session), abandonedReason(day)]);
  const notes = [
    ...(item.synthetic === true ? ['The prices of the newest paper day are synthetic.'] : []),
    ...(item.paper_days_truncated === true && state === 'recorded' ? [`The counts cover only the newest ${dayCount(days, 'paper')}. There are older ones.`] : []),
    ...(finite(given) && given > abandoned.length ? [`Showing the newest ${abandoned.length} of ${given} abandoned days.`] : []),
    ...(given === null ? ['There are abandoned days, but none was read, because one answer reads a limited amount of data.'] : item.abandoned_days_truncated === true ? [`Only the newest ${dayCount(given, 'abandoned')} ${given === 1 ? 'was' : 'were'} read. There are older ones.`] : []),
    ...(has(later) ? [`A later paper day (${sentence(later)}) was started but is not finished.${state === 'recorded' ? ' It is not counted.' : ''}`] : []),
  ];
  const abandonedRow: Row = ['Abandoned days', given === null ? 'Not read' : figure(given)];
  if (state === 'not_read') return { title: `${name}: Paper days not read`, message: 'This contestant has completed paper days, but none was read, because one answer reads a limited amount of data. No count is shown.', rows: given === 0 ? [] : [abandonedRow], abandoned, notes };
  if (state !== 'recorded') return { title: `${name}: No paper days`, message: 'No completed paper day is recorded for this contestant yet.', rows: given === 0 ? [] : [abandonedRow], abandoned, notes };
  const orders = record(item.orders); const none = orders.submitted === 0;
  return {
    title: `${name}: ${none ? 'No paper orders recorded' : `${figure(orders.submitted)} paper order${orders.submitted === 1 ? '' : 's'}`}`,
    message: none ? 'No paper orders recorded in the days read.' : null, abandoned, notes,
    rows: [
      ['Paper days read', figure(days)], ['Days without orders', figure(item.days_without_orders)],
      ['Last session', sentence(item.last_session)], ['Last fill session', sentence(item.last_fill_session) || UNAVAILABLE],
      ['Submitted', figure(orders.submitted)], ['Filled', figure(orders.filled)], ['Partially filled', figure(orders.partially_filled)], ['Unfilled', figure(orders.unfilled)],
      ['Buys', figure(orders.buys)], ['Sells', figure(orders.sells)], ['Skipped', NOT_RECORDED], ['Blocked', NOT_RECORDED], ['Rejected', NOT_RECORDED],
      ['Days trimmed by the guard', figure(item.guard_trimmed_days)], ['Guard interventions', figure(item.guard_interventions)], abandonedRow,
      ...(has(item.record_digest) ? [['Newest record digest', sentence(item.record_digest)] as Row] : []),
    ],
  };
}

/** The Paper order & execution health card, or null for an answer that cannot be used. An order that a paper day does
 * not record is "Not recorded" and another missing figure is unavailable, never 0. `message` replaces the contestants. */
export function tradingOrderHealth(answer: unknown): OrderHealthView | null {
  if (!isOrderHealth(answer)) return null;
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

/** The Paper positions & exposure card, aligned with desktop/trading-terms.mjs. */
import type { Open } from '../../api/types';
import { isExposure } from '../../api/validators';
import { records } from './model';
import { has } from './paper_activity';
import { PROMOTION_MODES, sentence } from './promotion';
import { codeWords, finite, NOT_RECORDED, own, paperMessage, percent, record, words, type Row } from './risk';

export interface BookView { title: string; message: string | null; rows: Row[]; positions: string[][]; notes: string[] }
export interface ExposureView { rows: Row[]; message: string | null; books: BookView[]; notes: string[] }

/** Said on the card itself, so that no book is read as an account and no mark as a price. */
export const EXPOSURE_NOTE = 'Simulated books of the latest paper season, never live positions. Quantities are in adjusted-tape units, not shares, and marks are recorded adjusted tape values, not prices. Each contestant has a separate book, so nothing is added up over them.';
export const EXPOSURE_HEADS = ['Symbol', 'Side', 'Quantity (adjusted-tape units)', 'Mark (adjusted tape value)', 'Notional', 'Cost basis'];
export const UNAVAILABLE = 'Unavailable';
const SIDES = { long: 'Long', short: 'Short' };
const BOOK_LIMIT_STATES = { recorded: UNAVAILABLE, not_set: 'No limit set', owner_only: 'Owner only', not_recorded: UNAVAILABLE };
export const BOOK_PROBLEMS = {
  day_folder_unreadable: 'its folder cannot be read',
  day_folder_too_large: 'its folder has too many files, so the newest day is not known',
  day_file_unreadable: 'the day file cannot be read',
  day_file_too_large: 'the day file is too large',
  day_record_damaged: 'the day file is not a completed paper day or does not match its own digest',
  day_record_foreign: 'the day file is of another season or contestant',
  day_not_committed: 'the season ledger has no committed entry for that session',
  book_invalid: 'the book in the day file is not usable',
};

/** A number with at most `digits` decimals. A small one keeps its first digits, so only 0 reads as 0. */
export function figure(value: unknown, digits = 2): string {
  if (!finite(value)) return UNAVAILABLE;
  const small = value !== 0 && Math.abs(value) < 10 ** -digits;
  return (value === 0 ? 0 : value).toLocaleString('en-US', small ? { maximumSignificantDigits: 3 } : { maximumFractionDigits: digits });
}
function bookLimitText({ state, limit, used, headroom }: Open): string {
  if (state === 'owner_only') return BOOK_LIMIT_STATES.owner_only;
  const share = (value: unknown) => (finite(value) ? percent(value) : UNAVAILABLE.toLowerCase());
  if (state === 'recorded' && finite(limit)) return `${percent(limit)} of equity, used ${share(used)}, headroom ${share(headroom)}${finite(headroom) && headroom < 0 ? ' (limit breached)' : ''}`;
  return state === 'not_set' && finite(used) ? `${BOOK_LIMIT_STATES.not_set}, used ${percent(used)} of equity` : own(BOOK_LIMIT_STATES, state) ?? UNAVAILABLE;
}
function bookView(book: Open): BookView {
  const { state, positions_total: total, positions_without_mark: unmarked, unfinished_session: later } = book;
  const name = sentence(book.contestant) || sentence(book.contestant_id) || NOT_RECORDED;
  const started = has(later) ? `A later paper day (${sentence(later)}) was started but is not finished.` : '';
  if (state !== 'recorded') {
    const damaged = state === 'damaged'; const problem = own(BOOK_PROBLEMS, book.problem) ?? codeWords(book.problem).toLowerCase();
    const session = has(book.session) ? ` (${sentence(book.session)})` : '';
    return { title: `${name}: ${damaged ? 'Damaged record' : 'No paper days'}`, rows: [], positions: [], notes: started ? [started] : [],
      message: damaged ? `The newest paper day${session} cannot be used: ${problem}. No earlier day is shown in its place.` : 'No completed paper day is recorded for this contestant yet.' };
  }
  const positions = records(book.positions).map(item => [sentence(item.symbol), own(SIDES, item.side) ?? UNAVAILABLE, figure(item.quantity, 4), figure(item.mark, 4), figure(item.notional), figure(item.cost_basis)]);
  return {
    title: `${name}: ${total === 0 ? 'No open paper positions' : `${String(total)} open paper position${total === 1 ? '' : 's'}`}`,
    message: total === 0 ? 'No open paper positions.' : null, positions,
    rows: [
      ['Decided in session', words(book.session)], ['Marked in session', words(book.marked_session)], ['Open positions', String(total)],
      ['Gross exposure', figure(book.gross_exposure)], ['Net exposure', figure(book.net_exposure)], ['Cash', figure(book.cash)], ['Equity', figure(book.equity)],
      ['Max gross exposure', bookLimitText(record(book.max_gross))], ['Max position weight', bookLimitText(record(book.max_position_weight))],
      ...(has(book.record_digest) ? [['Record digest', sentence(book.record_digest)] as Row] : []),
    ],
    notes: [
      ...(book.synthetic === true ? ['The prices of this book are synthetic.'] : []),
      ...(finite(total) && total > positions.length ? [`Showing the largest ${positions.length} of ${total} positions. The totals cover all of them.`] : []),
      ...(Number.isSafeInteger(unmarked) && (unmarked as number) > 0 ? [`Positions without a recorded mark: ${String(unmarked)}. Totals that need it are unavailable.`] : []),
      ...(started ? [`${started} This book is the one from before that day.`] : []),
    ],
  };
}

/** The Paper positions & exposure card, or null for an answer that cannot be used. A figure without a
 * value is unavailable, never 0. `message` replaces the books. */
export function tradingExposure(answer: unknown): ExposureView | null {
  if (!isExposure(answer)) return null;
  const { posture, latest_paper_season: season } = answer;
  const rows: Row[] = [['Mode', own(PROMOTION_MODES, posture.state) ?? PROMOTION_MODES.not_determined], ['Live execution', 'Disabled']];
  const message = paperMessage(season);
  if (message) return { rows, message, books: [], notes: [] };
  const { contestants_total: total, unreadable_seasons: skipped } = season; const books = records(season.books).map(bookView);
  return {
    rows: [...rows, ['Season', words(season.season_id)], ['Last recorded', words(season.last_recorded_at)], ['Contestants', String(total)]],
    message: books.length ? null : 'No contestant has joined this season yet.',
    books,
    notes: [
      ...(finite(total) && total > books.length ? [`Showing the first ${books.length} of ${total} contestants.`] : []),
      ...(finite(skipped) && skipped > 0 ? [`Paper seasons that could not be read: ${skipped}. One of them could be newer than this one.`] : []),
      ...(season.truncated === true ? ['There are more paper seasons than were checked, so a newer one could exist.'] : []),
    ],
  };
}

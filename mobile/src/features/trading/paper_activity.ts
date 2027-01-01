/** The recent paper activity card, aligned with desktop/trading-terms.mjs. */
import { isPaperActivity } from '../../api/validators';
import { records } from './model';
import { sentence } from './promotion';
import { codeWords, finite, NOT_RECORDED, own, paperMessage, whole, words, type Row } from './risk';

export interface PaperActivityView { seasonMessage: string | null; seasonRows: Row[]; activity: string[][]; sessions: string[][]; notes: string[] }

const SESSION_STATES = { scored: 'Scored', void: 'Void', not_scored: 'Not scored' };
/** Said on the card itself, so that an entry is not read as a trade. */
export const PAPER_ACTIVITY_NOTE = 'From the ledger of the latest paper season. An entry is a forecast recorded for a session, not an order or a fill.';
export const PAPER_ACTIVITY_HEADS = { activity: ['What happened', 'Session', 'Contestant', 'Recorded'],
  sessions: ['Session', 'State', 'Entries', 'Missed the cutoff', 'Contestants scored'] };
export const has = (value: unknown): boolean => typeof value === 'string' && value !== '';

/** The recent paper activity card, or null for an answer that cannot be used. Without a usable
 * season, `seasonMessage` replaces the season's rows and lists. */
export function tradingPaperActivity(answer: unknown): PaperActivityView | null {
  if (!isPaperActivity(answer)) return null;
  const season = answer.latest_paper_season;
  const message = paperMessage(season);
  if (message) return { seasonMessage: message, seasonRows: [], activity: [], sessions: [], notes: [] };
  const { scored_days: scored, scheduled_days: scheduled, activity_total: rows, sessions_total: days, unreadable_seasons: skipped } = season;
  // A record without a session or a contestant is about the whole season or session.
  const activity = records(season.activity).map((item): string[] => [sentence(item.detail) || codeWords(item.kind), has(item.trading_date) ? sentence(item.trading_date) : 'None',
    sentence(item.contestant) || (has(item.contestant_id) ? sentence(item.contestant_id) : 'None'), words(item.recorded_at)]);
  const sessions = records(season.sessions).map((item): string[] => [words(item.trading_date), own(SESSION_STATES, item.state) ?? NOT_RECORDED,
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

/** The Paper contestants & promotion readiness card, aligned with desktop/trading-terms.mjs. */
import type { Open } from '../../api/types';
import { isContestants } from '../../api/validators';
import { figure } from './exposure';
import { records } from './model';
import { dayCount } from './order_health';
import { has } from './paper_activity';
import { NOT_SHOWN, PERFORMANCE_PROBLEMS } from './performance';
import { GATES, PROMOTION_MODES, sentence } from './promotion';
import { codeWords, finite, NOT_RECORDED, own, paperMessage, record, words, type Row } from './risk';

export interface ContestantView { title: string; message: string | null; rows: Row[]; reasons: string[]; notes: string[] }
export interface ContestantsView { summary: string; reasons: string[]; rows: Row[]; message: string | null; contestants: ContestantView[]; notes: string[] }

/** Said on the card itself, so that no posture is read as an approval. */
export const CONTESTANTS_NOTE = 'Where each contestant of the latest paper season stands. Promotion readiness is a statement about the paper record: it approves nothing, and live promotion is disabled. The promotion gates are judged by the season ledger only, not by the paper-day files, so the two can differ for one contestant.';
const PAPER_PROMOTION = { eligible: 'Eligible on paper record', blocked: 'Blocked', not_determined: 'Not determined' };
const CONTESTANT_STATES = {
  active: 'Active', waiting_on_paper_day: 'Waiting on paper day', day_missing: 'Paper day missing', damaged: 'Damaged record', abandoned: 'Abandoned', not_read: 'Paper days not read',
};
const postureText = (state: unknown): string => own(PAPER_PROMOTION, state) ?? PAPER_PROMOTION.not_determined;
/** The server's own sentence. A gate is named, because its sentence alone may not say which one it is. */
function reasonText({ code, detail }: Open): string {
  const gate = GATES.find(([, name]) => name === code);
  const text = sentence(detail) || codeWords(code);
  return gate ? `${gate[0]}: ${text}` : text;
}
function stateMessage(item: Open, files: number): string | null {
  switch (item.state) {
    case 'waiting_on_paper_day': return has(item.unfinished_session) ? `The paper day of ${sentence(item.unfinished_session)} was started but is not finished.` : 'No paper day is recorded for this contestant yet.';
    case 'day_missing': return `The season's ledger has an entry for ${sentence(item.missing_session)}, but there is no paper day file for it: the file is missing, or that day was not run as a paper day.`;
    case 'damaged': return `${has(item.problem_session) ? `The paper day of ${sentence(item.problem_session)}` : 'The record of paper days'} cannot be used: ${own(PERFORMANCE_PROBLEMS, item.problem) ?? codeWords(item.problem).toLowerCase()}. No count of paper days is shown, because the files cannot be relied on.`;
    case 'abandoned': return `The latest paper day, ${sentence(item.last_abandoned_session)}, was abandoned by the operator.`;
    case 'not_read': return `This contestant has ${dayCount(files, 'completed or abandoned paper')}, but ${files === 1 ? 'it was not' : 'none was'} read, because one answer reads a limited amount of data. The counts are complete, but the condition of the files is not known.`;
    default: return null;
  }
}
function contestantView(item: Open): ContestantView {
  const { state, days_verified: verified } = item; const promotion = record(item.promotion);
  const name = sentence(item.contestant) || sentence(item.contestant_id) || NOT_RECORDED;
  const damaged = state === 'damaged'; const files = Number(item.completed_days) + Number(item.abandoned_days); const posture = postureText(promotion.state);
  const limited = item.budget_reached ? 'one answer reads a limited amount of data' : 'there are more paper days than one answer reads';
  const dayRow = (label: string, days: unknown): Row => [label, damaged ? NOT_SHOWN : figure(days)];
  return {
    title: `${name}: ${own(CONTESTANT_STATES, state) ?? NOT_RECORDED}${damaged ? '' : `, ${dayCount(item.completed_days, 'completed paper')}`}. Promotion: ${posture}`, message: stateMessage(item, files),
    rows: [
      dayRow('Completed paper days', item.completed_days), dayRow('Abandoned paper days', item.abandoned_days), dayRow('Pending paper days', item.pending_days), dayRow('Missing paper days', item.missing_days),
      ['Latest completed session', damaged ? NOT_SHOWN : words(item.last_session)], ['Latest ledger entry', words(item.last_entry_session)], ['Ledger entry recorded', words(item.last_entry_at)],
      ['Paper-day files verified', damaged ? NOT_SHOWN : `${String(verified)} of ${files}`],
      ['Promotion posture', posture], ['Promotion gates passed', `${records(promotion.gates).filter(gate => gate.state === 'passed').length} of ${GATES.length}`], ['Live promotion', 'Disabled'],
      ...(has(item.record_digest) ? [['Newest record digest', sentence(item.record_digest)] as Row] : []),
    ],
    reasons: records(promotion.reasons).map(reasonText),
    notes: [
      ...(has(item.unfinished_session) && state !== 'waiting_on_paper_day' ? [`A paper day (${sentence(item.unfinished_session)}) was started but is not finished.`] : []),
      ...(state === 'day_missing' && files > 0 ? ['No paper-day file was read, because a paper day is missing.'] : []),
      ...(finite(verified) && verified > 0 && item.verification_truncated ? [`Only the newest ${verified} of ${dayCount(files, 'completed or abandoned paper')} ${verified === 1 ? 'was' : 'were'} read and verified, because ${limited}.`] : []),
      ...(promotion.state === 'eligible' && (damaged || state === 'day_missing' || state === 'not_read') ? ['Eligible is judged by the season ledger only. It does not mean that the paper-day files are in order.'] : []),
    ],
  };
}

/** The Paper contestants & promotion readiness card, or null for an answer that cannot be used. A count without a value
 * is never 0. `message` replaces the contestants. */
export function tradingContestants(answer: unknown): ContestantsView | null {
  if (!isContestants(answer)) return null;
  const { posture, promotion, latest_paper_season: season } = answer;
  const head = { summary: sentence(promotion.summary), reasons: promotion.reasons.map(reasonText) };
  const rows: Row[] = [['Mode', own(PROMOTION_MODES, posture.state) ?? PROMOTION_MODES.not_determined], ['Live execution', 'Disabled'], ['Live promotion', 'Disabled'], ['Promotion readiness', postureText(promotion.state)]];
  const message = paperMessage(season);
  if (message) return { ...head, rows, message, contestants: [], notes: [] };
  const { contestants_total: total, unreadable_seasons: skipped } = season; const contestants = records(season.contestants).map(contestantView);
  return {
    ...head,
    rows: [...rows, ['Season', words(season.season_id)], ['Last recorded', words(season.last_recorded_at)], ['Contestants', String(total)],
      ['Promotion by contestant', `${String(total)} contestant${total === 1 ? '' : 's'}: ${String(promotion.contestants_eligible)} eligible on paper record, ${String(promotion.contestants_blocked)} blocked, ${String(promotion.contestants_not_determined)} not determined`]],
    message: contestants.length ? null : 'No contestant has joined this season yet.',
    contestants,
    notes: [
      ...(finite(total) && total > contestants.length ? [`Showing the first ${contestants.length} of ${total} contestants.`] : []),
      ...(finite(skipped) && skipped > 0 ? [`Paper seasons that could not be read: ${skipped}. One of them could be newer than this one.`] : []),
      ...(season.truncated === true ? ['There are more paper seasons than were checked, so a newer one could exist.'] : []),
    ],
  };
}

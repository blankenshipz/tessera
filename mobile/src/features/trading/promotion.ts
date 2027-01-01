/** The promotion readiness card, aligned with desktop/trading-terms.mjs. */
import type { Open } from '../../api/types';
import { isPromotionReadiness } from '../../api/validators';
import { records } from './model';
import { codeWords, finite, NOT_RECORDED, own, paperMessage, percent, record, words, type Row } from './risk';

type Status = 'eligible' | 'blocked' | 'not_determined';
export interface PromotionView { status: string; tone: string; reasons: string[]; postureRows: Row[]; seasonMessage: string | null; seasonRows: Row[]; contestants: { title: string; rows: Row[] }[]; notes: string[] }

const PROMOTION: Record<Status, string> = { eligible: 'Eligible on the paper record', blocked: 'Blocked', not_determined: 'Not determined' };
const PROMOTION_TONES: Record<Status, string> = { eligible: 'good', blocked: 'warn', not_determined: 'neutral' };
export const PROMOTION_MODES = { data_only: 'Data only, without a Trading plan', paper: 'Paper, with a locked Trading plan', not_determined: 'Not determined' };
const GATE_STATES = { passed: 'Passed', failed: 'Failed', not_recorded: 'Not recorded', not_determined: 'Not determined' };
export const GATES = [['Primary comparison', 'primary_comparison'], ['Coverage', 'coverage'], ['Scored sessions', 'scored_sessions'],
  ['Drawdown', 'drawdown'], ['Stop monitors', 'stop_monitors'], ['Planned test', 'planned_test']] as const;
export const sentence = (value: unknown): string => (typeof value === 'string' ? value.slice(0, 300) : '');

/** The state first, then its figures, the server's own sentence and when a monitor result was recorded. A gate
 * the answer leaves out is not recorded. */
function gateText(gate: unknown): string {
  const { gate: name, state, value, required, detail, recorded_at: at } = record(gate);
  const figures = name === 'coverage' && finite(value) && finite(required) ? `${percent(value)}, ${percent(required)} needed.`
    : name === 'drawdown' && finite(value) ? `${percent(value)}, cap ${percent(required).toLowerCase()}.` : '';
  return [`${own(GATE_STATES, state) ?? NOT_RECORDED}.`, figures, sentence(detail), typeof at === 'string' && at ? `Result recorded ${at.slice(0, 40)}.` : ''].filter(Boolean).join(' ');
}
function contestantView(item: Open, overall: Status): { title: string; rows: Row[] } {
  const gates = records(item.gates); const found = GATES.map(([label, name]) => [label, gates.find(gate => gate.gate === name)] as const);
  const named = (states: (state: unknown) => boolean) => found.filter(([, gate]) => states(record(gate).state)).map(([label]) => label.toLowerCase()).join(', ');
  const failed = named(state => state === 'failed'); const open = named(state => state !== 'failed' && state !== 'passed');
  // Never better than its own gates or than the whole answer.
  const state: Status = failed || item.state === 'blocked' ? 'blocked' : !open && item.state === 'eligible' && overall === 'eligible' ? 'eligible' : 'not_determined';
  const why = [failed && `failed: ${failed}`, open && `no usable record: ${open}`].filter(Boolean).join('; ');
  const name = sentence(item.label) || NOT_RECORDED;
  return { title: `${name}: ${PROMOTION[state]}${why ? ` (${why})` : state === 'eligible' ? '' : ' (every gate passed, but see the reasons above)'}`,
    rows: [['Contestant', words(item.contestant_id)], ...found.map(([label, gate]): Row => [label, gateText(gate)])] };
}

/** The promotion readiness card, or null for an answer that cannot be used. It says eligible only
 * when every part of the answer agrees. Without a usable season, `seasonMessage` replaces the
 * season's rows and contestants. */
export function tradingPromotionReadiness(answer: unknown): PromotionView | null {
  if (!isPromotionReadiness(answer)) return null;
  const { posture, promotion, live_execution: live, live_approval: approval, latest_paper_season: season } = answer;
  const given = records(promotion.reasons).map(reason => sentence(reason.detail) || codeWords(reason.code));
  const sound = posture.state === 'paper' && season.state === 'ok' && season.promotable === true && season.unreadable_seasons === 0 && season.truncated === false
    && given.length === 0 && finite(season.contestants_eligible) && season.contestants_eligible > 0;
  const state: Status = promotion.state === 'blocked' ? 'blocked' : promotion.state === 'eligible' && sound ? 'eligible' : 'not_determined';
  const reasons = given.length || state === 'eligible' ? given : ['The server gave no usable reason.'];
  const postureRows: Row[] = [['Mode', own(PROMOTION_MODES, posture.state) ?? PROMOTION_MODES.not_determined], ['Live execution', codeWords(record(live).status)],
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

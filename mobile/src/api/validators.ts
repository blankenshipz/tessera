import { ApiError } from '../core/errors';
import { isRecord } from '../core/format';
import type {
  McpApprovalFilter, McpApprovalStatus, McpCallFilter, McpCallOutcome, McpConnectionFilter, McpGrantFilter, McpGrantStatus, Open, PageArg,
} from './types';

/** Identifier and bound checks with the desktop's patterns. All throw before any request. */
export function invalid(message: string): never { throw new ApiError('invalid', message); }

function matching(pattern: RegExp, message: string) {
  return (value: unknown): string => {
    if (typeof value !== 'string' || !pattern.test(value)) invalid(message);
    return encodeURIComponent(value);
  };
}

export const resourceId = matching(/^[a-zA-Z0-9_-]{1,128}$/, 'Invalid resource identifier.');
export const operationId = matching(/^[0-9a-f]{32}$/, 'Invalid operation identifier.');
export const planDigest = matching(/^[0-9a-f]{64}$/, 'Invalid plan digest.');
export const agentName = matching(/^[a-z][a-z0-9_-]{0,63}$/, 'Invalid agent name.');
export const waveLabel = matching(/^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$/, 'Invalid wave label.');
export const experimentDefinitionId = matching(/^rexp_[0-9a-f]{32}$/, 'Invalid experiment identifier.');
export const securityId = matching(/^sm_[0-9a-f]{16}$/, 'Invalid security identifier.');
export const secProposalId = matching(/^smp_[0-9a-f]{32}$/, 'Invalid proposal identifier.');
export const seasonId = matching(/^[a-z0-9][a-z0-9_-]{0,63}$/, 'Invalid season identifier.');
export const scenario = matching(/^[a-z0-9_]{1,64}$/, 'Invalid preview scenario.');
export const ticker = matching(/^[A-Za-z0-9][A-Za-z0-9.-]{0,31}$/, 'Enter a ticker of at most 32 letters, digits, dots or hyphens.');
export const policyRef = matching(/^[a-z][a-z0-9_-]{0,63}@[a-f0-9]{64}$/, 'Invalid policy reference.');
export const pinDigest = matching(/^[a-f0-9]{64}$/, 'Invalid plan pin digest.');
// Owner inbox, with the control plane's own patterns. A cursor is opaque and is never shortened.
export const inboxItemId = matching(/^[a-z_]{1,64}:[A-Za-z0-9_.:~-]{1,520}$/, 'Invalid inbox item identifier.');
export const inboxCursor = matching(/^[A-Za-z0-9_-]{1,1996}={0,2}$/, 'Invalid inbox cursor.');
export const inboxKind = matching(/^[a-z_]{1,64}$/, 'Invalid inbox item kind.');
const dayText = matching(/^[0-9]{4}-[0-9]{2}-[0-9]{2}$/, 'Enter a date as YYYY-MM-DD.');
const instantText = matching(/^[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}Z$/, 'Enter a time as YYYY-MM-DDTHH:MM:SSZ.');

export function day(value: unknown): string {
  const text = dayText(value);
  if (new Date(`${text}T00:00:00Z`).toJSON()?.slice(0, 10) !== text) invalid('Enter a date as YYYY-MM-DD.');
  return text;
}
export function instant(value: unknown): string {
  const text = instantText(value);
  if (!Number.isFinite(Date.parse(String(value)))) invalid('Enter a time as YYYY-MM-DDTHH:MM:SSZ.');
  return text;
}
/** Run and question identifiers may contain dots, but a bare dot segment would be
 * normalized out of the URL and address a different route. */
export function agentRunId(value: unknown): string {
  if (typeof value !== 'string' || !/^[A-Za-z0-9_.:-]{1,128}$/.test(value) || value === '.' || value === '..') {
    invalid('Invalid agent run or question identifier.');
  }
  return encodeURIComponent(value);
}
export function moduleId(value: unknown): string {
  if (typeof value !== 'string' || value.length > 200 || !/^[a-z][a-z0-9_]*(\.[a-z][a-z0-9_]*)+$/.test(value)) {
    invalid('Invalid module identifier.');
  }
  return encodeURIComponent(value);
}
export function validCommandKey(value: unknown): value is string {
  return typeof value === 'string' && /^[a-zA-Z0-9_-]{1,128}$/.test(value);
}
export function boundedInteger(value: unknown, min: number, max: number, message: string): number {
  if (!Number.isSafeInteger(value) || (value as number) < min || (value as number) > max) invalid(message);
  return value as number;
}
export function pageQuery({ offset = 0, limit = 100 }: PageArg = {}): string {
  boundedInteger(offset, 0, Number.MAX_SAFE_INTEGER, 'Invalid page bounds.');
  boundedInteger(limit, 1, 200, 'Invalid page bounds.');
  return `offset=${offset}&limit=${limit}`;
}
/** Whether an answer has the two parts of the risk and regime record that a screen reads. */
export function isRiskRegime(value: unknown): value is Open & { guardrails: Open; latest_paper_run: Open } {
  return isRecord(value) && isRecord(value.guardrails) && isRecord(value.latest_paper_run);
}
/** Whether an answer has the parts of the promotion readiness record that a screen reads. */
export function isPromotionReadiness(value: unknown): value is Open & { posture: Open; promotion: Open; latest_paper_season: Open } {
  return isRecord(value) && isRecord(value.posture) && isRecord(value.promotion) && isRecord(value.latest_paper_season);
}
/** Whether an answer has the season of the paper activity record, and both of its lists when the season is usable. */
export function isPaperActivity(value: unknown): value is Open & { latest_paper_season: Open } {
  if (!isRecord(value) || !isRecord(value.latest_paper_season)) return false;
  const { state, activity, sessions } = value.latest_paper_season;
  return state !== 'ok' || (Array.isArray(activity) && Array.isArray(sessions));
}
/** Whether an answer has the parts of the risk limits record that a screen reads. */
export function isRiskLimits(value: unknown): value is Open & { posture: Open; guardrails: Open; policy: Open; notices: unknown[] } {
  return isRecord(value) && isRecord(value.posture) && isRecord(value.guardrails) && isRecord(value.policy) && Array.isArray(value.notices);
}
/** Whether an answer has the parts of the policy history record that a screen reads. A list that contradicts its own
 * state is not usable, so a missing change is never shown as no change. */
export function isPolicyHistory(value: unknown): value is Open & { posture: Open; policy: Open; kill_switch: Open; module: Open; history: Open & { changes: Open[] } } {
  if (!isRecord(value) || ![value.posture, value.policy, value.kill_switch, value.module].every(isRecord) || !isRecord(value.history)) return false;
  const { state, plan_changes: plans, total, changes } = value.history;
  if ((plans !== 'included' && plans !== 'owner_only') || !Array.isArray(changes) || !changes.every(isRecord)) return false;
  if (state === 'recorded') return changes.length > 0 && typeof total === 'number' && Number.isFinite(total) && total >= changes.length;
  return changes.length === 0 && (state === 'none_recorded' || state === 'restricted' || state === 'unreadable');
}
/** Whether an answer has the list of recent campaigns. As on the desktop, one malformed record does not refuse the
 * whole answer: whoever summarizes the list says how many records it could not recognize. */
export function isRecentCampaigns(value: unknown): value is Open & { campaigns: unknown[] } {
  return isRecord(value) && Array.isArray(value.campaigns);
}
const finiteOrNull = (value: unknown): boolean => value === null || value === undefined || Number.isFinite(value);
const count = (value: unknown): value is number => Number.isSafeInteger(value) && (value as number) >= 0;
const isExposurePosition = (item: unknown): boolean => isRecord(item) && typeof item.symbol === 'string' && item.symbol !== '' && (item.side === 'long' || item.side === 'short')
  && Number.isFinite(item.quantity) && [item.mark, item.notional, item.cost_basis].every(finiteOrNull);
const isBookLimit = (item: unknown): boolean => isRecord(item) && ['recorded', 'not_set', 'owner_only', 'not_recorded'].includes(item.state as string)
  && [item.limit, item.used, item.headroom].every(finiteOrNull);
function isExposureBook(book: unknown): boolean {
  if (!isRecord(book)) return false;
  const { state, positions, positions_total: total } = book;
  if (state !== 'recorded') return state === 'no_paper_days' || state === 'damaged';
  return book.price_basis === 'adjusted_tape' && Array.isArray(positions) && positions.every(isExposurePosition)
    && count(total) && total >= positions.length && (total === 0 || positions.length > 0)
    && [book.gross_exposure, book.net_exposure, book.cash, book.equity].every(finiteOrNull) && isBookLimit(book.max_gross) && isBookLimit(book.max_position_weight);
}
/** Whether an answer is a paper positions and exposure record that a screen can show. One that does not say that it is
 * paper with live execution disabled is not usable, nor is a list that contradicts its own count. */
export function isExposure(value: unknown): value is Open & { posture: Open; latest_paper_season: Open } {
  if (!isRecord(value) || value.mode !== 'paper' || !isRecord(value.live_execution) || value.live_execution.status !== 'disabled') return false;
  const { posture, latest_paper_season: season } = value;
  if (!isRecord(posture) || !isRecord(season)) return false;
  const { state, books, contestants_total: total } = season;
  return state !== 'ok' || (Array.isArray(books) && books.every(isExposureBook) && count(total) && total >= books.length && (total === 0 || books.length > 0));
}
const flag = (value: unknown): value is boolean => typeof value === 'boolean';
const text = (value: unknown): value is string => typeof value === 'string' && value !== '';
const textOrNull = (value: unknown): boolean => value === null || value === undefined || text(value);
const isAbandonedDay = (item: unknown): boolean => isRecord(item) && text(item.session) && textOrNull(item.reason) && (item.reason_truncated === null || item.reason_truncated === undefined || flag(item.reason_truncated));
/** The counts must agree with each other, and an order that a paper day cannot record has no count. */
function isOrderCounts(orders: unknown): boolean {
  if (!isRecord(orders)) return false;
  const { submitted, filled, partially_filled: partial, unfilled, buys, sells } = orders;
  return count(submitted) && count(filled) && count(partial) && count(unfilled) && count(buys) && count(sells)
    && filled + partial + unfilled === submitted && buys + sells === submitted && [orders.skipped, orders.blocked, orders.rejected].every(value => value === null || value === undefined);
}
function isOrderContestant(item: unknown): boolean {
  if (!isRecord(item)) return false;
  const { state, paper_days: days, abandoned_days: abandoned, recent_abandoned: recent, guard_interventions: made } = item;
  if (state === 'damaged') return true;
  // Without a count, there are days and none was read.
  const unread = (value: unknown, more: unknown) => value === null && more === true;
  const given = unread(abandoned, item.abandoned_days_truncated) ? 0 : abandoned;
  if (!count(given) || !flag(item.paper_days_truncated) || !flag(item.abandoned_days_truncated) || !Array.isArray(recent) || !recent.every(isAbandonedDay)
    || recent.length > given || (given > 0 && !recent.length)) return false;
  if (state === 'not_read') return unread(days, item.paper_days_truncated);
  if (!count(days)) return false;
  if (state === 'no_paper_days') return days === 0;
  const daysOrNull = (value: unknown) => value === null || value === undefined || (count(value) && value <= days);
  return state === 'recorded' && days > 0 && text(item.last_session) && textOrNull(item.last_fill_session) && isOrderCounts(item.orders)
    && daysOrNull(item.days_without_orders) && daysOrNull(item.guard_trimmed_days) && (made === null || made === undefined || count(made));
}
/** Whether an answer is a paper order and execution health record that a screen can show. One that does not say that
 * it is paper with live execution disabled is not usable, nor is one whose counts contradict each other. */
export function isOrderHealth(value: unknown): value is Open & { posture: Open; latest_paper_season: Open } {
  if (!isRecord(value) || value.mode !== 'paper' || !isRecord(value.live_execution) || value.live_execution.status !== 'disabled') return false;
  const { posture, latest_paper_season: season } = value;
  if (!isRecord(posture) || !isRecord(season)) return false;
  const { state, contestants, contestants_total: total } = season;
  return state !== 'ok' || (Array.isArray(contestants) && contestants.every(isOrderContestant) && count(total) && total >= contestants.length && (total === 0 || contestants.length > 0));
}
/** The return, the drawdown and the counts of days are there together when every day was read, and not at all otherwise. */
function isPerformanceCurve(item: Open, days: number): boolean {
  const { cumulative_return_pct: gain, max_drawdown_pct: fall, winning_days: winning, losing_days: losing, flat_days: flat } = item;
  if (item.paper_days_truncated === true) return days > 1 && [gain, fall, winning, losing, flat].every(value => value === null || value === undefined);
  return Number.isFinite(gain) && Number.isFinite(fall) && (fall as number) >= 0 && count(winning) && count(losing) && count(flat) && winning + losing + flat === days;
}
function isPerformanceContestant(item: unknown): boolean {
  if (!isRecord(item)) return false;
  const { state, paper_days: days, paper_days_truncated: truncated, budget_reached: budget } = item;
  if (state === 'damaged') return true;
  if (!count(days) || !flag(truncated) || !flag(budget) || (budget && !truncated)) return false;
  if (state === 'day_missing') {
    const figures = [item.starting_equity, item.latest_equity, item.cumulative_return_pct, item.max_drawdown_pct, item.winning_days, item.losing_days, item.flat_days];
    return text(item.missing_session) && !truncated && (days === 0 || text(item.last_session)) && figures.every(value => value === null || value === undefined);
  }
  if (item.missing_session !== null && item.missing_session !== undefined) return false;
  if (state === 'no_paper_days') return days === 0 && !truncated;
  if (days === 0 || !text(item.last_session)) return false;
  if (state === 'not_read') return budget;
  return state === 'recorded' && textOrNull(item.marked_session) && finiteOrNull(item.starting_equity) && finiteOrNull(item.latest_equity) && isPerformanceCurve(item, days);
}
/** Whether an answer is a paper performance and drawdown record that a screen can show. One that does not say that it is
 * paper with live execution disabled is not usable, nor is one whose figures contradict each other. */
export function isPerformance(value: unknown): value is Open & { posture: Open; latest_paper_season: Open } {
  if (!isRecord(value) || value.mode !== 'paper' || !isRecord(value.live_execution) || value.live_execution.status !== 'disabled') return false;
  const { posture, latest_paper_season: season } = value;
  if (!isRecord(posture) || !isRecord(season)) return false;
  const { state, contestants, contestants_total: total } = season;
  return state !== 'ok' || (Array.isArray(contestants) && contestants.every(isPerformanceContestant) && count(total) && total >= contestants.length && (total === 0 || contestants.length > 0));
}
const absent = (value: unknown): boolean => value === null || value === undefined;
const PROMOTION_GATES = ['primary_comparison', 'coverage', 'scored_sessions', 'drawdown', 'stop_monitors', 'planned_test'];
const isReason = (item: unknown): item is Open => isRecord(item) && (item.effect === 'blocks' || item.effect === 'unknown') && (text(item.detail) || text(item.code));
const isGate = (item: unknown): item is Open => isRecord(item) && ['passed', 'failed', 'not_recorded', 'not_determined'].includes(item.state as string) && textOrNull(item.detail);
/** The state must follow from its reasons, and no answer may leave out that live promotion is disabled. */
function isPosture(item: unknown): item is Open & { reasons: Open[] } {
  return isRecord(item) && ['eligible', 'blocked', 'not_determined'].includes(item.state as string) && isRecord(item.live_promotion) && item.live_promotion.state === 'disabled'
    && Array.isArray(item.reasons) && item.reasons.every(isReason) && (item.state === 'eligible') === (item.reasons.length === 0)
    && (item.state !== 'blocked' || item.reasons.some(reason => reason.effect === 'blocks'));
}
function isContestantPosture(item: unknown): item is Open {
  if (!isPosture(item)) return false;
  const { gates, state } = item;
  if (!Array.isArray(gates) || gates.length !== PROMOTION_GATES.length || !gates.every(isGate) || !PROMOTION_GATES.every(name => gates.some(gate => gate.gate === name))) return false;
  return gates.some(gate => gate.state === 'failed') ? state === 'blocked' : state !== 'eligible' || gates.every(gate => gate.state === 'passed');
}
/** The counts, the sessions and the status must agree with each other. */
function isPaperContestant(item: unknown): item is Open & { promotion: Open } {
  if (!isRecord(item) || !isContestantPosture(item.promotion) || ![item.last_entry_session, item.last_entry_at, item.record_digest, item.problem, item.problem_session].every(textOrNull)) return false;
  const { state, completed_days: completed, abandoned_days: abandoned, pending_days: pending, missing_days: missing, days_verified: verified, verification_truncated: truncated, budget_reached: budget } = item;
  const sessions = [item.last_session, item.last_abandoned_session, item.unfinished_session, item.missing_session];
  if (state === 'damaged') return [completed, abandoned, pending, missing, verified, item.record_digest, ...sessions].every(absent);
  if (!count(completed) || !count(abandoned) || !count(pending) || !count(missing)) return false;
  if (![completed, abandoned, pending, missing].every((days, index) => (days > 0 ? text(sessions[index]) : absent(sessions[index])))) return false;
  const files = completed + abandoned;
  if (!count(verified) || verified > files || !flag(truncated) || !flag(budget) || truncated !== (verified < files) || (budget && !truncated)) return false;
  if (state === 'day_missing' || missing > 0) return state === 'day_missing' && missing > 0;
  if (state === 'not_read' || (files > 0 && verified === 0)) return state === 'not_read' && budget && verified === 0;
  if (state === 'waiting_on_paper_day') return pending > 0 || files === 0;
  return state === 'active' ? completed > 0 && pending === 0 : state === 'abandoned' && abandoned > 0;
}
/** The counts are of every contestant, listed or not, so no fewer than those listed. */
function isPromotionCounts(promotion: Open, contestants: { promotion: Open }[], total: number): boolean {
  const { contestants_eligible: eligible, contestants_blocked: blocked, contestants_not_determined: open } = promotion;
  if (!count(eligible) || !count(blocked) || !count(open) || eligible + blocked + open !== total || (promotion.state === 'eligible') !== (eligible > 0)) return false;
  const listed = (state: string) => contestants.filter(item => item.promotion.state === state).length;
  return listed('eligible') <= eligible && listed('blocked') <= blocked && listed('not_determined') <= open;
}
/** Whether an answer is a paper contestants and promotion readiness record that a screen can show. One that does not
 * say that it is paper with live execution, live approval and live promotion off is not usable, nor is one that
 * contradicts itself. The server never says eligible without a locked plan or while a newer season could exist. */
export function isContestants(value: unknown): value is Open & { posture: Open; promotion: Open & { reasons: Open[] }; latest_paper_season: Open } {
  if (!isRecord(value) || value.mode !== 'paper' || !isRecord(value.live_execution) || value.live_execution.status !== 'disabled' || !isRecord(value.live_approval) || value.live_approval.state !== 'none') return false;
  const { posture, promotion, latest_paper_season: season } = value;
  if (!isRecord(posture) || !isRecord(season) || !isPosture(promotion) || !text(promotion.summary)) return false;
  if (promotion.state !== 'blocked' && promotion.reasons.some(reason => reason.effect === 'blocks')) return false;
  if (promotion.state === 'eligible' && !(posture.state === 'paper' && season.state === 'ok' && season.unreadable_seasons === 0 && season.truncated === false)) return false;
  const { state, contestants, contestants_total: total } = season;
  return state !== 'ok' || (Array.isArray(contestants) && contestants.every(isPaperContestant) && count(total) && total >= contestants.length && (total === 0 || contestants.length > 0)
    && isPromotionCounts(promotion, contestants, total));
}
/** Trading pages are bounded at 100 items by the server. */
export function tradingPageQuery({ offset = 0, limit = 50 }: PageArg = {}): string {
  boundedInteger(limit, 1, 100, 'Invalid page bounds.');
  return pageQuery({ offset, limit });
}
export function interactionPageQuery(page: PageArg = {}): string {
  const query = pageQuery(page);
  if ((page.offset ?? 0) > 100000 || (page.limit ?? 100) > 100) invalid('Invalid page bounds.');
  return query;
}
export function oneOf<T extends string>(value: unknown, choices: readonly T[], message: string): T {
  if (!choices.includes(value as T)) invalid(message);
  return value as T;
}

// MCP connector lists, with the desktop's query names and order.
const MCP_GRANT_STATUSES: readonly McpGrantStatus[] = ['active', 'revoked'];
const MCP_APPROVAL_STATUSES: readonly McpApprovalStatus[] = ['pending', 'approved', 'denied', 'expired', 'consumed'];
const MCP_OUTCOMES: readonly McpCallOutcome[] = ['intent', 'succeeded', 'failed_definite', 'outcome_unknown', 'refused'];
/** A null filter is not sent. Anything else, an empty string included, must be a valid identifier. */
const filter = (name: string, value: string | null) => (value === null ? '' : `&${name}=${resourceId(value)}`);

export function mcpConnectionQuery({ connectorId = null, ...page }: McpConnectionFilter = {}): string {
  return pageQuery(page) + filter('connector_id', connectorId);
}
export function mcpGrantQuery({ connectionId = null, status = null, ...page }: McpGrantFilter = {}): string {
  if (status !== null) oneOf(status, MCP_GRANT_STATUSES, 'Invalid MCP grant status.');
  return pageQuery(page) + filter('connection_id', connectionId) + filter('status', status);
}
export function mcpApprovalQuery({ status = 'pending', ...page }: McpApprovalFilter = {}): string {
  return `${pageQuery(page)}&status=${oneOf(status, MCP_APPROVAL_STATUSES, 'Invalid MCP approval status.')}`;
}
export function mcpCallQuery({ agentId = null, personId = null, connectorId = null, outcome = null, ...page }: McpCallFilter = {}): string {
  if (outcome !== null) oneOf(outcome, MCP_OUTCOMES, 'Invalid MCP call outcome.');
  return pageQuery(page) + filter('agent_id', agentId) + filter('person_id', personId) + filter('connector_id', connectorId) + filter('outcome', outcome);
}

import { ApiError, isKind, UserError } from '../../core/errors';
import { cents, plainCode, shown } from '../../core/format';

/** Ports of the pure functions in desktop/inbox.mjs. The server decides what may be done: only an
 * item's `allowed_actions` are offered, and a decision names the digest and revision shown. */
export const PAGE = 50;
export const FIND_PAGE = 200;
const FIND_PAGES = 25;
/** A list older than this is refreshed before anything on it can be decided. */
export const STALE_MS = 5 * 60 * 1000;
export const OFFLINE = 'Changes are unavailable: the control plane is offline, read-only or not yet checked. What is shown may be out of date.';
export const STALE = 'This was read too long ago, or the last refresh failed. Refresh before you decide.';
/** Such a run has no inbox item, so an empty list must not suggest that every run goes on. */
export const ELSEWHERE = 'A run that waits for the unknown outcome of a request it sent needs no decision, so it is not listed here. The agents view shows it.';
export const CHANGED = 'This item changed or is no longer listed. Review it again before you decide.';

export interface AgentText { author_agent?: string | null; author_principal_id?: string | null; claimed_cost_cents?: unknown; [key: string]: unknown }
export interface InboxItem {
  item_id: string; kind: string; project_id: string | null; subject?: { kind?: string; id?: string } | null; subject_digest: string; revision: number;
  title?: string; reasons?: unknown[]; recommended_action?: string | null; recommended_by?: string | null; risk?: string; cost_cents?: number | null;
  deadline?: string | null; on_timeout?: string | null; state?: string; overdue?: boolean; allowed_actions?: string[]; agent?: string | null;
  agent_text?: AgentText | null; created_at?: string; [key: string]: unknown;
}
export interface InboxQuery { kind: string | null; includeSnoozed: boolean; cursor: string | null; limit: number }
export interface InboxPage { items: InboxItem[]; next_cursor: string | null; counts?: { total?: number; overdue?: number }; sources_unavailable: { source?: string }[] }
export interface DecisionBody { action: string; subject_digest: string; expected_revision: number; message?: string; agent?: string }
export interface DecisionInput { confirmed?: boolean; message?: string; agent?: string }
export interface DecisionReply { item_id?: string; action?: string; settled?: boolean; [key: string]: unknown }

const ACTIONS: Record<string, string> = {
  approve: 'Approve', reject: 'Reject', cancel: 'Cancel campaign', go: 'Go', no_go: 'No go', lock: 'Lock',
  answer: 'Answer', reviewed: 'Mark reviewed', close: 'Close', steer: 'Steer',
};
const EFFECTS: Record<string, string> = {
  approve: 'Runs the approval of this record as you, with all its checks. Approving can start work and spend up to the cost shown. It is not proof that anything ran.',
  reject: 'Nothing is approved. The record is closed as rejected.',
  cancel: 'Requests cancellation of the campaign. Running attempts stay unresolved until their end is observed; settled cost is not refunded.',
  go: 'Lets the campaign continue past this gate and spend within its cap.',
  no_go: 'Stops the campaign at this gate.',
  lock: 'Locks this exact experiment version as the plan that later work is held to.',
  answer: 'Your answer is information for the agent. It approves nothing.',
  reviewed: 'Records that you reviewed this. It approves nothing.',
  close: 'Records that you dealt with this. It approves, rejects and reruns nothing.',
  steer: 'Sends guidance to the agent. The item stays open and nothing is approved.',
};
const APPROVE_EFFECTS: Record<string, string> = {
  decision_request: 'Records your decision on this request. It grants no authority and approves no campaign by itself.',
  authority_request: 'Issues a grant with the bounds the agent asked for. Read them first.',
};
const KINDS: Record<string, string> = {
  campaign_approval: 'Campaign approval', gate_decision: 'Campaign gate', agent_question: 'Question from an agent', decision_request: 'Request for a decision',
  authority_request: 'Request for authority', experiment_or_module_change: 'Experiment or module change', research_review: 'Research review',
  trading_data_decision: 'Trading data decision', stuck_campaign: 'Stuck campaign',
};
const STATES: Record<string, string> = { open: 'New', acknowledged: 'Seen', snoozed: 'Snoozed', closed: 'Closed' };
const TIMEOUTS: Record<string, string> = {
  wait: 'It keeps waiting, or lapses undecided at its deadline. Nothing is approved.',
  stop: 'The agent says that it will stop its run. Nothing is approved.',
  continue_without: 'The agent says that it will go on without an answer, reading only. Nothing is approved.',
};
/** What time alone does to a kind of item that reports no fallback of its own. */
const UNDECIDED: Record<string, string> = {
  campaign_approval: 'The campaign keeps waiting for approval. Time alone approves nothing.',
  gate_decision: 'The gate stays undecided. Time alone decides nothing.',
  agent_question: 'The run keeps waiting for your answer until it ends, for example at its time limit.',
  decision_request: 'The request stays open, even after a deadline. Nothing is approved.',
  experiment_or_module_change: 'The change stays proposed. Time alone locks or approves nothing.',
  research_review: 'It stays listed. Time alone approves nothing.',
  trading_data_decision: 'It stays listed. Time alone approves nothing.',
  stuck_campaign: 'It stays listed until its findings are resolved, or the campaign ends or is being cancelled.',
};
const REASONS: Record<string, string> = {
  awaiting_approval: 'waits for approval', approval_lapsed: 'its approval lapsed, so it needs a new one', awaiting_answer: 'an agent run waits for your answer',
  decision_requested: 'an agent asked for a decision', authority_requested: 'an agent asked for authority', awaiting_lock: 'waits to be locked',
  amends_locked_version: 'changes a version that is already locked', review_requested: 'an agent asked for a review', awaiting_decision: 'waits for a decision',
  tier_approval_required: 'this review tier needs your approval', outcome_unknown: 'an earlier decision stopped before its result was known',
  involvement_hands_on: 'the involvement level is hands-on, so you decide', involvement_unknown: 'the involvement level could not be read, so you decide',
  involvement_amendment_needs_owner: 'amendments need you at this involvement level',
  // Findings of a stuck campaign; the platform adds what it suggests.
  campaign_blocked: 'the campaign is blocked', blocked_past_bound: 'the campaign has been blocked for too long by an attempt whose outcome is unknown',
  delegation_lapsed: 'the delegation that approved it lapsed', attempt_outcome_unknown: 'nobody knows yet whether an attempt ran or finished',
  stale_execution_lease: 'an execution lease ran out without a result', runner_lease_stale: 'the campaign runner stopped reporting', no_progress: 'the campaign makes no progress',
  salad_slot_mismatch: 'the remote compute service reports more work in progress than the platform has recorded',
  heavy_stage_on_local: 'a stage meant for remote compute runs on the local machine',
  heavy_stage_refused_local: 'a stage may not run on the local machine and waits for remote compute',
};
const UNKNOWN_ATTEMPTS = ['attempt_outcome_unknown', 'blocked_past_bound'];
const own = (map: Record<string, string>, name: string): string | undefined => (Object.hasOwn(map, name) ? map[name] : undefined);

/** A reason in words. A stuck finding is a code and a suggested step, `code: step`. */
export function reasonText(reason: unknown): string {
  const [, code, step] = /^([a-z][a-z0-9_]*): ?([a-z0-9_]+)$/.exec(String(reason)) ?? [];
  if (code === undefined || step === undefined) return own(REASONS, String(reason)) ?? plainCode(reason);
  if (code === 'rule') return `the rule “${step}” applies`;
  return `${own(REASONS, code) ?? plainCode(code)} (suggested: ${plainCode(step)})`;
}
export function stateText(item: InboxItem): string { return `${own(STATES, String(item?.state)) ?? shown(item?.state)}${item?.overdue ? ' · overdue' : ''}`; }

// -- counting and filtering what is loaded ----------------------------------------------------
// Both only choose what is drawn from the items that were already read. Neither asks the server
// for anything or marks an item.

/** The filters, as the state each one shows. `all` shows every item, whatever its state. */
export const FILTERS = [['all', 'All open'], ['open', 'New / unseen'], ['snoozed', 'Snoozed']] as const;
export type InboxShown = typeof FILTERS[number][0];
export function filterItems(items: InboxItem[], filter: InboxShown): InboxItem[] {
  return filter === 'all' ? [...items] : items.filter(item => item?.state === filter);
}
export interface InboxCounts { total: number; open: number; acknowledged: number; snoozed: number; other: number; overdue: number }
/** How many of these items are in each state. A state this client does not know is `other`. */
export function inboxCounts(items: InboxItem[]): InboxCounts {
  const counts: InboxCounts = { total: items.length, open: 0, acknowledged: 0, snoozed: 0, other: 0, overdue: 0 };
  for (const item of items) {
    const state = item?.state;
    counts[state === 'open' || state === 'acknowledged' || state === 'snoozed' ? state : 'other']++;
    if (item?.overdue) counts.overdue++;
  }
  return counts;
}
const plural = (count: number, one: string) => `${count} ${one}${count === 1 ? '' : 's'}`;
/** The loaded items in one line. Snoozed items that were not asked for are not counted as none. */
export function countsText(counts: InboxCounts, { includesSnoozed = false }: { includesSnoozed?: boolean } = {}): string {
  return [`${plural(counts.total, 'open item')} loaded`, `${counts.open} new`, `${counts.acknowledged} seen`,
    includesSnoozed ? `${counts.snoozed} snoozed` : 'snoozed items not included',
    ...(counts.other ? [`${counts.other} in another state`] : []), `${counts.overdue} overdue`].join(' · ');
}
export interface ListTotals { total?: number | null | undefined; overdue?: number | null | undefined }
/** The list after one of its items was settled (`current` is null) or read again. An item that this
 * list would leave out, because it is snoozed now, is removed too. The server's totals follow. */
export function replaceItem<T extends ListTotals>(items: InboxItem[], { total, overdue }: T, itemId: string, current: InboxItem | null, { includesSnoozed = false }: { includesSnoozed?: boolean } = {}): { items: InboxItem[]; total: T['total']; overdue: T['overdue'] } {
  const before = items.find(item => item?.item_id === itemId);
  if (!before) return { items, total, overdue };
  const kept = current && (includesSnoozed || current.state !== 'snoozed') ? current : null;
  const less = <N extends number | null | undefined>(count: N, by: number) => (typeof count === 'number' ? Math.max(0, count - by) as N : count);
  return { items: items.flatMap(item => (item?.item_id !== itemId ? [item] : kept ? [kept] : [])),
    total: less(total, kept ? 0 : 1), overdue: less(overdue, Number(Boolean(before.overdue)) - Number(Boolean(kept?.overdue))) };
}
/** What reading an item back found. A snoozed item is not in a list that leaves snoozed items out. */
export function readBackText(found: InboxItem | null, { refused = false, includesSnoozed = false }: { refused?: boolean; includesSnoozed?: boolean } = {}): string {
  if (!found) return 'The item was read again and no longer waits for you. Its record shows how it was settled.';
  const now = found.state !== 'snoozed' ? 'The item was read again and still waits.'
    : `The item was read again. It is snoozed and still undecided.${includesSnoozed ? '' : ' Turn on “Include snoozed items” to see it.'}`;
  return refused ? now : `${now} Repeating the same decision sends the same request, not a second one.`;
}
/** What the counts leave out because not every page is loaded, or null when nothing is. */
export function truncationText({ loaded, more, missed = false, total, overdue }: { loaded: number; more: boolean; missed?: boolean; total?: number | null; overdue?: number | null }): string | null {
  if (!more && !missed) return null;
  const listed = typeof total === 'number' && Number.isSafeInteger(total)
    ? ` The server lists ${plural(total, 'item')}${Number.isSafeInteger(overdue) ? `, ${overdue} overdue` : ''}.` : '';
  return `Not everything is loaded: these counts cover only the ${plural(loaded, 'item')} loaded so far.${listed} ${more
    ? 'Use “More items” to load more.' : 'The inbox changed while it was read; refresh it.'}`;
}

/** What to know before acting on an item, or null. It never offers more than the item allows. */
export function itemNote(item: InboxItem): string | null {
  const reasons = Array.isArray(item.reasons) ? item.reasons.map(String) : [];
  if (item.decision_state === 'outcome_unknown' || (item.kind === 'trading_data_decision' && reasons.includes('outcome_unknown'))) {
    return 'An earlier decision on this may or may not have taken effect, so it cannot be approved or repeated here. Check the record first. Closing it only records that you dealt with it.';
  }
  if (item.kind === 'stuck_campaign' && reasons.some(reason => UNKNOWN_ATTEMPTS.includes(reason.split(':')[0]!))) {
    return 'An attempt of this campaign may still be running or may have finished. Find out before you submit the same work again. Cancelling the campaign does not settle that attempt.';
  }
  if (item.kind === 'agent_question') return 'The run that asked can go on once you answer and nothing else holds it, such as a pause or the project kill. Your answer is information, not an approval.';
  // The server adds steering to every item of a project, and steering settles nothing.
  if (itemActions(item).some(action => action !== 'steer')) return null;
  return item.kind === 'gate_decision' ? 'Nothing can be decided yet: the campaign has not finished.' : 'The control plane allows no action that settles this item now.';
}

export function actionLabel(action: string): string { return own(ACTIONS, action) ?? `Decide: ${action}`; }
export function actionEffect(item: InboxItem, action: string): string {
  return (action === 'approve' && own(APPROVE_EFFECTS, item.kind)) || own(EFFECTS, action) ||
    'Records this action on the item. This client does not know what else it does.';
}

/** Whether the item names what a decision has to name. */
export function usableItem(item: InboxItem | null | undefined): item is InboxItem {
  return typeof item?.item_id === 'string' && item.item_id !== '' && typeof item.subject_digest === 'string' &&
    item.subject_digest !== '' && Number.isSafeInteger(item.revision) && item.revision >= 0;
}
/** The actions the server allows, and nothing else. */
export function itemActions(item: InboxItem): string[] {
  if (!usableItem(item) || item.state === 'closed' || !Array.isArray(item.allowed_actions)) return [];
  return [...new Set(item.allowed_actions.filter(action => typeof action === 'string' && action !== ''))];
}
/** Settling an item cannot be undone, and it may spend, so it is confirmed. An answer is confirmed
 * only when a cost is known or claimed. Steering settles and approves nothing. */
export function needsConfirmation(item: InboxItem, action: string): boolean {
  if (action === 'steer') return false;
  const costs: unknown[] = [item.cost_cents, item.agent_text?.claimed_cost_cents];
  return action !== 'answer' || costs.some(cost => cost !== null && cost !== undefined && cost !== 0);
}
export function needsMessage(action: string): boolean { return ['answer', 'steer'].includes(action); }

export function costText(item: InboxItem): string {
  const claimed = item.agent_text?.claimed_cost_cents;
  const known = typeof item.cost_cents === 'number' ? cents(item.cost_cents) : 'not known to the platform';
  return claimed === null || claimed === undefined ? known : `${known} (the requester claims ${shown(claimed)} cents)`;
}
export function itemRows(item: InboxItem): [string, unknown][] {
  const subject = item.subject ?? {};
  return [['What it is', own(KINDS, String(item.kind)) ?? plainCode(item.kind)], ['Project', shown(item.project_id)],
    ['Subject', `${plainCode(subject.kind)} · ${shown(subject.id)}`], ['Cost', costText(item)], ['Risk', shown(item.risk)],
    ['Why it waits', Array.isArray(item.reasons) && item.reasons.length ? item.reasons.map(reasonText).join('; ') : 'not reported'],
    ['Deadline', `${item.deadline ? shown(item.deadline) : 'none'}${item.overdue ? ' (overdue)' : ''}`],
    ['If you do not decide', item.on_timeout ? own(TIMEOUTS, item.on_timeout) ?? plainCode(item.on_timeout)  : own(UNDECIDED, String(item.kind)) ?? 'not reported'],
    ['Recommended', item.recommended_action ? `${own(ACTIONS, item.recommended_action) ?? plainCode(item.recommended_action)}, by ${shown(item.recommended_by)}` : 'nothing'],
    ['Digest', shown(item.subject_digest)], ['Revision', shown(item.revision)], ['Waiting since', shown(item.created_at)]];
}

/** Whether a listed item is still exactly what the person reviewed. */
export function sameItem(item: InboxItem, reviewed: InboxItem, action: string): boolean {
  return usableItem(item) && item.item_id === reviewed.item_id && itemActions(item).includes(action) &&
    item.subject_digest === reviewed.subject_digest && item.revision === reviewed.revision && item.cost_cents === reviewed.cost_cents;
}

/** The exact body for a reviewed item. Throws when something the person must give is missing. */
export function decisionBody(item: InboxItem, action: string, { confirmed = false, message = '', agent = '' }: DecisionInput = {}): DecisionBody {
  if (!itemActions(item).includes(action)) throw new UserError('The control plane does not allow this action on this item.');
  if (needsConfirmation(item, action) && confirmed !== true) throw new UserError('Confirm the displayed cost, digest and effect first.');
  const text = message.trim(); const name = agent.trim();
  if (needsMessage(action) && !text) throw new UserError('Write a message first.');
  if (action === 'steer' && !item.agent && !name) throw new UserError('Name the agent to write to.');
  return { action, subject_digest: item.subject_digest, expected_revision: item.revision,
    ...(text ? { message: text } : {}), ...(action === 'steer' && !item.agent ? { agent: name } : {}) };
}

/** Whether an error proves that the control plane refused the command. Everything else, a lost or
 * unreadable answer and a server failure included, leaves the outcome unknown. */
export function isRefusal(error: unknown): boolean {
  if (isKind(error, 'invalid') && error.status === null) return true; // It never left this app.
  return error instanceof ApiError && error.status !== null && error.status >= 400 && error.status < 500 && error.status !== 408;
}

/** Whether the answer to a read says that this identity may not see the list, unlike a failed or timed-out read. */
export function accessRefused(error: unknown): boolean {
  return error instanceof ApiError && error.status !== null && [401, 403, 404].includes(error.status);
}

/** How many items wait. `incomplete` when a source could not be read, so there may be more. */
export interface InboxCount { total: number; incomplete: boolean }
export function inboxCount(page: InboxPage): InboxCount | null {
  const total = page.counts?.total;
  return typeof total === 'number' && Number.isSafeInteger(total) ? { total, incomplete: page.sources_unavailable.length > 0 } : null;
}
/** The text of the badge, or null when there is none to show. */
export function waitingText(count: InboxCount | null): string | null {
  return count && count.total > 0 ? `${count.total}${count.incomplete ? '+' : ''} waiting` : null;
}

export function inboxPage(response: InboxPage | null | undefined): InboxPage {
  if (!Array.isArray(response?.items) || !Array.isArray(response.sources_unavailable) ||
      !(response.next_cursor === null || typeof response.next_cursor === 'string')) {
    throw new UserError('The control plane did not return a usable inbox.');
  }
  return response;
}
/** Look for one item on every page. Null means that it no longer waits; a source that could not
 * be read, or too many pages, is an error, because then a missing item proves nothing. */
export async function findItem(fetchPage: (cursor: string | null) => Promise<InboxPage>, itemId: string, pages = FIND_PAGES): Promise<InboxItem | null> {
  let cursor: string | null = null; let complete = true;
  for (let page = 0; page < pages; page++) {
    const response: InboxPage = inboxPage(await fetchPage(cursor));
    const item = response.items.find(entry => entry?.item_id === itemId);
    if (item) return item;
    complete &&= response.sources_unavailable.length === 0;
    if (response.next_cursor === null) {
      if (complete) return null;
      break;
    }
    cursor = response.next_cursor;
  }
  throw new UserError('Not every inbox source could be read, so the item may still wait.');
}

export const LEVELS = ['hands_on', 'escalation', 'autonomous'] as const;
export type ScopeKind = 'project' | 'campaign' | 'agent';
/** `id` is empty for the project itself. */
export interface LevelTarget { kind: ScopeKind; id: string }
export interface LevelSetting {
  scope_kind: string; scope_id: string; level: string | null; revision: number; set_by?: string; reason?: string; created_at?: string;
}
export interface Involvement {
  project_id: string; configured_level: string | null; effective_level: string; set_by_scope?: { scope_kind?: string; scope_id?: string } | null;
  downgrades?: string[]; scopes: LevelSetting[]; delegation?: { usable?: boolean } | null; [key: string]: unknown;
}
export interface InvolvementBody { level: string; reason: string; scope_kind: ScopeKind; scope_id?: string; expected_revision: number }
const LEVEL_TEXT: Record<string, string> = {
  hands_on: 'Hands-on: you decide everything.',
  escalation: 'Escalation: a signed delegation decides what it covers; the rest comes to you.',
  autonomous: 'Autonomous: like escalation, and amendments too where the signed terms allow them.',
};
const DOWNGRADES: Record<string, string> = {
  no_valid_delegation: 'no delegation is usable: it is missing, expired or revoked, or its signer lost access',
  creator_credential_changed: 'the signer’s credential changed after signing',
  delegation_budget_reached: 'the delegation’s ceiling or count is used up; new spend is refused',
  involvement_unknown: 'the level or the delegation could not be read',
};
const LEVEL_NAMES: Record<string, string> = { hands_on: 'Hands-on', escalation: 'Escalation', autonomous: 'Autonomous' };
export function levelName(level: string): string { return own(LEVEL_NAMES, level) ?? plainCode(level); }
/** One line on a level that was read: the effective one, and why it is below the one that is set.
 * `undefined` was not read yet, `null` could not be read. */
export function levelLine(view: Involvement | null | undefined): string {
  if (view === undefined) return 'not read yet';
  if (view === null) return 'could not be read; refresh to try again';
  const reasons = Array.isArray(view.downgrades) ? view.downgrades : [];
  return `${levelName(view.effective_level)}${reasons.length ? ` (${view.configured_level ? `set to ${levelName(view.configured_level)}, ` : ''}lowered because ${reasons.map(downgradeText).join('; ')})` : ''}`;
}
export function levelText(level: string | null | undefined): string { return own(LEVEL_TEXT, level ?? '') ?? (level ? shown(level) : 'Not set.'); }
export function downgradeText(code: string): string { return own(DOWNGRADES, code) ?? plainCode(code); }

/** The setting of exactly this scope, or null while it is unset. */
export function scopeSetting(view: Involvement, target: LevelTarget): LevelSetting | null {
  const id = target.kind === 'project' ? view.project_id : target.id;
  return view.scopes.find(item => item.scope_kind === target.kind && item.scope_id === id) ?? null;
}
export function involvementRows(view: Involvement): [string, unknown][] {
  const by = view.set_by_scope; const reasons = Array.isArray(view.downgrades) ? view.downgrades : [];
  return [['Configured level', levelText(view.configured_level)], ['Effective level', levelText(view.effective_level)],
    ['Set by', by ? `${shown(by.scope_kind)} · ${shown(by.scope_id)}` : 'nothing is set'],
    ['Lowered because', reasons.length ? reasons.map(downgradeText).join('; ') : 'not lowered'],
    ['Usable delegation', view.delegation?.usable === true ? 'yes' : 'no']];
}
const rank = (level: string | null | undefined) => (LEVELS as readonly (string | null | undefined)[]).indexOf(level);
/** A scope that is unset or unreadable counts as hands-on. */
export function raisesLevel(setting: Pick<LevelSetting, 'level'> | null, level: string): boolean {
  return rank(level) > Math.max(0, rank(setting?.level));
}
export function involvementBody(view: Involvement, target: LevelTarget, { level, reason = '', confirmed = false }: { level: string; reason?: string; confirmed?: boolean }): InvolvementBody {
  if (rank(level) < 0) throw new UserError('Choose a level.');
  if (!reason.trim()) throw new UserError('Give a reason.');
  const setting = scopeSetting(view, target);
  if (raisesLevel(setting, level) && confirmed !== true) throw new UserError('Confirm that decisions may be made without you.');
  return { level, reason: reason.trim(), scope_kind: target.kind, ...(target.kind === 'project' ? {} : { scope_id: target.id }),
    expected_revision: setting?.revision ?? 0 };
}

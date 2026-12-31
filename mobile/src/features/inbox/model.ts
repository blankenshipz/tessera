import { ApiError, isKind, UserError } from '../../core/errors';
import { cents, shown } from '../../core/format';

/** Ports of the pure functions in desktop/inbox.mjs. The server decides what may be done: only an
 * item's `allowed_actions` are offered, and a decision names the digest and revision shown. */
export const PAGE = 50;
export const FIND_PAGE = 200;
const FIND_PAGES = 25;
/** A list older than this is refreshed before anything on it can be decided. */
export const STALE_MS = 5 * 60 * 1000;
export const OFFLINE = 'Changes are unavailable: the control plane is offline, read-only or not yet checked. What is shown may be out of date.';
export const STALE = 'This was read too long ago, or the last refresh failed. Refresh before you decide.';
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
const own = (map: Record<string, string>, name: string): string | undefined => (Object.hasOwn(map, name) ? map[name] : undefined);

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
  return [['Kind', shown(item.kind)], ['Project', shown(item.project_id)],
    ['Subject', `${shown(subject.kind)} · ${shown(subject.id)}`], ['Cost', costText(item)], ['Risk', shown(item.risk)],
    ['Reasons', Array.isArray(item.reasons) && item.reasons.length ? item.reasons.map(shown).join(', ') : 'none'],
    ['Deadline', `${item.deadline ? shown(item.deadline) : 'none'}${item.overdue ? ' (overdue)' : ''}`],
    ['If you do not decide', shown(item.on_timeout)],
    ['Recommended', item.recommended_action ? `${shown(item.recommended_action)}, by ${shown(item.recommended_by)}` : 'nothing'],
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
export function levelText(level: string | null | undefined): string { return own(LEVEL_TEXT, level ?? '') ?? (level ? shown(level) : 'Not set.'); }
export function downgradeText(code: string): string { const text = own(DOWNGRADES, code); return text ? `${code}: ${text}` : shown(code); }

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

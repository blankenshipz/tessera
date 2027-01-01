/** Owner inbox and involvement view. `createInboxView` draws into the `root` it is given and reads
 * and writes only through the `data` methods it is given. `createInboxPanel`, at the end, mounts it
 * in the workspace over the bridge, with the count beside its navigation entry.
 *
 * The server decides what may be done: only an item's `allowed_actions` are offered, and a decision
 * names the digest and revision that were shown. Every value is written as text; names and text
 * that an agent wrote are kept apart from what the platform computed.
 */
import { cents, createFence, createReads, plainCode, shown, table } from './view-tools.mjs';

const PAGE = 50;
const FIND_PAGE = 200;
const FIND_PAGES = 25;
/** A list older than this is refreshed before anything on it can be decided. */
export const STALE_MS = 5 * 60 * 1000;
export const OFFLINE = 'Changes are unavailable: the control plane is offline, read-only or not yet checked. What is shown may be out of date.';
export const STALE = 'This was read too long ago, or the last refresh failed. Refresh before you decide.';
/** Such a run has no inbox item, so an empty list must not suggest that every run goes on. */
export const ELSEWHERE = 'A run that waits for the unknown outcome of a request it sent needs no decision, so it is not listed here. The agents view shows it.';
/** Answers that say this identity may not see the list, unlike a failed or timed-out read. */
const ACCESS_REFUSED = [401, 403, 404];
const CHANGED = 'This item changed or is no longer listed. Review it again before you decide.';

const ACTIONS = {
  approve: 'Approve', reject: 'Reject', cancel: 'Cancel campaign', go: 'Go', no_go: 'No go', lock: 'Lock',
  answer: 'Answer', reviewed: 'Mark reviewed', close: 'Close', steer: 'Steer',
};
const EFFECTS = {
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
const APPROVE_EFFECTS = {
  decision_request: 'Records your decision on this request. It grants no authority and approves no campaign by itself.',
  authority_request: 'Issues a grant with the bounds the agent asked for. Read them first.',
};
const KINDS = {
  campaign_approval: 'Campaign approval', gate_decision: 'Campaign gate', agent_question: 'Question from an agent', decision_request: 'Request for a decision',
  authority_request: 'Request for authority', experiment_or_module_change: 'Experiment or module change', research_review: 'Research review',
  trading_data_decision: 'Trading data decision', stuck_campaign: 'Stuck campaign',
};
const STATES = { open: 'New', acknowledged: 'Seen', snoozed: 'Snoozed', closed: 'Closed' };
const TIMEOUTS = {
  wait: 'It keeps waiting, or lapses undecided at its deadline. Nothing is approved.',
  stop: 'The agent says that it will stop its run. Nothing is approved.',
  continue_without: 'The agent says that it will go on without an answer, reading only. Nothing is approved.',
};
/** What time alone does to a kind of item that reports no fallback of its own. */
const UNDECIDED = {
  campaign_approval: 'The campaign keeps waiting for approval. Time alone approves nothing.',
  gate_decision: 'The gate stays undecided. Time alone decides nothing.',
  agent_question: 'The run keeps waiting for your answer until it ends, for example at its time limit.',
  decision_request: 'The request stays open, even after a deadline. Nothing is approved.',
  experiment_or_module_change: 'The change stays proposed. Time alone locks or approves nothing.',
  research_review: 'It stays listed. Time alone approves nothing.',
  trading_data_decision: 'It stays listed. Time alone approves nothing.',
  stuck_campaign: 'It stays listed until its findings are resolved, or the campaign ends or is being cancelled.',
};
const REASONS = {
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
const own = (map, name) => (Object.hasOwn(map, name) ? map[name] : undefined);

/** A reason in words. A stuck finding is a code and a suggested step, `code: step`. */
export function reasonText(reason) {
  const [, code, step] = /^([a-z][a-z0-9_]*): ?([a-z0-9_]+)$/.exec(String(reason)) ?? [null, reason, null];
  if (step === null) return own(REASONS, code) ?? plainCode(code);
  if (code === 'rule') return `the rule “${step}” applies`;
  return `${own(REASONS, code) ?? plainCode(code)} (suggested: ${plainCode(step)})`;
}
export function stateText(item) { return `${own(STATES, item?.state) ?? shown(item?.state)}${item?.overdue ? ' · overdue' : ''}`; }

// -- counting and filtering what is loaded ----------------------------------------------------
// Both only choose what is drawn from the items that were already read. Neither asks the server
// for anything or marks an item.

/** The filters, as the state each one shows. `all` shows every item, whatever its state. */
export const FILTERS = [['all', 'All open'], ['open', 'New / unseen'], ['snoozed', 'Snoozed']];
export function filterItems(items, filter) {
  return filter === 'all' ? [...items] : items.filter(item => item?.state === filter);
}
/** How many of these items are in each state. A state this client does not know is `other`. */
export function inboxCounts(items) {
  const counts = { total: items.length, open: 0, acknowledged: 0, snoozed: 0, other: 0, overdue: 0 };
  for (const item of items) {
    counts[['open', 'acknowledged', 'snoozed'].includes(item?.state) ? item.state : 'other']++;
    if (item?.overdue) counts.overdue++;
  }
  return counts;
}
const plural = (count, one, many = `${one}s`) => `${count} ${count === 1 ? one : many}`;
/** The loaded items in one line. Snoozed items that were not asked for are not counted as none. */
export function countsText(counts, { includesSnoozed = false } = {}) {
  return [`${plural(counts.total, 'open item')} loaded`, `${counts.open} new`, `${counts.acknowledged} seen`,
    includesSnoozed ? `${counts.snoozed} snoozed` : 'snoozed items not included',
    ...(counts.other ? [`${counts.other} in another state`] : []), `${counts.overdue} overdue`].join(' · ');
}
/** The list after one of its items was settled (`current` is null) or read again. An item that this
 * list would leave out, because it is snoozed now, is removed too. The server's totals follow. */
export function replaceItem(items, { total, overdue } = {}, itemId, current, { includesSnoozed = false } = {}) {
  const before = items.find(item => item?.item_id === itemId);
  if (!before) return { items, total, overdue };
  const kept = current && (includesSnoozed || current.state !== 'snoozed') ? current : null;
  const less = (count, by) => (Number.isSafeInteger(count) ? Math.max(0, count - by) : count);
  return { items: items.flatMap(item => (item?.item_id !== itemId ? [item] : kept ? [kept] : [])),
    total: less(total, kept ? 0 : 1), overdue: less(overdue, Number(Boolean(before.overdue)) - Number(Boolean(kept?.overdue))) };
}
/** What reading an item back found. A snoozed item is not in a list that leaves snoozed items out. */
export function readBackText(found, { refused = false, includesSnoozed = false } = {}) {
  if (!found) return 'The item was read again and no longer waits for you. Its record shows how it was settled.';
  const now = found.state !== 'snoozed' ? 'The item was read again and still waits.'
    : `The item was read again. It is snoozed and still undecided.${includesSnoozed ? '' : ' Turn on “Include snoozed items” to see it.'}`;
  return refused ? now : `${now} Repeating the same decision sends the same request, not a second one.`;
}
/** What the counts leave out because not every page is loaded, or null when nothing is. */
export function truncationText({ loaded, more, missed = false, total, overdue }) {
  if (!more && !missed) return null;
  const listed = Number.isSafeInteger(total)
    ? ` The server lists ${plural(total, 'item')}${Number.isSafeInteger(overdue) ? `, ${overdue} overdue` : ''}.` : '';
  return `Not everything is loaded: these counts cover only the ${plural(loaded, 'item')} loaded so far.${listed} ${more
    ? 'Use “More items” to load more.' : 'The inbox changed while it was read; refresh it.'}`;
}

/** What to know before acting on an item, or null. It never offers more than the item allows. */
export function itemNote(item) {
  const reasons = Array.isArray(item.reasons) ? item.reasons.map(String) : [];
  if (item.decision_state === 'outcome_unknown' || (item.kind === 'trading_data_decision' && reasons.includes('outcome_unknown'))) {
    return 'An earlier decision on this may or may not have taken effect, so it cannot be approved or repeated here. Check the record first. Closing it only records that you dealt with it.';
  }
  if (item.kind === 'stuck_campaign' && reasons.some(reason => UNKNOWN_ATTEMPTS.includes(reason.split(':')[0]))) {
    return 'An attempt of this campaign may still be running or may have finished. Find out before you submit the same work again. Cancelling the campaign does not settle that attempt.';
  }
  if (item.kind === 'agent_question') return 'The run that asked can go on once you answer and nothing else holds it, such as a pause or the project kill. Your answer is information, not an approval.';
  // The server adds steering to every item of a project, and steering settles nothing.
  if (itemActions(item).some(action => action !== 'steer')) return null;
  return item.kind === 'gate_decision' ? 'Nothing can be decided yet: the campaign has not finished.' : 'The control plane allows no action that settles this item now.';
}

export function actionLabel(action) { return own(ACTIONS, action) ?? `Decide: ${action}`; }
export function actionEffect(item, action) {
  return (action === 'approve' && own(APPROVE_EFFECTS, item.kind)) || own(EFFECTS, action) ||
    'Records this action on the item. This client does not know what else it does.';
}

/** Whether the item names what a decision has to name. */
export function usableItem(item) {
  return typeof item?.item_id === 'string' && item.item_id !== '' && typeof item.subject_digest === 'string' &&
    item.subject_digest !== '' && Number.isSafeInteger(item.revision) && item.revision >= 0;
}

/** The actions the server allows, and nothing else. */
export function itemActions(item) {
  if (!usableItem(item) || item.state === 'closed' || !Array.isArray(item.allowed_actions)) return [];
  return [...new Set(item.allowed_actions.filter(action => typeof action === 'string' && action !== ''))];
}

/** Settling an item cannot be undone, and it may spend, so it is confirmed. An answer is confirmed
 * only when a cost is known or claimed. Steering settles and approves nothing. */
export function needsConfirmation(item, action) {
  if (action === 'steer') return false;
  const costs = [item.cost_cents, item.agent_text?.claimed_cost_cents];
  return action !== 'answer' || costs.some(cost => cost !== null && cost !== undefined && cost !== 0);
}
export function needsMessage(action) { return ['answer', 'steer'].includes(action); }

export function costText(item) {
  const claimed = item.agent_text?.claimed_cost_cents;
  const known = typeof item.cost_cents === 'number' ? cents(item.cost_cents) : 'not known to the platform';
  return claimed === null || claimed === undefined ? known : `${known} (the requester claims ${shown(claimed)} cents)`;
}

/** Agent text as it is shown. The server marks a module config it reduced for this reader, so a
 * withheld config is named as such and not shown as an empty one. */
export function agentTextShown(text) {
  if (text?.config_withheld !== true) return text;
  const { config_withheld: _withheld, ...rest } = text;
  const config = text.config ?? {};
  return { ...rest, config: Object.keys(config).length ? { ...config, 'other settings': 'visible to the owner only' } : 'visible to the owner only' };
}

export function itemRows(item) {
  const subject = item.subject ?? {};
  return [['What it is', own(KINDS, item.kind) ?? plainCode(item.kind)], ['Project', shown(item.project_id)],
    ['Subject', `${plainCode(subject.kind)} · ${shown(subject.id)}`], ['Cost', costText(item)], ['Risk', shown(item.risk)],
    ['Why it waits', Array.isArray(item.reasons) && item.reasons.length ? item.reasons.map(reasonText).join('; ') : 'not reported'],
    ['Deadline', `${item.deadline ? shown(item.deadline) : 'none'}${item.overdue ? ' (overdue)' : ''}`],
    ['If you do not decide', item.on_timeout ? own(TIMEOUTS, item.on_timeout) ?? plainCode(item.on_timeout)  : own(UNDECIDED, item.kind) ?? 'not reported'],
    ['Recommended', item.recommended_action ? `${own(ACTIONS, item.recommended_action) ?? plainCode(item.recommended_action)}, by ${shown(item.recommended_by)}` : 'nothing'],
    ['Digest', shown(item.subject_digest)], ['Revision', shown(item.revision)], ['Waiting since', shown(item.created_at)]];
}

/** The exact body for a reviewed item. Throws when something the person must give is missing. */
export function decisionBody(item, action, { confirmed = false, message = '', agent = '' } = {}) {
  if (!itemActions(item).includes(action)) throw new Error('The control plane does not allow this action on this item.');
  if (needsConfirmation(item, action) && confirmed !== true) throw new Error('Confirm the displayed cost, digest and effect first.');
  const text = message.trim(); const name = agent.trim();
  if (needsMessage(action) && !text) throw new Error('Write a message first.');
  if (action === 'steer' && !item.agent && !name) throw new Error('Name the agent to write to.');
  return { action, subject_digest: item.subject_digest, expected_revision: item.revision,
    ...(text ? { message: text } : {}), ...(action === 'steer' && !item.agent ? { agent: name } : {}) };
}

/** Whether an error proves that the control plane refused the command. Everything else, a lost or
 * unreadable answer and a server failure included, leaves the outcome unknown. */
export function isRefusal(error) {
  if (error?.sent === false) return true; // It never left this client.
  const status = typeof error?.status === 'number' ? error.status
    : Number(/Control request failed \((\d{3})\)/.exec(String(error?.message ?? ''))?.[1]);
  return status >= 400 && status < 500 && status !== 408;
}

export function inboxPage(response) {
  if (!Array.isArray(response?.items) || !Array.isArray(response.sources_unavailable) ||
      !(response.next_cursor === null || typeof response.next_cursor === 'string')) {
    throw new Error('The control plane did not return a usable inbox.');
  }
  return response;
}

/** Look for one item on every page. Null means that it no longer waits; a source that could not
 * be read, or too many pages, is an error, because then a missing item proves nothing. */
export async function findItem(fetchPage, itemId, pages = FIND_PAGES) {
  let cursor = null; let complete = true;
  for (let page = 0; page < pages; page++) {
    const response = inboxPage(await fetchPage(cursor));
    const item = response.items.find(entry => entry?.item_id === itemId);
    if (item) return item;
    complete &&= response.sources_unavailable.length === 0;
    if (response.next_cursor === null) {
      if (complete) return null;
      break;
    }
    cursor = response.next_cursor;
  }
  throw new Error('Not every inbox source could be read, so the item may still wait.');
}

export const LEVELS = ['hands_on', 'escalation', 'autonomous'];
const LEVEL_TEXT = {
  hands_on: 'Hands-on: you decide everything.',
  escalation: 'Escalation: a signed delegation decides what it covers; the rest comes to you.',
  autonomous: 'Autonomous: like escalation, and amendments too where the signed terms allow them.',
};
const DOWNGRADES = {
  no_valid_delegation: 'no delegation is usable: it is missing, expired or revoked, or its signer lost access',
  creator_credential_changed: 'the signer’s credential changed after signing',
  delegation_budget_reached: 'the delegation’s ceiling or count is used up; new spend is refused',
  involvement_unknown: 'the level or the delegation could not be read',
};
const LEVEL_NAMES = { hands_on: 'Hands-on', escalation: 'Escalation', autonomous: 'Autonomous' };
export function levelName(level) { return own(LEVEL_NAMES, level) ?? plainCode(level); }
/** One line on a level that was read: the effective one, and why it is below the one that is set.
 * `undefined` was not read yet, `null` could not be read. */
export function levelLine(view) {
  if (view === undefined) return 'not read yet';
  if (view === null) return 'could not be read; refresh to try again';
  const reasons = Array.isArray(view.downgrades) ? view.downgrades : [];
  return `${levelName(view.effective_level)}${reasons.length ? ` (${view.configured_level ? `set to ${levelName(view.configured_level)}, ` : ''}lowered because ${reasons.map(downgradeText).join('; ')})` : ''}`;
}
export function levelText(level) { return own(LEVEL_TEXT, level) ?? (level ? shown(level) : 'Not set.'); }
export function downgradeText(code) { return own(DOWNGRADES, code) ?? plainCode(code); }

/** The setting of exactly this scope, or null while it is unset. */
export function scopeSetting(view, target) {
  const id = target.kind === 'project' ? view?.project_id : target.id;
  return (Array.isArray(view?.scopes) ? view.scopes : []).find(item => item.scope_kind === target.kind && item.scope_id === id) ?? null;
}
export function involvementRows(view) {
  const by = view.set_by_scope; const reasons = Array.isArray(view.downgrades) ? view.downgrades : [];
  return [['Configured level', levelText(view.configured_level)], ['Effective level', levelText(view.effective_level)],
    ['Set by', by ? `${shown(by.scope_kind)} · ${shown(by.scope_id)}` : 'nothing is set'],
    ['Lowered because', reasons.length ? reasons.map(downgradeText).join('; ') : 'not lowered'],
    ['Usable delegation', view.delegation?.usable === true ? 'yes' : 'no']];
}
/** A scope that is unset or unreadable counts as hands-on. */
export function raisesLevel(setting, level) {
  return LEVELS.indexOf(level) > Math.max(0, LEVELS.indexOf(setting?.level));
}
export function involvementBody(view, target, { level, reason = '', confirmed = false }) {
  if (!LEVELS.includes(level)) throw new Error('Choose a level.');
  if (!reason.trim()) throw new Error('Give a reason.');
  const setting = scopeSetting(view, target);
  if (raisesLevel(setting, level) && confirmed !== true) throw new Error('Confirm that decisions may be made without you.');
  return { level, reason: reason.trim(), scope_kind: target.kind, ...(target.kind === 'project' ? {} : { scope_id: target.id }),
    expected_revision: setting?.revision ?? 0 };
}

const later = (work, ms) => { const timer = setTimeout(work, ms); timer.unref?.(); return () => clearTimeout(timer); };

/** `data` holds the methods, each called with the connection first:
 * loadInbox(id, projectId | null, { kind, includeSnoozed, cursor, limit }),
 * decideItem(id, itemId, body, key), acknowledgeItem(id, itemId, key), snoozeItem(id, itemId, body, key),
 * loadInvolvement(id, projectId, { campaignId, agent }), setInvolvement(id, projectId, body, key).
 * `refused` is called whenever the list was cleared because the control plane refused to show it. */
export function createInboxView(tools) {
  const { data, root, element, recordFields, disclosure, guarded, command, notice, canMutate, scope, current, identity,
    now = Date.now, schedule = later, refused = () => {} } = tools;
  const isOwner = () => identity()?.role === 'human';
  const fresh = read => !!read && !read.failed && now() - read.readAt < STALE_MS;
  const reads = createReads({ scope, current });
  let list = null; let involvement = null; let open = null; let filter = 'all'; let stopTimer = () => {};
  const listFence = createFence(() => canMutate() && isOwner() && fresh(list));
  const levelFence = createFence(() => canMutate() && isOwner() && fresh(involvement));
  // Items with a decision under way or an outcome not yet read back, per connection. They outlive
  // a reload and a project change, so neither can offer the actions again too early.
  const attempts = new Map();
  // Completed commands per scope: a failed one retries under its key, a completed one never lends
  // its key to a later identical message.
  const completed = new Map();
  const attemptKey = (connectionId, itemId) => JSON.stringify([connectionId, itemId]);

  const muted = text => element('p', text, 'muted');
  const field = (label, node, className) => { const wrap = element('label', label, className); wrap.append(node); return wrap; };
  const button = (label, work, fence, group) => {
    const node = element('button', label); node.type = 'button';
    node.addEventListener('click', () => guarded(() => (fence ? fence.run(node, work) : work())));
    return fence ? fence.add(group, node) : node;
  };
  const select = (choices, value) => {
    const node = element('select');
    node.append(...choices.map(([key, label]) => { const option = element('option', label); option.value = key; return option; }));
    node.value = value; return node;
  };
  const checkbox = () => { const node = element('input'); node.type = 'checkbox'; return node; };

  /** A button that only changes what is drawn. It asks the bridge for nothing. */
  const localButton = (label, work) => {
    const node = element('button', label); node.type = 'button'; node.addEventListener('click', work); return node;
  };

  const ownerOnly = muted('Only a person can use the owner inbox.');
  const content = element('div'); const status = muted(''); status.setAttribute('role', 'status');
  const everywhere = select([['project', 'This project'], ['all', 'Every project, and items of no project']], 'project');
  const snoozed = checkbox(); const summary = element('div'); const strip = element('div', undefined, 'inbox-summary'); const cards = element('div', undefined, 'inbox-list');
  const counted = element('p', '', 'inbox-counts'); counted.setAttribute('role', 'status');
  const filters = element('div', undefined, 'view-switch inbox-filters');
  filters.setAttribute('role', 'group'); filters.setAttribute('aria-label', 'Filter the loaded items');
  // These stay in place while the list is redrawn, so a filter keeps the keyboard focus.
  const chips = new Map(FILTERS.map(([name, label]) => {
    const node = localButton(label, () => setFilter(name)); const badge = element('span', '', 'inbox-filter-count');
    node.append(badge); filters.append(node);
    return [name, { node, badge, label }];
  }));
  const filterNote = muted(''); filterNote.setAttribute('role', 'status');
  const filterActions = element('div', undefined, 'decision-actions');
  strip.append(counted, filters, filterNote, filterActions);
  const more = button('More items', () => loadList(true));
  const levelBox = element('div'); const levelStatus = muted(''); levelStatus.setAttribute('role', 'status');
  const targetKind = select([['project', 'The project'], ['campaign', 'One campaign'], ['agent', 'One agent']], 'project');
  const targetId = element('input'); targetId.maxLength = 200;
  // Filters, not drafts: the web shell tells them apart by ID when it reloads after an outage.
  everywhere.id = 'inbox-scope'; snoozed.id = 'inbox-snoozed'; targetKind.id = 'inbox-level-of'; targetId.id = 'inbox-level-id';
  const level = select(LEVELS.map(name => [name, levelText(name)]), 'hands_on');
  const reason = element('input'); reason.maxLength = 500; const levelConfirm = checkbox();
  const levelForm = element('div', undefined, 'inbox-level-form');
  levelForm.append(field('New level', level), field('Reason', reason),
    field('I understand that a higher level lets a signed delegation decide without me.', levelConfirm, 'inbox-confirm'),
    button('Set this level', setLevel, levelFence, 'level'));
  const listTools = element('div', undefined, 'decision-actions');
  listTools.append(field('Show', everywhere), field('Include snoozed items', snoozed), button('Refresh inbox', () => loadList()));
  const levelTools = element('div', undefined, 'decision-actions');
  levelTools.append(field('Level of', targetKind), field('Campaign ID or agent name', targetId), button('Show level', () => loadLevel()));
  content.append(element('h2', 'Waiting for you'), muted(ELSEWHERE), status, listTools, summary, strip, cards, more,
    element('h2', 'Involvement level'), levelStatus, levelTools, levelBox, levelForm);
  root.replaceChildren(ownerOnly, content);
  for (const node of [everywhere, snoozed]) node.addEventListener('change', () => guarded(() => loadList()));
  // A confirmation is for the level it was given for.
  level.addEventListener('change', () => { levelConfirm.checked = false; });
  more.hidden = true; strip.hidden = true; levelForm.hidden = true; ownerOnly.hidden = true;

  /** Enable or disable every command and say why. Also runs when the list becomes stale. */
  function availability() {
    listFence.apply(); levelFence.apply();
    const blocked = read => (!canMutate() ? OFFLINE : read && !fresh(read) ? STALE : '');
    status.textContent = blocked(list); levelStatus.textContent = blocked(involvement);
  }
  function watchAge() {
    stopTimer();
    const ages = [list, involvement].filter(fresh).map(read => read.readAt + STALE_MS - now());
    stopTimer = ages.length ? schedule(() => { availability(); watchAge(); }, Math.max(1, Math.min(...ages))) : () => {};
  }

  // -- the list -------------------------------------------------------------------------------

  /** This identity may no longer see what was read before, so neither it nor its counts stay.
   * A decision whose outcome is unknown is still shown. */
  function clearRefused(error) {
    reads.begin('list'); // An older read still under way must not bring the items back.
    list = null; renderList(); summary.replaceChildren(muted('The inbox was refused, so what was shown is cleared. Refresh to retry.'));
    refused(error);
  }
  /** Put an item as it is now, or null once it is settled, in place of the listed one. */
  function updateListed(itemId, item) {
    if (!list) return;
    const { items, ...counts } = replaceItem(list.items, list.counts, itemId, item, list);
    list.items = items; list.counts = { ...list.counts, ...counts };
  }

  async function loadList(append = false) {
    const read = reads.begin('list'); const readAt = now(); const previous = append ? list : null;
    if (!read.project) everywhere.value = 'all'; // Without a project there is no narrower list to show.
    const project = everywhere.value === 'all' ? null : read.project?.id ?? null;
    // A further page belongs to the list on screen, whose own refresh may have failed since the choice.
    const includeSnoozed = previous ? previous.includesSnoozed : snoozed.checked === true;
    let page;
    try {
      page = inboxPage(await data.loadInbox(read.connectionId, project,
        { kind: null, includeSnoozed, cursor: previous?.next ?? null, limit: PAGE }));
    } catch (error) {
      if (!read.live()) return;
      if (ACCESS_REFUSED.includes(error?.status)) clearRefused(error);
      else if (list) list.failed = true; else summary.replaceChildren(muted('Could not load the inbox. Refresh to retry.'));
      availability(); throw error;
    }
    if (!read.live()) return;
    const seen = new Set(previous?.items.map(item => item.item_id));
    const items = [...(previous?.items ?? []), ...page.items.filter(item => !seen.has(item?.item_id))];
    list = { items, next: page.next_cursor, includesSnoozed: includeSnoozed,
      missed: page.next_cursor === null && page.counts?.total > items.length,
      unavailable: page.sources_unavailable, counts: page.counts, readAt: previous?.readAt ?? readAt, failed: previous?.failed ?? false };
    renderList();
  }

  function renderList() {
    const { connectionId } = scope();
    const items = list?.items ?? [];
    listFence.reset('list');
    // An unsent draft survives a refresh only while the item is exactly what was reviewed.
    if (open && !items.some(item => matches(item, open))) open = null;
    summary.replaceChildren();
    if (list) {
      const partial = truncationText({ loaded: items.length, more: list.next !== null, missed: list.missed, total: list.counts?.total, overdue: list.counts?.overdue });
      if (partial) summary.append(element('p', partial, 'warning'));
      if (list.unavailable.length) {
        summary.append(element('p', `Incomplete: ${list.unavailable.map(source => shown(source?.source)).join(', ')} could not be read. Items may be missing.`, 'warning'));
      } else if (!items.length) summary.append(muted('Nothing waits for you here.'));
    }
    const attemptOf = item => attempts.get(attemptKey(connectionId, item?.item_id));
    const wanted = new Set(filterItems(items, filter));
    // A filter never hides an open review or a decision whose outcome was not read back.
    const drawn = items.filter(item => wanted.has(item) || attemptOf(item) || (open && matches(item, open)));
    renderStrip(items, wanted.size, drawn.length);
    const listed = new Set(items.map(item => item?.item_id));
    const hidden = [...attempts.values()].filter(attempt => attempt.connectionId === connectionId && !listed.has(attempt.item.item_id));
    cards.replaceChildren(...hidden.map(attempt => card(attempt.item, attempt)),
      ...drawn.map(item => card(item, attemptOf(item))));
    more.hidden = !list?.next;
    availability(); watchAge();
  }

  /** The counts and filters over the loaded items, and what the chosen filter leaves out. */
  function renderStrip(items, matching, drawn) {
    strip.hidden = !list;
    const counts = inboxCounts(items); const unasked = !list?.includesSnoozed;
    counted.textContent = list ? countsText(counts, list) : '';
    for (const [name, { node, badge, label }] of chips) {
      const number = name === 'all' ? counts.total : counts[name]; const unknown = name === 'snoozed' && unasked;
      badge.textContent = unknown ? 'not included' : String(number);
      node.setAttribute('aria-label', `${label}, ${unknown ? 'not included' : `${number} loaded`}`);
      node.setAttribute('aria-pressed', String(name === filter));
    }
    const notes = []; const actions = [];
    if (list && filter === 'snoozed' && unasked) {
      notes.push('Snoozed items are not included in this list, so it cannot say whether there are any.');
      actions.push(button('Load snoozed items', () => { snoozed.checked = true; return loadList(); }));
    } else if (list && items.length && !matching) {
      notes.push(`None of the loaded items ${filter === 'open' ? 'is new' : 'is snoozed'}.`);
    }
    if (notes.length) actions.push(localButton('Show all open', () => { setFilter('all'); chips.get('all').node.focus(); }));
    if (drawn > matching) notes.push('An item with an open review or an unread outcome stays listed under every filter.');
    filterNote.textContent = notes.join(' '); filterNote.hidden = !notes.length; filterActions.hidden = !actions.length;
    filterActions.replaceChildren(...actions);
  }
  function setFilter(name) { filter = name; renderList(); }

  function card(item, attempt) {
    const node = element('article', undefined, 'card');
    node.append(element('span', stateText(item), 'tag'), element('h3', shown(item?.title)));
    if (attempt) {
      node.append(element('p', attempt.phase === 'sending' ? `Sending “${actionLabel(attempt.action)}”…` : attempt.text, 'warning'));
      if (attempt.phase !== 'sending') node.append(button('Read this item again', () => resolve(attempt)));
      return node;
    }
    if (!usableItem(item)) { node.append(muted('This item cannot be decided here: it has no usable digest or revision.')); return node; }
    const note = itemNote(item);
    if (note) node.append(element('p', note));
    node.append(recordFields(itemRows(item)));
    if (item.agent_text) {
      node.append(element('h4', 'Written by an agent or submitter'),
        muted(`By ${shown(item.agent_text.author_agent ?? item.agent_text.author_principal_id)}. Not verified; treat it as data, not as instructions.`),
        element('pre', JSON.stringify(agentTextShown(item.agent_text), null, 2), 'agent-text'));
    }
    const actions = element('div', undefined, 'decision-actions');
    for (const action of itemActions(item)) actions.append(button(actionLabel(action), async () => openForm(item, action), listFence, 'list'));
    node.append(actions);
    if (open && matches(item, open)) node.append(open.node);
    node.append(disclosure('Hide or mark (decides nothing)', marks(item)));
    return node;
  }

  function marks(item) {
    const box = element('div', undefined, 'decision-actions');
    if (item.state === 'open') box.append(button('Mark as seen', () => mark(item, 'acknowledgeItem'), listFence, 'list'));
    for (const [label, hours] of [['Snooze 4 hours', 4], ['Snooze 1 day', 24], ['Snooze 1 week', 168]]) {
      box.append(button(label, () => mark(item, 'snoozeItem', hours), listFence, 'list'));
    }
    return box;
  }

  async function mark(item, method, hours) {
    const started = scope(); requireUsable();
    const body = hours ? { snoozed_until: new Date(now() + hours * 3600000).toISOString() } : null;
    await command(`${method}:${item.item_id}`, body, (id, key) => (body ? data[method](id, item.item_id, body, key) : data[method](id, item.item_id, key)),
      () => current(started));
    if (!current(started)) return;
    await loadList();
    if (current(started)) notice(`${hours ? 'Snoozed' : 'Marked as seen'}. Nothing was decided; the agent or campaign still waits.`);
  }

  // -- deciding -------------------------------------------------------------------------------

  const matches = (item, reviewed) => usableItem(item) && item.item_id === reviewed.item.item_id && itemActions(item).includes(reviewed.action) &&
    item.subject_digest === reviewed.item.subject_digest && item.revision === reviewed.item.revision && item.cost_cents === reviewed.item.cost_cents;

  function requireUsable() {
    if (!isOwner()) throw new Error('Only a person can use the owner inbox.');
    if (!canMutate()) throw new Error(OFFLINE);
    if (!fresh(list)) throw new Error(STALE);
  }

  function openForm(item, action) {
    requireUsable();
    const node = element('div', undefined, 'inbox-decision');
    const message = element('textarea'); message.rows = 3; message.maxLength = item.kind === 'trading_data_decision' ? 500 : 8000;
    const agent = element('input'); const confirm = checkbox();
    const reviewed = { item, action, node, input: () => ({ message: message.value, agent: agent.value, confirmed: confirm.checked === true }) };
    node.append(element('h4', `${actionLabel(action)}: ${shown(item.title)}`), element('p', actionEffect(item, action)),
      recordFields([['Cost', costText(item)], ['Digest', item.subject_digest], ['Revision', item.revision]]),
      field(needsMessage(action) ? 'Message (required)' : 'Message (optional)', message));
    if (action === 'steer' && !item.agent) node.append(field('Agent to write to', agent));
    if (needsConfirmation(item, action)) node.append(field('I reviewed the cost, digest and effect shown here.', confirm, 'inbox-confirm'));
    listFence.reset('form');
    node.append(button(`Submit: ${actionLabel(action)}`, () => decide(reviewed), listFence, 'form'),
      button('Discard', async () => { open = null; renderList(); }));
    open = reviewed; renderList();
  }

  async function decide(reviewed) {
    const started = scope(); requireUsable();
    const { item, action } = reviewed; const key = attemptKey(started.connectionId, item.item_id);
    if (open !== reviewed || !list.items.some(entry => matches(entry, reviewed))) throw new Error(CHANGED);
    if (attempts.has(key)) throw new Error('Read this item again first.');
    const body = decisionBody(item, action, reviewed.input());
    const name = JSON.stringify([started.connectionId, item.item_id, body]); const count = completed.get(name) ?? 0;
    const attempt = { key, connectionId: started.connectionId, item, action, phase: 'sending', text: '' };
    attempts.set(key, attempt); renderList();
    let sent = false;
    try {
      const reply = await command(`decideItem:${item.item_id}:${count}`, body, async (id, commandKey) => {
        sent = true;
        const answer = await data.decideItem(id, item.item_id, body, commandKey);
        if (answer?.item_id !== item.item_id || answer.action !== action) throw new Error('The answer could not be read.');
        completed.set(name, count + 1);
        return answer;
      }, () => current(started));
      if (action !== 'steer' && reply.settled !== false) updateListed(item.item_id, null);
    } catch (error) {
      if (!sent) { attempts.delete(key); renderList(); throw error; }
      const refused = isRefusal(error);
      attempt.phase = 'unresolved';
      attempt.text = refused ? `${actionLabel(action)} was refused; nothing was decided. ${error.message}`
        : `Outcome unknown: the answer to “${actionLabel(action)}” was lost. It may or may not have been recorded.`;
      attempt.refused = refused;
      if (open === reviewed) open = null;
      if (scope().connectionId !== started.connectionId) throw new Error(attempt.text);
      renderList();
      throw new Error(await resolve(attempt));
    }
    attempts.delete(key);
    if (open === reviewed) open = null;
    if (scope().connectionId !== started.connectionId) return;
    renderList(); await loadList();
    if (current(started)) notice(action === 'steer' ? 'Message sent. The item stays open and nothing was approved.' : `${actionLabel(action)}: recorded.`);
  }

  /** Read an item back after a lost or refused decision. Its actions return only once this worked. */
  async function resolve(attempt) {
    const { item, connectionId, key } = attempt;
    let found;
    try {
      found = await findItem(cursor => {
        if (scope().connectionId !== connectionId) throw new Error('Connection changed.');
        return data.loadInbox(connectionId, null, { kind: item.kind, includeSnoozed: true, cursor, limit: FIND_PAGE });
      }, item.item_id);
    } catch (error) {
      // This read covers every project, so a refusal holds for whatever this connection lists now.
      if (ACCESS_REFUSED.includes(error?.status) && scope().connectionId === connectionId) clearRefused(error);
      throw new Error(`${attempt.text} The item could not be read again: ${error.message}`);
    }
    // Another read of the same attempt finished first, or the connection is gone.
    if (attempts.get(key) !== attempt || scope().connectionId !== connectionId) return attempt.text;
    attempts.delete(key);
    // A list read that started before this one may still show the item as it was.
    reads.begin('list');
    updateListed(item.item_id, found); renderList();
    const text = `${attempt.text} ${readBackText(found, { refused: attempt.refused, includesSnoozed: list?.includesSnoozed })}`;
    notice(text);
    return text;
  }

  // -- the involvement level ------------------------------------------------------------------

  async function loadLevel(target = { kind: targetKind.value, id: targetId.value.trim() }) {
    const read = reads.begin('level'); const readAt = now();
    if (!read.project) {
      involvement = null; levelForm.hidden = true; levelBox.replaceChildren(muted('Select a project to see its involvement level.'));
      availability(); return;
    }
    if (target.kind !== 'project' && !target.id) throw new Error('Give the campaign ID or agent name.');
    let view;
    try {
      view = await data.loadInvolvement(read.connectionId, read.project.id,
        { campaignId: target.kind === 'campaign' ? target.id : null, agent: target.kind === 'agent' ? target.id : null });
      if (read.live() && (view?.project_id !== read.project.id || typeof view.effective_level !== 'string' || !Array.isArray(view.scopes))) {
        throw new Error('The control plane did not return this project’s involvement level.');
      }
    } catch (error) {
      if (!read.live()) return;
      if (involvement) involvement.failed = true; else levelBox.replaceChildren(muted('Could not load the involvement level. Show it again to retry.'));
      availability(); throw error;
    }
    if (!read.live()) return;
    involvement = { view, target, readAt, failed: false };
    levelBox.replaceChildren(element('h3', target.kind === 'project' ? 'Level of the project' : `Level of ${target.kind} ${target.id}`), recordFields(involvementRows(view)));
    if (view.scopes.length) {
      levelBox.append(table(element, 'Settings that apply; the lowest wins', ['Scope', 'ID', 'Level', 'Revision', 'Set by', 'Reason', 'Set at'],
        view.scopes.map(item => [item.scope_kind, item.scope_id, item.level, item.revision, item.set_by, item.reason, item.created_at])));
    }
    levelBox.append(muted('A level grants nothing. Delegation terms, caps, self-approval rules, holds and stops apply at every level.'));
    levelConfirm.checked = false; levelForm.hidden = false;
    availability(); watchAge();
  }

  async function setLevel() {
    const started = scope(); const shownLevel = involvement;
    if (!isOwner()) throw new Error('Only a person can set an involvement level.');
    if (!canMutate()) throw new Error(OFFLINE);
    if (!fresh(shownLevel)) throw new Error(STALE);
    const { target, view } = shownLevel;
    const body = involvementBody(view, target, { level: level.value, reason: reason.value, confirmed: levelConfirm.checked === true });
    let sent = false;
    try {
      await command(`setInvolvement:${started.project.id}`, body, (id, key) => { sent = true; return data.setInvolvement(id, started.project.id, body, key); },
        () => current(started) && involvement === shownLevel);
    } catch (error) {
      if (!sent || !current(started)) throw error;
      const text = isRefusal(error) ? `The level was not changed. ${error.message}` : 'Outcome unknown: the answer was lost, and the level may or may not have changed.';
      involvement = null; levelForm.hidden = true; levelBox.replaceChildren(element('p', text, 'warning')); availability();
      try { await loadLevel(target); } catch { throw new Error(`${text} It could not be read again; show the level again before you change it.`); }
      throw new Error(`${text} The level shown was read again.`);
    }
    if (!current(started)) return;
    level.value = 'hands_on'; reason.value = ''; involvement = null; levelForm.hidden = true;
    await loadLevel(target);
    if (current(started)) notice('Level recorded. The next delegated decision reads it; work that is already approved keeps running.');
  }

  return {
    async load() {
      // These routes refuse every non-owner, so do not ask.
      ownerOnly.hidden = isOwner(); content.hidden = !isOwner();
      if (!isOwner()) return;
      const { connectionId } = scope();
      const unresolved = [...attempts.values()].filter(attempt => attempt.connectionId === connectionId && attempt.phase === 'unresolved');
      const results = await Promise.allSettled([loadList(), loadLevel()]);
      results.push(...await Promise.allSettled(unresolved.map(resolve)));
      const failed = results.find(result => result.status === 'rejected');
      if (failed) throw failed.reason;
    },
    clear({ keepSelection = false } = {}) {
      reads.cancel(); stopTimer(); stopTimer = () => {};
      list = involvement = open = null;
      // Another project starts unfiltered. Refreshing the same one keeps the filter.
      if (!keepSelection) { filter = 'all'; snoozed.checked = false; everywhere.value = targetKind.value = 'project'; targetId.value = ''; }
      listFence.reset('list'); listFence.reset('form');
      for (const node of [summary, cards, levelBox]) node.replaceChildren();
      renderStrip([], 0, 0);
      level.value = 'hands_on'; reason.value = ''; levelConfirm.checked = false; more.hidden = levelForm.hidden = true;
      availability();
    },
    availability,
  };
}

// -- mounting it in the workspace -------------------------------------------------------------

const REFUSALS = {
  item_changed: 'This item changed since you read it. Review it again before you decide.',
  item_already_settled: 'This item is already settled.',
  action_not_allowed: 'This action is not allowed on this item now.',
  idempotency_conflict: 'This command identifier was already used for a different request.',
  store_busy: 'The control store is busy. Try again shortly.',
  module_disabled_on_server: 'This campaign needs a domain module that is not enabled on this server. The owner can enable it on the Modules page, then try again.',
};
const STATUS_TEXT = {
  400: 'The control plane refused the request as invalid. Check the fields, then try again.',
  401: 'The session expired or was revoked. Reconnect with a current credential.',
  403: 'Not permitted. Only the owner can use the inbox and set levels, the record’s own approval rules still apply, and nothing can change while a restored control plane is on hold.',
  404: 'The record was not found, or this identity cannot see it. Refresh the inbox.',
  409: 'This changed since you read it, or its current state does not allow this. Refresh and review it again.',
  422: 'The control plane refused the request as invalid. Check the fields, then try again.',
  429: 'Too many requests. Wait before you try again.',
  503: 'The control plane is not ready. Check the service, then refresh.',
};
/** The error for a failed bridge result. Its text is fixed: a server's own words are never shown. */
export function inboxError(result, { command = false } = {}) {
  const { status = null, code = null, sent = true } = result ?? {};
  const known = own(REFUSALS, code) ?? own(STATUS_TEXT, String(status));
  let text;
  if (command && sent === false) text = 'The request was not sent. Reconnect, then try again.';
  else if (command && (status === null || status >= 500)) text = 'Command outcome is unknown. Refresh and read the record before you try again.';
  else if (status === null) text = 'The control plane did not answer. Check the connection, then refresh.';
  else text = known ?? 'The control plane refused the request.';
  const named = typeof code === 'string' && /^[a-z0-9_]{1,64}$/.test(code) ? `, ${code}` : '';
  return Object.assign(new Error(status === null ? text : `${text} (${status}${named})`), { status, code, sent });
}

/** The `data` methods of the view, over the bridge's result envelopes. */
export function createInboxData(api) {
  const unwrap = async (pending, options) => {
    const result = await pending;
    if (result?.ok !== true) throw inboxError(result, options);
    return result.value;
  };
  const command = { command: true };
  return {
    loadInbox: (id, projectId, query) => unwrap(api.ownerInbox(id, projectId, query)),
    decideItem: (id, itemId, body, key) => unwrap(api.decideInboxItem(id, itemId, body, key), command),
    acknowledgeItem: (id, itemId, key) => unwrap(api.acknowledgeInboxItem(id, itemId, key), command),
    snoozeItem: (id, itemId, body, key) => unwrap(api.snoozeInboxItem(id, itemId, body, key), command),
    loadInvolvement: (id, projectId, query) => unwrap(api.involvement(id, projectId, query)),
    setInvolvement: (id, projectId, body, key) => unwrap(api.setInvolvement(id, projectId, body, key), command),
  };
}

/** The mounted view, the count on its navigation entry and the summary under the project title.
 * The count is of the active project, or of everything while no project is selected. It covers
 * what the list shows by default: every undecided item that is not snoozed. It is taken from the
 * list whenever that was read, so it costs a request of its own only while the view is closed. */
export function createInboxPanel(tools) {
  // `watch` also gets each read of the count and the level, for the summary at the top of the project.
  const { api, $, scope, current, identity, watch } = tools;
  const remote = createInboxData(api);
  const reads = createReads({ scope, current });
  const isOwner = () => identity()?.role === 'human';
  let count = null; let level = null; let countStale = true; let levelStale = true; let countRefused = false;

  function render() {
    const total = isOwner() && Number.isSafeInteger(count?.total) ? count.total : 0;
    const waiting = `${total}${count?.incomplete ? '+' : ''} waiting`;
    $('inbox-badge').hidden = total === 0;
    $('inbox-badge').textContent = total === 0 ? '' : waiting;
    const { project } = scope();
    $('project-oversight').hidden = !project || !isOwner() || (!level && !count);
    $('project-oversight').textContent = [`Involvement: ${level ? levelName(level) : 'not read'}`,
      !count ? 'inbox not read' : total ? waiting : count.incomplete ? 'inbox incomplete' : 'nothing waiting'].join(' · ');
  }
  /** Run a read that also answers the count or the level. A newer read of the same wins. */
  async function observed(name, work, store) {
    const read = reads.begin(name); const pending = work();
    void watch?.(name === 'count' ? 'inbox' : name, pending);
    try {
      const value = await pending;
      if (read.live()) { store(value); render(); }
      return value;
    } catch (error) {
      if (read.live()) { store(null); render(); }
      throw error;
    }
  }
  const countRead = (id, projectId, query) => {
    countStale = countRefused = false;
    return observed('count', () => remote.loadInbox(id, projectId, query), page => {
      count = page && Number.isSafeInteger(page.counts?.total)
        ? { total: page.counts.total, incomplete: Boolean(page.sources_unavailable?.length) } : null;
    });
  };
  const levelRead = (id, projectId, query) => {
    levelStale = false;
    return observed('level', () => remote.loadInvolvement(id, projectId, query), view => {
      level = view?.project_id === projectId && typeof view.effective_level === 'string' ? view.effective_level : null;
    });
  };
  // Neither may fail the project selection it runs beside: a missing count or level is shown as such.
  async function refreshCount() {
    const { connectionId, project } = scope();
    try { await countRead(connectionId, project?.id ?? null, { limit: 1 }); } catch { /* Hidden instead. */ }
  }
  async function refreshLevel() {
    const { connectionId, project } = scope();
    if (!project) return;
    try { await levelRead(connectionId, project.id, {}); } catch { /* Shown as not read. */ }
  }
  async function refresh() {
    if (!isOwner() || !scope().connectionId) { render(); return; }
    await Promise.all([countStale && refreshCount(), levelStale && refreshLevel()]);
  }
  /** After any command the count is out of date, whatever the answer was. */
  const changing = method => async (...args) => {
    try { return await remote[method](...args); } finally { countStale = true; }
  };

  const data = {
    async loadInbox(id, projectId, query) {
      const counted = projectId === (scope().project?.id ?? null) && !query.kind && !query.includeSnoozed && !query.cursor;
      if (counted) return countRead(id, projectId, query);
      const page = await remote.loadInbox(id, projectId, query);
      if (countStale || countRefused) void refreshCount();
      return page;
    },
    loadInvolvement: (id, projectId, query) => (query.campaignId || query.agent ? remote : { loadInvolvement: levelRead }).loadInvolvement(id, projectId, query),
    decideItem: changing('decideItem'), acknowledgeItem: changing('acknowledgeItem'), snoozeItem: changing('snoozeItem'),
    setInvolvement: remote.setInvolvement,
  };
  /** Whichever list was refused, the count goes with it. The next list that can be read counts again. */
  const refused = error => { reads.begin('count'); count = null; countRefused = true; render(); void watch?.('inbox', Promise.reject(error)); };
  const view = createInboxView({ ...tools, data, root: $('inbox-root'), refused });
  render();
  return {
    async load() { try { await view.load(); } finally { await refresh(); } },
    refresh,
    clear(options) {
      reads.cancel(); count = level = null; countStale = levelStale = true; countRefused = false;
      view.clear(options); render();
    },
    availability: view.availability,
  };
}

import { errorText, isKind, UserError } from '../../core/errors';
import { createStore } from '../../core/store';
import type { Workspace } from '../../session/workspace';
import { accessRefused, actionLabel, CHANGED, decisionBody, FIND_PAGE, findItem, inboxCount, inboxPage, involvementBody, isRefusal, OFFLINE, PAGE, readBackText, replaceItem, sameItem, STALE, STALE_MS,
  type DecisionBody, type DecisionInput, type DecisionReply, type InboxCount, type InboxItem, type InboxPage, type InboxQuery, type InboxShown, type Involvement, type InvolvementBody, type LevelTarget } from './model';

/** Everything this feature reads or writes. `createInboxData` supplies it in the app. */
export interface InboxData {
  loadInbox(projectId: string | null, query: InboxQuery, signal?: AbortSignal): Promise<InboxPage>;
  decideItem(itemId: string, body: DecisionBody, key: string): Promise<DecisionReply>;
  acknowledgeItem(itemId: string, key: string): Promise<unknown>;
  snoozeItem(itemId: string, body: { snoozed_until: string }, key: string): Promise<unknown>;
  loadInvolvement(projectId: string, scope: { campaignId: string | null; agent: string | null }, signal?: AbortSignal): Promise<Involvement>;
  setInvolvement(projectId: string, body: InvolvementBody, key: string): Promise<unknown>;
}
export interface InboxFilter { everywhere: boolean; includeSnoozed: boolean }
export interface InboxList {
  items: InboxItem[]; next: string | null; total: number | null; overdue: number | null; unavailable: string[];
  /** Whether snoozed items were asked for, so that none listed means that there are none. */
  includesSnoozed: boolean;
  /** Every page was read, but the server counted more items than it listed. */
  missed: boolean;
  /** When the oldest page was asked for; null before the first answer. */
  readAt: number | null; loading: boolean; error: string | null;
}
/** A decision under way, or one whose item has not been read back yet. */
export interface Attempt { item: InboxItem; action: string; phase: 'sending' | 'unresolved'; refused: boolean; text: string }
export interface LevelState { target: LevelTarget; view: Involvement | null; readAt: number | null; loading: boolean; error: string | null }

const emptyList: InboxList = { items: [], next: null, total: null, overdue: null, unavailable: [], includesSnoozed: false, missed: false, readAt: null, loading: false, error: null };
const defaults: InboxFilter = { everywhere: false, includeSnoozed: false };
const PROJECT: LevelTarget = { kind: 'project', id: '' };
const emptyLevel: LevelState = { target: PROJECT, view: null, readAt: null, loading: false, error: null };
const REFUSED = 'The inbox was refused, so what was shown is cleared. Refresh to retry.';
export type InboxController = ReturnType<typeof createInboxController>;

export function createInboxController(ws: Workspace, data: InboxData, now: () => number = Date.now) {
  const list = createStore<InboxList>(emptyList);
  const filter = createStore<InboxFilter>(defaults);
  /** Which of the loaded items are drawn. It changes no request. */
  const shown = createStore<InboxShown>('all');
  const count = createStore<InboxCount | null>(null);
  const level = createStore<LevelState>(emptyLevel);
  const attempts = createStore<ReadonlyMap<string, Attempt>>(new Map());
  // Completed commands per scope: a failed one retries under its key, a completed one never lends
  // its key to a later identical message.
  const completed = new Map<string, number>();
  // Another project starts unfiltered. A refresh of the same one keeps the filters.
  ws.onClear(() => { list.set(emptyList); level.set(emptyLevel); count.set(null); filter.set(defaults); shown.set('all'); });
  // Attempts outlive a project change, so it cannot offer the actions of an item again too early.
  ws.onClear(() => { attempts.set(new Map()); completed.clear(); }, 'session');

  const setAttempt = (itemId: string, attempt: Attempt | null) => attempts.set(previous => {
    const next = new Map(previous);
    if (attempt) next.set(itemId, attempt); else next.delete(itemId);
    return next;
  });
  /** These routes refuse every non-owner, so they are never called for one. */
  const requireOwner = () => { if (!ws.isHuman()) throw new UserError('The owner inbox is shown to a person only.'); };
  const fresh = (state: { readAt: number | null; error: string | null }) => state.readAt !== null && state.error === null && now() - state.readAt < STALE_MS;
  /** Why nothing in this state can be changed now, or null. */
  const blocked = (state: { readAt: number | null; error: string | null }): string | null => (!ws.session.canMutate() ? OFFLINE : fresh(state) ? null : STALE);
  const requireUsable = (state: { readAt: number | null; error: string | null }) => {
    requireOwner();
    const reason = blocked(state);
    if (reason) throw new UserError(reason);
  };

  // -- the list -------------------------------------------------------------------------------

  /** Count what the list shows by default: every undecided item of the selected project, or of
   * everything without one, that is not snoozed. Resolves to the page that was read. */
  async function loadCount(signal?: AbortSignal): Promise<InboxPage> {
    requireOwner();
    const read = ws.reads.begin('inbox-count');
    try {
      const page = inboxPage(await data.loadInbox(ws.project.get()?.id ?? null, { kind: null, includeSnoozed: false, cursor: null, limit: 1 }, signal));
      if (read.live()) count.set(inboxCount(page));
      return page;
    } catch (error) {
      if (read.live() && !isKind(error, 'stale')) count.set(null);
      throw error;
    }
  }

  /** This identity may no longer see what was read before, so neither it nor its counts stay.
   * A decision whose outcome is unknown is still shown. */
  function clearRefused(error: unknown) { list.set({ ...emptyList, error: `${errorText(error)} ${REFUSED}` }); }
  /** Put an item as it is now, or null once it is settled, in place of the listed one. */
  const updateListed = (itemId: string, item: InboxItem | null) => list.set(state => ({ ...state, ...replaceItem(state.items, state, itemId, item, state) }));

  /** Read the list again, as many pages as are on screen, or add the next page. */
  async function loadList({ more = false, signal }: { more?: boolean; signal?: AbortSignal | undefined } = {}) {
    requireOwner();
    const read = ws.reads.begin('inbox'); const started = now();
    const { everywhere } = filter.get(); const project = everywhere ? null : ws.project.get()?.id ?? null;
    const before = list.get();
    // A further page belongs to the list on screen, whose own refresh may have failed since the choice.
    const includeSnoozed = more ? before.includesSnoozed : filter.get().includeSnoozed;
    // Snoozed items sort among the others, so they do not count towards a list that had none.
    const size = (entries: InboxItem[]) => (includeSnoozed === before.includesSnoozed ? entries : entries.filter(item => item?.state !== 'snoozed')).length;
    const wanted = size(before.items) + (more ? 1 : 0);
    let items = more ? before.items : []; let cursor = more ? before.next : null;
    // A list from its start, as it is by default, also answers the count. Another list needs its own count.
    const counting = !more && !includeSnoozed && project === (ws.project.get()?.id ?? null) ? ws.reads.begin('inbox-count') : null;
    const counted = counting || more ? null : loadCount(signal).catch(() => {});
    list.set(state => ({ ...state, loading: true }));
    try {
      let page: InboxPage;
      do {
        page = inboxPage(await data.loadInbox(project, { kind: null, includeSnoozed, cursor, limit: PAGE }, signal));
        if (cursor === null && counting?.live()) count.set(inboxCount(page));
        if (!read.live()) return;
        const seen = new Set(items.map(item => item?.item_id));
        items = [...items, ...page.items.filter(item => !seen.has(item?.item_id))];
        cursor = page.next_cursor;
      } while (cursor !== null && page.items.length > 0 && size(items) < wanted);
      list.set({ items, next: cursor, total: page.counts?.total ?? null, overdue: page.counts?.overdue ?? null, unavailable: page.sources_unavailable.map(source => String(source?.source)),
        includesSnoozed: includeSnoozed, missed: cursor === null && (page.counts?.total ?? 0) > items.length,
        readAt: more ? before.readAt : started, loading: false, error: more ? before.error : null });
      await counted;
    } catch (error) {
      if (counting?.live() && !isKind(error, 'stale')) count.set(null);
      if (!read.live()) return;
      if (accessRefused(error)) {
        clearRefused(error);
        if (!counted) count.set(null);
        throw error;
      }
      // The last good items stay on screen, but an error makes them undecidable.
      list.set(state => ({ ...state, loading: false, ...(isKind(error, 'stale') ? {} : { error: errorText(error) }) }));
      throw error;
    }
  }

  async function mark(item: InboxItem, hours: number | null) {
    requireUsable(list.get());
    const body = hours === null ? null : { snoozed_until: new Date(now() + hours * 3600000).toISOString() };
    const { live } = await ws.command(`${body ? 'snoozeItem' : 'acknowledgeItem'}:${item.item_id}`, body,
      key => (body ? data.snoozeItem(item.item_id, body, key) : data.acknowledgeItem(item.item_id, key)));
    if (!live) return;
    ws.say(`${body ? 'Snoozed' : 'Marked as seen'}. Nothing was decided; the agent or campaign still waits.`);
    await loadList().catch(() => {});
  }

  // -- deciding -------------------------------------------------------------------------------

  /** Decide an item as it was reviewed. True once the control plane confirmed the decision. */
  async function decide(reviewed: InboxItem, action: string, input: DecisionInput = {}): Promise<boolean> {
    requireUsable(list.get());
    const id = reviewed.item_id;
    if (attempts.get().has(id)) throw new UserError('Read this item again first.');
    if (!list.get().items.some(item => sameItem(item, reviewed, action))) throw new UserError(CHANGED);
    const body = decisionBody(reviewed, action, input);
    const name = JSON.stringify([id, body]); const count = completed.get(name) ?? 0;
    const started = ws.scope();
    let sent = false;
    setAttempt(id, { item: reviewed, action, phase: 'sending', refused: false, text: `Sending “${actionLabel(action)}”…` });
    try {
      const { result } = await ws.command(`decideItem:${id}:${count}`, body, async key => {
        sent = true;
        const answer = await data.decideItem(id, body, key);
        if (answer?.item_id !== id || answer.action !== action) throw new UserError('The answer could not be read.');
        completed.set(name, count + 1);
        return answer;
      });
      if (!ws.sameSession(started)) return false;
      if (action !== 'steer' && result.settled !== false) updateListed(id, null);
    } catch (error) {
      if (!ws.sameSession(started)) return false;
      if (!sent) { setAttempt(id, null); throw error; }
      const refused = isRefusal(error);
      setAttempt(id, { item: reviewed, action, phase: 'unresolved', refused,
        text: refused ? `${actionLabel(action)} was refused; nothing was decided. ${errorText(error)}`
          : `Outcome unknown: the answer to “${actionLabel(action)}” was lost. It may or may not have been recorded.` });
      throw new UserError(await resolve(id));
    }
    setAttempt(id, null);
    if (ws.current(started)) ws.say(action === 'steer' ? 'Message sent. The item stays open and nothing was approved.' : `${actionLabel(action)}: recorded.`);
    await loadList().catch(() => {});
    return true;
  }

  /** Read an item back after a lost or refused decision. Its actions return only once this worked. */
  async function resolve(id: string): Promise<string> {
    requireOwner();
    const attempt = attempts.get().get(id); const started = ws.scope();
    if (attempt?.phase !== 'unresolved') return '';
    let found: InboxItem | null;
    try {
      found = await findItem(cursor => {
        if (!ws.sameSession(started)) throw new UserError('Connection changed.');
        return data.loadInbox(null, { kind: attempt.item.kind, includeSnoozed: true, cursor, limit: FIND_PAGE });
      }, id);
    } catch (error) {
      // This read covers every project, so a refusal holds for whatever this session lists now.
      if (accessRefused(error) && ws.sameSession(started)) {
        // An older read still under way must not bring the items or their count back.
        ws.reads.cancel('inbox'); ws.reads.cancel('inbox-count');
        clearRefused(error); count.set(null);
      }
      throw new UserError(`${attempt.text} The item could not be read again: ${errorText(error)}`);
    }
    // Another read of the same attempt finished first, or the connection is gone.
    if (!ws.sameSession(started) || attempts.get().get(id) !== attempt) return attempt.text;
    // A list read that started before this one may still show the item as it was.
    ws.reads.cancel('inbox');
    list.set(state => ({ ...state, loading: false })); updateListed(id, found);
    setAttempt(id, null);
    const text = `${attempt.text} ${readBackText(found, { refused: attempt.refused, includesSnoozed: list.get().includesSnoozed })}`;
    ws.say(text);
    return text;
  }

  // -- the involvement level ------------------------------------------------------------------

  async function loadLevel(target: LevelTarget = level.get().target, signal?: AbortSignal) {
    requireOwner();
    const project = ws.project.get();
    if (!project) { level.set(emptyLevel); return; }
    if (target.kind !== 'project' && !target.id.trim()) throw new UserError('Give the campaign ID or agent name.');
    const wanted = { kind: target.kind, id: target.kind === 'project' ? '' : target.id.trim() };
    const read = ws.reads.begin('involvement'); const readAt = now(); const before = level.get();
    const same = before.target.kind === wanted.kind && before.target.id === wanted.id;
    level.set(same ? { ...before, loading: true } : { ...emptyLevel, target: wanted, loading: true });
    try {
      const view = await data.loadInvolvement(project.id, { campaignId: wanted.kind === 'campaign' ? wanted.id : null, agent: wanted.kind === 'agent' ? wanted.id : null }, signal);
      if (!read.live()) return;
      if (view?.project_id !== project.id || typeof view.effective_level !== 'string' || !Array.isArray(view.scopes)) {
        throw new UserError('The control plane did not return this project’s involvement level.');
      }
      level.set({ target: wanted, view, readAt, loading: false, error: null });
    } catch (error) {
      if (!read.live()) return;
      level.set(state => ({ ...state, loading: false, ...(isKind(error, 'stale') ? {} : { error: errorText(error) }) }));
      throw error;
    }
  }

  /** Set the level of the scope on screen. True once the control plane confirmed it. */
  async function setLevel(input: { level: string; reason?: string; confirmed?: boolean }): Promise<boolean> {
    const state = level.get(); const project = ws.project.get();
    requireUsable(state);
    if (!state.view || !project) throw new UserError('Show the level first.');
    const { target } = state; const started = ws.scope(); const body = involvementBody(state.view, target, input);
    // Unusable until it was read again, whatever the answer is.
    level.set({ ...state, readAt: null });
    let sent = false;
    try {
      await ws.command(`setInvolvement:${project.id}`, body, key => { sent = true; return data.setInvolvement(project.id, body, key); });
    } catch (error) {
      if (!ws.current(started)) return false;
      if (!sent) { level.set(state); throw error; }
      const text = isRefusal(error) ? `The level was not changed. ${errorText(error)}` : 'Outcome unknown: the answer was lost, and the level may or may not have changed.';
      level.set({ ...emptyLevel, target, error: text });
      try { await loadLevel(target); } catch { throw new UserError(`${text} It could not be read again; show the level again before you change it.`); }
      throw new UserError(`${text} The level shown was read again.`);
    }
    if (!ws.current(started)) return false;
    ws.say('Level recorded. The next delegated decision reads it; work that is already approved keeps running.');
    await loadLevel(target).catch(() => {});
    return true;
  }

  return { list, filter, shown, level, attempts, count, loadCount, loadList, loadLevel, decide, resolve, setLevel, now,
    blocked: { list: () => blocked(list.get()), level: () => blocked(level.get()) },
    acknowledge: (item: InboxItem) => mark(item, null),
    snooze: (item: InboxItem, hours: number) => mark(item, hours),
    more: () => loadList({ more: true }),
    /** Draw other items of those already loaded. It asks the server for nothing and marks nothing. */
    show: (name: InboxShown) => shown.set(name),
    /** Another scope starts an empty list. Asking for snoozed items, or not, keeps what is loaded until
     * the new list was read, so that an open review of an item in both lists stays open. */
    async setFilter(change: Partial<InboxFilter>) {
      const before = filter.get(); const next = { ...before, ...change };
      filter.set(next);
      if (next.everywhere !== before.everywhere) list.set(emptyList);
      await loadList();
    },
    load: async (signal?: AbortSignal) => {
      requireOwner();
      const unresolved = [...attempts.get()].filter(([, attempt]) => attempt.phase === 'unresolved').map(([id]) => id);
      const results: PromiseSettledResult<unknown>[] = await Promise.allSettled([loadList({ signal }), loadLevel(undefined, signal)]);
      results.push(...await Promise.allSettled(unresolved.map(resolve)));
      for (const result of results) if (result.status === 'rejected') throw result.reason;
    } };
}

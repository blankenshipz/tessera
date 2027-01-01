import type { Project } from '../api/types';
import { errorText, isKind, isRequestTimeout, UserError } from '../core/errors';
import { createStore, type Store } from '../core/store';
import type { Workspace } from '../session/workspace';

/** Runs the failed read again. Null when asking again cannot change the answer. */
export type Retry = () => Promise<unknown>;
export interface ListState<T> { items: T[]; more: boolean; loading: boolean; error: string | null; retry: Retry | null; loadedAt: number | null }
export interface RecordState<T> { value: T | null; loading: boolean; error: string | null; retry: Retry | null; loadedAt: number | null }
const emptyList = { items: [], more: false, loading: false, error: null, retry: null, loadedAt: null };
const emptyRecord = { value: null, loading: false, error: null, retry: null, loadedAt: null };

/** Refused, malformed or oversized reads get the same answer however often they are sent. A 408 may not. */
export const canRetry = (error: unknown) => isRequestTimeout(error) || !isKind(error, 'unauthorized', 'forbidden', 'invalid', 'origin_rejected', 'too_large');

export function requireProject(workspace: Workspace): Project {
  const project = workspace.project.get();
  if (!project) throw new UserError('Select a project first.');
  return project;
}

/** Shared failure path: keep the last good data on screen, record why it is not newer, and
 * rethrow so polling can back off. A superseded reply is dropped silently. */
function failure<S extends { loading: boolean; error: string | null; retry: Retry | null }>(store: Store<S>, live: boolean, error: unknown, retry: Retry): void {
  if (!live) return;
  store.set(state => ({ ...state, loading: false,
    ...(isKind(error, 'stale') ? {} : { error: errorText(error), retry: canRetry(error) ? retry : null }) }));
  throw error;
}

export interface PagedList<T> {
  state: Store<ListState<T>>;
  /** Re-read every page that is already on screen. */
  refresh(signal?: AbortSignal): Promise<void>;
  more(): Promise<void>;
  clear(): void;
}

export function createPagedList<T>(workspace: Workspace, name: string, options: {
  pageSize: number; until?: 'project' | 'session'; paged?: boolean; maxOffset?: number;
  fetch(page: { offset: number; limit: number }, signal?: AbortSignal): Promise<unknown>; check?(item: T): boolean;
}): PagedList<T> {
  const state = createStore<ListState<T>>(emptyList);
  const reads = options.until === 'session' ? workspace.sessionReads : workspace.reads;
  // A reply that is still on its way belongs to what was cleared.
  const clear = () => { reads.cancel(name); state.set(emptyList); };
  workspace.onClear(clear, options.until);

  const page = async (offset: number, signal?: AbortSignal): Promise<T[]> => {
    const items = await options.fetch({ offset, limit: options.pageSize }, signal);
    if (!Array.isArray(items) || (options.check && !items.every(options.check))) {
      throw new UserError(`The control plane did not return a usable ${name} list.`);
    }
    return items as T[];
  };
  const full = (items: T[], offset: number) => options.paged !== false && items.length >= options.pageSize && offset + items.length <= (options.maxOffset ?? 100000);

  const list: PagedList<T> = {
    state, clear,
    async refresh(signal) {
      const read = reads.begin(name);
      const wanted = state.get().items.length;
      state.set(previous => ({ ...previous, loading: true }));
      try {
        let items: T[] = []; let more = false;
        do {
          const next = await page(items.length, signal);
          if (!read.live()) return;
          more = full(next, items.length);
          items = [...items, ...next];
        } while (more && items.length < wanted);
        state.set({ items, more, loading: false, error: null, retry: null, loadedAt: Date.now() });
      } catch (error) { failure(state, read.live(), error, () => list.refresh()); }
    },
    async more() {
      if (state.get().loading) return;
      const read = reads.begin(name);
      const { items } = state.get();
      state.set(previous => ({ ...previous, loading: true }));
      try {
        const next = await page(items.length);
        if (!read.live()) return;
        state.set({ items: [...items, ...next], more: full(next, items.length), loading: false, error: null, retry: null, loadedAt: Date.now() });
      } catch (error) { failure(state, read.live(), error, () => list.refresh()); }
    },
  };
  return list;
}

export interface RecordResource<T> {
  state: Store<RecordState<T>>;
  load(fetch: () => Promise<T>, check?: (value: T) => boolean): Promise<T | null>;
  set(value: T): void;
  clear(): void;
}

export function createRecord<T>(workspace: Workspace, name: string, until?: 'project' | 'session'): RecordResource<T> {
  const state = createStore<RecordState<T>>(emptyRecord);
  const reads = until === 'session' ? workspace.sessionReads : workspace.reads;
  const clear = () => { reads.cancel(name); state.set(emptyRecord); };
  workspace.onClear(clear, until);
  const record: RecordResource<T> = {
    state, clear,
    set: value => state.set({ value, loading: false, error: null, retry: null, loadedAt: Date.now() }),
    async load(fetch, check) {
      const read = reads.begin(name);
      state.set(previous => ({ ...previous, loading: true }));
      try {
        const value = await fetch();
        if (!read.live()) return null;
        if (value === null || value === undefined || (check && !check(value))) {
          throw new UserError(`The control plane did not return a matching ${name}.`);
        }
        state.set({ value, loading: false, error: null, retry: null, loadedAt: Date.now() });
        return value;
      } catch (error) { failure(state, read.live(), error, () => record.load(fetch, check)); return null; }
    },
  };
  return record;
}
/** Used by controllers that must decide on a fresh read. */
export const STALE_REVIEW = 'This review is no longer current. Open it again.';

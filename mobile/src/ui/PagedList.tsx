import { Fragment, type ReactNode } from 'react';
import { View } from 'react-native';
import { useStore, type Store } from '../core/store';
import type { PagedList as Resource, RecordState, Retry } from '../sync/resource';
import { Banner } from './Banner';
import { Button } from './Button';
import { EmptyState, type EmptyStateProps } from './EmptyState';
import { Loading } from './Loading';
import { useReload } from './Screen';

/** The screen's own load also resumes halted polling, so it is preferred over the bare read. */
const retryWith = (retry: Retry | null, reload: Retry | null) => (retry ? { onRetry: reload ?? retry } : {});

/** Explicit “More” paging, as on the desktop. An error keeps the last good rows visible. */
export function PagedList<T>({ list, render, keyOf, empty, more = 'More' }: {
  list: Resource<T>; render: (item: T) => ReactNode; keyOf: (item: T, index: number) => string; empty: string | EmptyStateProps; more?: string;
}) {
  const state = useStore(list.state); const reload = useReload();
  return (
    <View style={{ gap: 12 }}>
      {state.error ? <Banner title={state.error} lines={state.items.length ? ['The rows below may be out of date.'] : []} {...retryWith(state.retry, reload)} /> : null}
      {state.items.map((item, index) => <Fragment key={keyOf(item, index)}>{render(item)}</Fragment>)}
      {!state.items.length && state.loading ? <Loading /> : null}
      {!state.items.length && !state.loading && !state.error && state.loadedAt !== null ? <EmptyState {...(typeof empty === 'string' ? { text: empty } : empty)} /> : null}
      {state.more ? <Button title={more} onPress={() => list.more()} disabled={state.loading} /> : null}
    </View>
  );
}

/** One loaded record: a spinner, an error above stale content, or the content. `onDemand` marks
 * a record read by a button, not by the screen's load, so “Try again” repeats that read. */
export function RecordView<T>({ store, render, idle, onDemand = false }: { store: Store<RecordState<T>>; render: (value: T) => ReactNode; idle?: string; onDemand?: boolean }) {
  const state = useStore(store); const reload = useReload();
  return (
    <View style={{ gap: 12 }}>
      {state.error ? <Banner title={state.error} lines={state.value ? ['The record below may be out of date.'] : []} {...retryWith(state.retry, onDemand ? null : reload)} /> : null}
      {state.value !== null ? render(state.value) : null}
      {state.value === null && state.loading ? <Loading /> : null}
      {state.value === null && !state.loading && !state.error && idle ? <EmptyState text={idle} /> : null}
    </View>
  );
}

import { useState } from 'react';
import { errorText, isKind } from '../core/errors';
import { canRetry } from '../sync/resource';
import { Banner } from './Banner';
import { Loading } from './Loading';
import { useLoad, useReload, type Interval, type Load } from './Screen';

export interface Loaded { loading: boolean; error: string | null; retry: boolean }
export interface TrackedLoad extends Loaded {
  /** Another read got the same data, so an earlier failure no longer applies. */
  clear(): void;
}
const LOADED: Loaded = { loading: false, error: null, retry: false };

/** `useLoad` for a screen whose data has no list or record of its own to report through. */
export function useTrackedLoad(key: string, load: Load, every: Interval = 'none', enabled = true): TrackedLoad {
  const [state, setState] = useState<Loaded>({ ...LOADED, loading: enabled });
  // The result of one load says nothing about the next one.
  const [shown, setShown] = useState({ key, every, enabled });
  if (shown.key !== key || shown.every !== every || shown.enabled !== enabled) { setShown({ key, every, enabled }); setState({ ...LOADED, loading: enabled }); }
  useLoad(key, async signal => {
    try {
      await load(signal);
      if (!signal.aborted) setState(LOADED);
    } catch (error) {
      if (!signal.aborted && !isKind(error, 'stale')) setState({ loading: false, error: errorText(error), retry: canRetry(error) });
      throw error;
    }
  }, every, enabled);
  return { ...state, clear: () => setState(LOADED) };
}

/** Shows a tracked load that is still running or has failed. Must be inside its `Screen`. */
export function LoadStatus({ state }: { state: Loaded }) {
  const reload = useReload();
  if (state.error) return <Banner title={state.error} {...(state.retry && reload ? { onRetry: reload } : {})} />;
  return state.loading ? <Loading /> : null;
}

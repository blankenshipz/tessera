import { createContext, useContext, useEffect, useRef, useState, type ReactNode } from 'react';
import { RefreshControl, ScrollView } from 'react-native';
import { useStore } from '../core/store';
import { useApp } from './AppContext';
import { useTheme } from './theme/ThemeProvider';

export type Load = (signal: AbortSignal) => Promise<unknown>;
export type Interval = 'none' | 'live' | 'log' | 'health';

function interval(kind: Interval, pollSeconds: number): number | null {
  if (kind === 'none' || pollSeconds === 0) return null;
  const floor = kind === 'log' ? 5 : kind === 'health' ? 60 : 0;
  return Math.max(floor, pollSeconds) * 1000;
}

/** Load when shown, again on an interval if asked, and never while hidden: only the visible
 * screen is mounted, so a mounted screen is the focused one. A `quiet` load never fails a refresh. */
export function useLoad(key: string, load: Load, every: Interval = 'none', enabled = true, quiet = false): void {
  const { polling, settings } = useApp();
  const latest = useRef(load);
  latest.current = load;
  useEffect(() => {
    if (!enabled) return undefined;
    return polling.register({ key, quiet, focused: () => true, everyMs: () => interval(every, settings.settings.get().pollSeconds),
      run: async signal => { await latest.current(signal); } });
  }, [polling, settings, key, every, enabled, quiet]);
}

const ReloadContext = createContext<(() => Promise<unknown>) | null>(null);
/** Runs the surrounding screen's load again; null where the screen has none. */
export const useReload = () => useContext(ReloadContext);

/** A scrolling page. `loadKey` is the task that pull-to-refresh runs. */
export function Screen({ children, loadKey }: { children: ReactNode; loadKey?: string }) {
  const app = useApp(); const theme = useTheme();
  const [refreshing, setRefreshing] = useState(false);
  const mounted = useRef(true);
  useEffect(() => { mounted.current = true; return () => { mounted.current = false; }; }, []);
  const refresh = async () => {
    setRefreshing(true);
    await app.workspace.guarded(() => app.polling.refresh(loadKey));
    if (mounted.current) setRefreshing(false);
  };
  return (
    <ScrollView keyboardShouldPersistTaps="handled" contentContainerStyle={{ gap: 12, padding: 16, paddingBottom: 40 }}
      {...(loadKey ? { refreshControl: <RefreshControl refreshing={refreshing} onRefresh={refresh} tintColor={theme.accent} /> } : {})}>
      <ReloadContext.Provider value={loadKey ? () => app.polling.refresh(loadKey) : null}>{children}</ReloadContext.Provider>
    </ScrollView>
  );
}

export function useProject() { return useStore(useApp().workspace.project); }

import { isKind, isOutage } from '../core/errors';
import { createStore } from '../core/store';
import type { Clock } from '../platform/types';
import type { SessionManager } from '../session/session';

export const FIRST_RETRY_MS = 5000;
export const MAX_RETRY_MS = 30000;
/** A connection that drops again within this time keeps its longer delay. */
const STABLE_MS = 60000;

/** The last check a person asked for. `failed` lasts until the connection returns. */
export type ManualCheck = 'idle' | 'checking' | 'failed';

/** Checks an offline session with one small read at a time, with the same delays as the web
 * interface and whatever the refresh interval is. Only reads are sent, never a command. */
export function createReconnect({ clock, session, refresh }: {
  clock: Clock; session: Pick<SessionManager, 'state' | 'status' | 'generation' | 'refreshRecovery'>; refresh: () => Promise<void>;
}) {
  const manual = createStore<ManualCheck>('idle');
  let foreground = true;
  let offline = false;
  let owed = false; // The connection returned while the app could not reload the screen.
  let timer: unknown = null;
  let delay = FIRST_RETRY_MS;
  let endedAt = -Infinity;
  let pending: Promise<void> | null = null;
  let controller: AbortController | null = null;

  const health = () => session.status()?.health ?? null;
  const cancel = () => { if (timer !== null) clock.clearTimer(timer); timer = null; };
  const ready = () => health() === 'offline' && foreground && !pending && manual.get() !== 'checking';
  const schedule = () => {
    cancel();
    if (ready()) timer = clock.setTimer(() => { timer = null; void check(); }, delay);
  };

  /** Joins a check that is already on its way. The reply reaches the session's health by itself. */
  const probe = (): Promise<void> => pending ??= (async () => {
    const own = controller = new AbortController();
    try { await session.refreshRecovery(own.signal); } finally {
      pending = null; controller = null;
      if (!own.signal.aborted) delay = Math.min(delay * 2, MAX_RETRY_MS);
    }
  })();

  const recovered = () => {
    owed = !foreground;
    // The screen that fails to load reports its own error.
    if (foreground) void refresh().catch(() => {});
  };

  async function check(): Promise<void> {
    cancel();
    if (!ready()) return;
    const generation = session.generation();
    // A failed check shows in the session's health; the next one is scheduled below.
    try { await probe(); } catch { /* still offline, or the session ended */ }
    // Someone who asked meanwhile is waiting for `checkNow`, which reloads the screen itself.
    if (generation !== session.generation() || manual.get() === 'checking') return;
    if (health() === 'online') recovered(); else schedule();
  }

  session.state.subscribe(() => {
    const now = health();
    if (now === 'offline') {
      if (offline) return;
      offline = true;
      if (clock.now() - endedAt >= STABLE_MS) delay = FIRST_RETRY_MS;
      schedule();
      return;
    }
    cancel();
    if (offline) endedAt = clock.now();
    offline = false;
    if (now === null) { owed = false; endedAt = -Infinity; manual.set('idle'); }
    else if (manual.get() === 'failed') manual.set('idle');
  });

  return {
    manual,
    /** Pauses while the app is away and checks at once on return. */
    setActive(active: boolean, { abortReads = false }: { abortReads?: boolean } = {}): void {
      foreground = active;
      if (!active) { cancel(); if (abortReads) controller?.abort(); return; }
      if (owed && health() === 'online') recovered(); else void check();
    },
    /** “Retry now”: check, then reload the visible screen even if the check failed. Rejects with
     * the first failure, except an outage that was over by the time the screen loaded. Automatic checks start again from the shortest delay. */
    async checkNow(): Promise<void> {
      const generation = session.generation();
      const same = () => generation === session.generation();
      const attempt = async (step: () => Promise<void>): Promise<{ error: unknown } | null> => {
        if (same()) try { await step(); } catch (error) { return { error }; }
        return null;
      };
      cancel();
      manual.set('checking');
      const checked = await attempt(probe);
      const loaded = await attempt(refresh);
      const recoveredSince = same() && health() === 'online' && isOutage(checked?.error);
      const failure = (recoveredSince ? null : checked) ?? loaded;
      if (same()) {
        // A check that was cancelled by leaving the app found nothing out.
        manual.set(health() === 'offline' && !isKind(failure?.error, 'stale') ? 'failed' : 'idle');
        if (health() === 'online' && !foreground) owed = true;
        delay = FIRST_RETRY_MS;
        schedule();
      }
      if (failure) throw failure.error;
    },
  };
}
export type Reconnect = ReturnType<typeof createReconnect>;

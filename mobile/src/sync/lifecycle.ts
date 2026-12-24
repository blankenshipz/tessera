import type { AppPhase, Clock } from '../platform/types';
import type { PollingManager } from './polling';
import type { Reconnect } from './reconnect';

/** Connects app foreground/background changes to auto-lock, polling and the offline check.
 * Auto-lock is decided before any read restarts. */
export function createLifecycle(deps: {
  clock: Clock; polling: PollingManager; reconnect: Pick<Reconnect, 'setActive'>; autoLockMinutes: () => number; locked: () => boolean; lock: () => void;
}) {
  let backgroundAt: number | null = null;
  return (phase: AppPhase): void => {
    if (phase !== 'active') {
      if (phase === 'background') backgroundAt ??= deps.clock.now();
      deps.polling.setActive(false, { abortReads: phase === 'background' });
      deps.reconnect.setActive(false, { abortReads: phase === 'background' });
      return;
    }
    const minutes = deps.autoLockMinutes();
    const away = backgroundAt === null ? 0 : deps.clock.now() - backgroundAt;
    backgroundAt = null;
    if (minutes > 0 && away > minutes * 60000 && !deps.locked()) deps.lock();
    deps.polling.setActive(true);
    deps.reconnect.setActive(true);
  };
}

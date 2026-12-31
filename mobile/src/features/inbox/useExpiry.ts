import { useEffect, useState } from 'react';
import { useApp } from '../../ui/AppContext';
import type { InboxController } from './controller';
import { STALE_MS } from './model';

/** Draw again at the moment something that was read at `readAt` becomes too old to decide. */
export function useExpiry(inbox: InboxController, readAt: number | null): void {
  const { clock } = useApp().platform; const [, draw] = useState(0);
  useEffect(() => {
    if (readAt === null) return undefined;
    const timer = clock.setTimer(() => draw(count => count + 1), Math.max(0, readAt + STALE_MS - inbox.now()));
    return () => clock.clearTimer(timer);
  }, [clock, inbox, readAt]);
}

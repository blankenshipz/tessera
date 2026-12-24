import { useEffect, useState } from 'react';
import { clock } from '../core/format';
import { useStore } from '../core/store';
import { HELD_BANNER, type SessionStatus } from '../session/session';
import { useApp } from '../ui/AppContext';
import { Banner } from '../ui/Banner';
import { Button } from '../ui/Button';
import { useLoad } from '../ui/Screen';
import { CredentialBanner } from '../features/health/CredentialBanner';

const WARN_MS = 10 * 60 * 1000;

/** Minutes until the credential expires, once that is ten minutes away or less. */
function useExpiry(status: SessionStatus): number | null {
  const { platform } = useApp(); const deadline = status.expiresAt ? Date.parse(status.expiresAt) : NaN;
  const [now, setNow] = useState(() => platform.clock.now());
  useEffect(() => {
    if (!Number.isFinite(deadline)) return undefined;
    // Wake for the warning, then once a minute; long waits are split to fit a 32-bit timer.
    const wait = deadline - WARN_MS - now;
    const timer = platform.clock.setTimer(() => setNow(platform.clock.now()), Math.min(Math.max(wait, 60000), 3600000));
    return () => platform.clock.clearTimer(timer);
  }, [platform, deadline, now]);
  const left = deadline - now;
  return Number.isFinite(left) && left <= WARN_MS ? Math.max(0, Math.ceil(left / 60000)) : null;
}

export function ShellBanners({ status }: { status: SessionStatus }) {
  const app = useApp(); const { held, lastOnlineAt } = useStore(app.session.state);
  const minutes = useExpiry(status);
  // Keeps the recovery hold and credential warnings current, and notices when a lost
  // connection returns even on a screen that does not refresh by itself.
  useLoad('shell', async signal => { await app.session.refreshRecovery(); await app.health.refreshBanner(signal); }, 'health');
  return <>
    {status.health === 'offline' ? <Banner title={`Offline — showing data from ${lastOnlineAt === null ? 'an unknown time' : clock(lastOnlineAt)}. Commands are disabled.`}>
      <Button title="Retry now" onPress={() => app.retryNow()} />
    </Banner> : null}
    {held ? <Banner title={HELD_BANNER} /> : null}
    {minutes !== null ? <Banner title={minutes ? `This credential expires in ${minutes} minute${minutes === 1 ? '' : 's'}.` : 'This credential has expired.'} /> : null}
    <CredentialBanner />
  </>;
}

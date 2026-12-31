import { useStore } from '../../core/store';
import { useNav } from '../../navigation/useNav';
import { useApp } from '../../ui/AppContext';
import { Banner } from '../../ui/Banner';
import { Button } from '../../ui/Button';

export function CredentialBanner() {
  const { health } = useApp(); const nav = useNav(); const banner = useStore(health.banner);
  if (!banner) return null;
  return (
    <Banner title={banner.severity === 'critical' ? 'A credential needs action' : 'A credential needs attention'} lines={banner.lines}>
      <Button title="Open operator health" onPress={() => nav.openTab('more', { name: 'health' })} />
    </Banner>
  );
}

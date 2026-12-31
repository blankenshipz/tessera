import { useState } from 'react';
import { useStore } from '../../core/store';
import { useNav } from '../../navigation/useNav';
import { useApp } from '../../ui/AppContext';
import { Button } from '../../ui/Button';
import { Card } from '../../ui/Card';
import { ConfirmSwitch } from '../../ui/ConfirmSwitch';
import { RecordFields } from '../../ui/RecordFields';
import { Screen } from '../../ui/Screen';
import { Text } from '../../ui/Text';

export function MoreScreen() {
  const { session } = useApp(); const nav = useNav(); const { status } = useStore(session.state);
  const [forget, setForget] = useState(false);
  return (
    <Screen>
      <Card label="Trading" onPress={() => nav.push({ name: 'trading' })}><Text variant="heading">Trading</Text><Text variant="muted">Read-only paper research on this instance. No project is needed.</Text></Card>
      <Card label="Settings" onPress={() => nav.push({ name: 'settings' })}><Text variant="heading">Settings</Text><Text variant="muted">Refresh interval and automatic lock</Text></Card>
      <Card label="Appearance" onPress={() => nav.push({ name: 'appearance' })}><Text variant="heading">Appearance</Text><Text variant="muted">Theme and palette</Text></Card>
      {status ? <RecordFields rows={[['Connection', status.name], ['Address', status.endpoint], ['Principal', status.principalId], ['Organization', status.organizationId],
        ['Role', status.role], ['Credential kind', status.kind], ['Session expires', status.expiresAt]]} /> : null}
      <Button primary title="Lock" onPress={() => session.lock()} />
      <Button title="Switch connection" onPress={() => session.lock()} />
      <ConfirmSwitch label="Remove the stored credential from this device" value={forget} onChange={setForget} />
      <Button title="Sign out and forget credential" disabled={!forget} onPress={() => session.signOut()} />
      <Text variant="muted">Signing out does not revoke the credential on the control plane.</Text>
    </Screen>
  );
}

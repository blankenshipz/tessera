import { useStore } from '../../core/store';
import { endpointClass } from '../../core/url';
import { useNav } from '../../navigation/useNav';
import { Actions } from '../../ui/Actions';
import { useApp } from '../../ui/AppContext';
import { Banner } from '../../ui/Banner';
import { Button } from '../../ui/Button';
import { Card } from '../../ui/Card';
import { EmptyState } from '../../ui/EmptyState';
import { Screen } from '../../ui/Screen';
import { Tag } from '../../ui/Tag';
import { Text } from '../../ui/Text';

export function ProfilesScreen() {
  const { profiles, session, settings } = useApp(); const nav = useNav();
  const list = useStore(profiles.list); const { endedReason } = useStore(session.state);
  const { lastProfileId } = useStore(settings.settings);
  return (
    <Screen>
      <Text variant="title">Tessera connections</Text>
      {endedReason ? <Banner title={endedReason} /> : null}
      <Text variant="muted">Each connection stores its credential in this device's secure storage and sends it only to its own address.</Text>
      {list.map(profile => (
        <Card key={profile.id}>
          <Text variant="heading">{profile.name}</Text>
          <Text variant="muted">{`${profile.origin} · ${endpointClass(profile.origin)}`}</Text>
          {profile.id === lastProfileId ? <Tag value="last used" /> : null}
          {profile.needsCredential ? <Text variant="error">Credential needed</Text> : null}
          <Actions>
            {profile.needsCredential ? null : <Button primary title="Unlock" onPress={() => nav.push({ name: 'unlock', profileId: profile.id })} />}
            <Button title={profile.needsCredential ? 'Enter credential' : 'Edit or replace credential'} onPress={() => nav.push({ name: 'profileEdit', profileId: profile.id })} />
          </Actions>
        </Card>
      ))}
      {list.length ? null : <EmptyState title="No connection yet." text="Choose “Add connection” and enter the address of your control plane." />}
      <Button primary title="Add connection" onPress={() => nav.push({ name: 'profileEdit' })} />
    </Screen>
  );
}

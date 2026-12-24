import { useEffect, useRef, useState } from 'react';
import { errorText } from '../../core/errors';
import { useStore } from '../../core/store';
import { useNav } from '../../navigation/useNav';
import { useApp } from '../../ui/AppContext';
import { Banner } from '../../ui/Banner';
import { Button } from '../../ui/Button';
import { EmptyState } from '../../ui/EmptyState';
import { Screen } from '../../ui/Screen';
import { Text } from '../../ui/Text';

export function UnlockScreen({ profileId }: { profileId: string }) {
  const { connection, profiles, session } = useApp(); const nav = useNav();
  const profile = useStore(profiles.list).find(item => item.id === profileId);
  const { endedReason } = useStore(session.state);
  const [failure, setFailure] = useState<string | null>(null); const [diagnosis, setDiagnosis] = useState<string | null>(null);
  const mounted = useRef(true);
  useEffect(() => { mounted.current = true; return () => { mounted.current = false; }; }, []);
  if (!profile) return <Screen><EmptyState title="This connection profile no longer exists." text="It was removed from this device." action={{ title: 'Back to connections', onPress: nav.pop }} /></Screen>;
  const unlock = async () => {
    setFailure(null); setDiagnosis(null);
    try { await connection.unlock(profileId); } catch (error) { if (mounted.current) setFailure(errorText(error)); }
  };
  return (
    <Screen>
      <Text variant="title">{profile.name}</Text>
      <Text variant="muted">{profile.origin}</Text>
      {endedReason && !failure ? <Banner title={endedReason} /> : null}
      {failure ? <Banner title={failure}>{diagnosis ? <Text variant="muted">{diagnosis}</Text> : null}</Banner> : null}
      {profile.needsCredential ? <Text variant="error">Credential needed</Text> : <Button primary title="Unlock" onPress={unlock} />}
      <Button title="Replace credential" onPress={() => nav.push({ name: 'profileEdit', profileId })} />
      {failure ? <Button title="Diagnose" onPress={async () => { const text = await connection.diagnose(profile.origin, profile.allowInsecureHttp); if (mounted.current) setDiagnosis(text); }} /> : null}
    </Screen>
  );
}

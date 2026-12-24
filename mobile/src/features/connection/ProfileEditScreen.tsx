import { useEffect, useRef, useState } from 'react';
import type { CredentialMode } from '../../core/credential';
import { errorText } from '../../core/errors';
import { HTTP_WARNING } from '../../core/url';
import { useNav } from '../../navigation/useNav';
import { useApp } from '../../ui/AppContext';
import { Banner } from '../../ui/Banner';
import { Button } from '../../ui/Button';
import { ConfirmSwitch } from '../../ui/ConfirmSwitch';
import { Choices, Input } from '../../ui/Field';
import { Screen } from '../../ui/Screen';
import { Text } from '../../ui/Text';
import { CLEARTEXT_BLOCKED } from './controller';

const MODES = [
  { value: 'file', label: 'Pick an owner.header file' },
  { value: 'header', label: 'Paste the Authorization header line' },
  { value: 'token', label: 'Paste the token only' },
];

export function ProfileEditScreen({ profileId }: { profileId?: string | undefined }) {
  const { connection, profiles } = useApp(); const nav = useNav();
  const [existing] = useState(() => (profileId ? profiles.get(profileId) : null));
  const [name, setName] = useState(existing?.name ?? '');
  const [url, setUrl] = useState(existing?.origin ?? '');
  const [allowInsecureHttp, setAllow] = useState(existing?.allowInsecureHttp ?? false);
  const [mode, setMode] = useState<CredentialMode>('file');
  const [credential, setCredential] = useState('');
  const [requireAuthentication, setRequire] = useState(existing?.deviceAuth ?? false);
  const [failure, setFailure] = useState<string | null>(null);
  const [diagnosis, setDiagnosis] = useState<string | null>(null);
  const [removing, setRemoving] = useState(false);
  const mounted = useRef(true);
  useEffect(() => { mounted.current = true; return () => { mounted.current = false; }; }, []);

  const attempt = async (secret: string) => {
    setFailure(null); setDiagnosis(null);
    // The field is emptied before anything is sent, so a failure never leaves it on screen.
    setCredential('');
    try { await connection.connect({ profileId, name, url, allowInsecureHttp, mode, credential: secret, requireAuthentication }); } catch (error) {
      if (mounted.current) setFailure(errorText(error));
    }
  };
  const pick = async () => {
    let text: string | null;
    try { text = await connection.pickHeader(); } catch (error) { setFailure(errorText(error)); return; }
    if (text !== null) await attempt(text);
  };
  const save = async () => {
    setFailure(null);
    try { await connection.saveWithoutCredential({ profileId, name, url, allowInsecureHttp, mode, credential: '', requireAuthentication }); } catch (error) {
      if (mounted.current) setFailure(errorText(error));
      return;
    }
    nav.pop();
  };
  return (
    <Screen>
      <Text variant="title">{existing ? 'Edit connection' : 'Add connection'}</Text>
      <Input label="Connection name" value={name} onChange={setName} maxLength={200} />
      <Input label="Control-plane address" value={url} onChange={setUrl} maxLength={2000} help="For example https://control.example.test" />
      <ConfirmSwitch label="Allow unencrypted HTTP for this address" value={allowInsecureHttp} onChange={setAllow} disabled={!connection.cleartextBuild} />
      {connection.cleartextBuild ? null : <Text variant="muted">{CLEARTEXT_BLOCKED}</Text>}
      {allowInsecureHttp ? <Banner title={HTTP_WARNING} /> : null}
      <Choices label="Credential" options={MODES} chosen={[mode]} onToggle={value => { setMode(value as CredentialMode); setCredential(''); }} />
      {mode === 'file' ? null : <Input secret label={mode === 'header' ? 'Authorization header line' : 'Token'} value={credential} onChange={setCredential} maxLength={4200} />}
      {connection.canAuthenticate() ? <ConfirmSwitch label="Ask for device authentication before using this credential" value={requireAuthentication} onChange={setRequire} /> : null}
      <Text variant="muted">The credential is checked against this address first and is stored only if the control plane accepts it.</Text>
      {failure ? <Banner title={failure}>{diagnosis ? <Text variant="muted">{diagnosis}</Text> : null}</Banner> : null}
      {mode === 'file' ? <Button primary title="Choose file and connect" onPress={pick} /> : <Button primary title="Connect" disabled={!credential} onPress={() => attempt(credential)} />}
      {failure ? <Button title="Diagnose" onPress={async () => { const text = await connection.diagnose(url, allowInsecureHttp); if (mounted.current) setDiagnosis(text); }} /> : null}
      {existing ? <Button title="Save name only" onPress={save} /> : null}
      {existing ? <ConfirmSwitch label="Delete this connection and its stored credential" value={removing} onChange={setRemoving} /> : null}
      {existing && removing ? <Button title="Delete connection" onPress={async () => { await profiles.remove(existing.id); nav.pop(); }} /> : null}
    </Screen>
  );
}

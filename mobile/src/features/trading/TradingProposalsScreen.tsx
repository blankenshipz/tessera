import { useState } from 'react';
import { useNav } from '../../navigation/useNav';
import { useApp } from '../../ui/AppContext';
import { Button } from '../../ui/Button';
import { Choices, Input } from '../../ui/Field';
import { Screen, useLoad } from '../../ui/Screen';
import { Text } from '../../ui/Text';
import { TradingView } from './TradingView';

const KINDS = [{ value: '', label: 'All' }, { value: 'build', label: 'Build' }, { value: 'resolution', label: 'Resolution' }, { value: 'policy', label: 'Policy' }];
export function TradingProposalsScreen() {
  const { trading, workspace } = useApp(); const nav = useNav(); const [kind, setKind] = useState(''); const [id, setId] = useState('');
  useLoad(`proposals:${kind}`, () => trading.proposals(kind || null));
  return (
    <Screen loadKey={`proposals:${kind}`}>
      <Text variant="muted">This screen only reads proposals. Those that wait for you are decided in the inbox.</Text>
      {workspace.isHuman() ? <Button title="Open the inbox" onPress={() => nav.switchTab('inbox')} /> : null}
      <Choices label="Kind" options={KINDS} chosen={[kind]} onToggle={setKind} />
      <Input label="Proposal ID" value={id} onChange={setId} maxLength={128} />
      <Button title="Read one proposal" disabled={!id.trim()} onPress={() => trading.proposal(id.trim())} />
      <TradingView prefixes={['proposal']} />
    </Screen>
  );
}

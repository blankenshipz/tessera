import { useState } from 'react';
import { useApp } from '../../ui/AppContext';
import { Button } from '../../ui/Button';
import { Choices, Input } from '../../ui/Field';
import { Screen, useLoad } from '../../ui/Screen';
import { Text } from '../../ui/Text';
import { TradingView } from './TradingView';

const KINDS = [{ value: '', label: 'All' }, { value: 'build', label: 'Build' }, { value: 'resolution', label: 'Resolution' }, { value: 'policy', label: 'Policy' }];
export function TradingProposalsScreen() {
  const { trading } = useApp(); const [kind, setKind] = useState(''); const [id, setId] = useState('');
  useLoad(`proposals:${kind}`, () => trading.proposals(kind || null));
  return (
    <Screen loadKey={`proposals:${kind}`}>
      <Text variant="muted">Proposals are decided elsewhere. This app only reads them.</Text>
      <Choices label="Kind" options={KINDS} chosen={[kind]} onToggle={setKind} />
      <Input label="Proposal ID" value={id} onChange={setId} maxLength={128} />
      <Button title="Read one proposal" disabled={!id.trim()} onPress={() => trading.proposal(id.trim())} />
      <TradingView prefixes={['proposal']} />
    </Screen>
  );
}

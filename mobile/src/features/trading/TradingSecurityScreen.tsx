import { useState } from 'react';
import { useApp } from '../../ui/AppContext';
import { Button } from '../../ui/Button';
import { Input } from '../../ui/Field';
import { Screen, useLoad } from '../../ui/Screen';
import { Text } from '../../ui/Text';
import { TradingView } from './TradingView';

export function TradingSecurityScreen({ securityId }: { securityId: string }) {
  const { trading } = useApp(); const [policyRef, setPolicy] = useState(''); const [planPinDigest, setPin] = useState('');
  useLoad(`security:${securityId}`, () => trading.security(securityId));
  return (
    <Screen loadKey={`security:${securityId}`}>
      <Text variant="title">{securityId}</Text>
      <TradingView prefixes={[`security:${securityId}`]} />
      <Input label="Policy reference" value={policyRef} onChange={setPolicy} maxLength={200} />
      <Input label="Plan pin digest" value={planPinDigest} onChange={setPin} maxLength={100} help="A final return needs one of the two." />
      <Button title="Read final return" disabled={!policyRef.trim() && !planPinDigest.trim()} onPress={() => trading.finalReturn(securityId, {
        ...(policyRef.trim() ? { policyRef: policyRef.trim() } : {}), ...(planPinDigest.trim() ? { planPinDigest: planPinDigest.trim() } : {}) })} />
      <TradingView prefixes={[`finalReturn:${securityId}`]} />
    </Screen>
  );
}

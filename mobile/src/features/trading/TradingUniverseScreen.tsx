import { useState } from 'react';
import { useStore } from '../../core/store';
import { useNav } from '../../navigation/useNav';
import { Actions } from '../../ui/Actions';
import { useApp } from '../../ui/AppContext';
import { Button } from '../../ui/Button';
import { Input } from '../../ui/Field';
import { Screen } from '../../ui/Screen';
import { TradingView } from './TradingView';

/** Security identifiers found anywhere in a loaded record, bounded. */
function securityIds(value: unknown, found = new Set<string>()): Set<string> {
  if (found.size >= 50) return found;
  if (typeof value === 'string') { if (/^sm_[0-9a-f]{16}$/.test(value)) found.add(value); }
  else if (typeof value === 'object' && value !== null) for (const item of Object.values(value)) securityIds(item, found);
  return found;
}
export function TradingUniverseScreen() {
  const { trading } = useApp(); const nav = useNav(); const { value } = useStore(trading.view);
  const [on, setOn] = useState(''); const [ticker, setTicker] = useState('');
  const mine = value && /^(universe|resolve):/.test(value.key) ? value.data : null;
  return (
    <Screen>
      <Input label="Date (YYYY-MM-DD)" value={on} onChange={setOn} maxLength={10} />
      <Input label="Ticker (to resolve one symbol)" value={ticker} onChange={setTicker} maxLength={32} />
      <Actions>
        <Button title="Read universe" disabled={!on} onPress={() => trading.universe(on.trim())} />
        <Button title="Resolve ticker" disabled={!on || !ticker} onPress={() => trading.resolve(ticker.trim(), on.trim())} />
      </Actions>
      {mine ? [...securityIds(mine)].map(id => <Button key={id} title={`Open ${id}`} onPress={() => nav.push({ name: 'tradingSecurity', securityId: id })} />) : null}
      <TradingView prefix={mine ? value!.key : 'universe'} />
    </Screen>
  );
}

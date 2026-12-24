import { useRef } from 'react';
import { useNav } from '../../navigation/useNav';
import { Actions } from '../../ui/Actions';
import { useApp } from '../../ui/AppContext';
import { Button } from '../../ui/Button';
import { Card } from '../../ui/Card';
import { JsonTree } from '../../ui/JsonTree';
import { RecordView } from '../../ui/PagedList';
import { RecordFields } from '../../ui/RecordFields';
import { Screen, useLoad } from '../../ui/Screen';
import { Text } from '../../ui/Text';
import { TRADING_TEXT } from './detect';
import { TradingView } from './TradingView';

export function TradingScreen() {
  const { trading } = useApp(); const nav = useNav();
  // The first load uses this session's cached answer; pull-to-refresh asks again.
  const asked = useRef(false);
  useLoad('trading', async signal => { const again = asked.current; asked.current = true; await trading.detect(again, signal); });
  return (
    <Screen loadKey="trading">
      <Text variant="muted">Read-only. This app places no orders and changes no Trading record.</Text>
      <RecordView store={trading.status} render={({ state, code, status, module }) => <>
        <Card><Text variant="heading">{TRADING_TEXT[state]}</Text>{code ? <Text variant="muted">{`Code: ${code}`}</Text> : null}
          {module ? <RecordFields rows={[['Module version', module.module_version], ['Installed', module.installed ? 'yes' : 'no'], ['Enabled', module.enabled ? 'yes' : 'no'],
            ['Active', module.active ? 'yes' : 'no'], ['Activation problem', module.activation_problem]]} /> : null}</Card>
        {state === 'available' ? <>
          <Card><Text variant="heading">Security master status</Text><JsonTree value={status} /></Card>
          <Actions>
            <Button title="Universe" onPress={() => nav.push({ name: 'tradingUniverse' })} />
            <Button title="Proposals" onPress={() => nav.push({ name: 'tradingProposals' })} />
            <Button title="Audit" onPress={() => trading.audit()} />
            <Button title="Review queue" onPress={() => trading.review()} />
            <Button title="Policies" onPress={() => trading.policies()} />
          </Actions>
          <TradingView prefix="audit" /><TradingView prefix="review" /><TradingView prefix="policies" />
        </> : null}
        {state === 'available' || state === 'not_configured' ? <Button title="Vendor archive status" onPress={() => nav.push({ name: 'archiveStatus' })} /> : null}
      </>} />
    </Screen>
  );
}

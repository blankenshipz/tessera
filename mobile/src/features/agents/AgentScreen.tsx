import { useState } from 'react';
import { shown } from '../../core/format';
import { useNav } from '../../navigation/useNav';
import { Actions } from '../../ui/Actions';
import { useApp } from '../../ui/AppContext';
import { Button } from '../../ui/Button';
import { DataTable } from '../../ui/DataTable';
import { Disclosure } from '../../ui/Disclosure';
import { Input } from '../../ui/Field';
import { JsonTree } from '../../ui/JsonTree';
import { OwnerOnly } from '../../ui/OwnerOnly';
import { RecordView } from '../../ui/PagedList';
import { RecordFields } from '../../ui/RecordFields';
import { Screen, useLoad } from '../../ui/Screen';
import { Text } from '../../ui/Text';
import { AgentConnectorAccess } from '../connectors/AgentConnectorAccess';
import { AgentStatus } from './AgentStatus';
import { agentRows, CONTROLS, waitingCampaignRows, type AgentVerb } from './model';

export function AgentScreen({ agent }: { agent: string }) {
  const { agents, connectors, workspace } = useApp(); const nav = useNav(); const [message, setMessage] = useState('');
  // Connector access reports its own failure, which must not stop the agent from refreshing.
  useLoad(`agent:${agent}`, signal => Promise.all([agents.open(agent, signal), connectors.access() ? connectors.loadAccess(signal).catch(() => {}) : null]), 'live', workspace.isHuman());
  const say = async () => { if (await agents.say(agent, message)) setMessage(''); };
  return (
    <Screen loadKey={`agent:${agent}`}>
      <OwnerOnly need="human">
        <Text variant="title">{agent}</Text>
        <RecordView store={agents.detail} render={item => {
          const waits = waitingCampaignRows(item);
          return <>
            <AgentStatus agent={item} />
            <RecordFields rows={agentRows(item)} />
            {waits.length ? <DataTable caption="Waiting campaigns" headers={['Campaign', 'Run', 'Until', 'Deadline']} rows={waits} /> : null}
            {item.last_reply ? <><Text variant="label">Last reply (agent text, not verified)</Text><Text selectable>{shown(item.last_reply)}</Text></> : null}
            {item.boundary ? <Text variant="muted">{item.boundary}</Text> : null}
            <AgentConnectorAccess agent={item} />
            <Disclosure title="Complete agent record"><JsonTree value={item} /></Disclosure>
          </>;
        }} />
        <Actions>
          {(Object.keys(CONTROLS) as AgentVerb[]).map(verb => <Button key={verb} command title={CONTROLS[verb].title} onPress={() => workspace.sheet.set(agents.controlForm(agent, verb))} />)}
          <Button title="Open log" onPress={() => nav.push({ name: 'agentLog', agent })} />
        </Actions>
        <Input multiline label="Message to agent" value={message} onChange={setMessage} maxLength={8000} help="A message is information. It grants and approves nothing." />
        <Button command title="Record message" disabled={!message.trim()} onPress={say} />
      </OwnerOnly>
    </Screen>
  );
}

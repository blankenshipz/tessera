import { useState } from 'react';
import type { AgentQuestion } from '../../api/types';
import { shown } from '../../core/format';
import { useNav } from '../../navigation/useNav';
import { useApp } from '../../ui/AppContext';
import { Button } from '../../ui/Button';
import { Card } from '../../ui/Card';
import { Input } from '../../ui/Field';
import { NoProject } from '../../ui/NoProject';
import { OwnerOnly } from '../../ui/OwnerOnly';
import { PagedList } from '../../ui/PagedList';
import { Screen, useLoad, useProject } from '../../ui/Screen';
import { Tag } from '../../ui/Tag';
import { Text } from '../../ui/Text';
import { PendingToolApprovals } from '../connectors/ConnectorParts';
import { agentField, harnessText, agentHarnessCode, lastRunText } from './model';

function Question({ item }: { item: AgentQuestion }) {
  const { agents } = useApp(); const [text, setText] = useState('');
  return (
    <Card urgent>
      <Text>{shown(item.question)}</Text>
      <Text variant="muted">{`Run ${shown(item.run_id)} · asked ${shown(item.recorded_at)}`}</Text>
      {item.options?.map((option, index) => <Button key={index} title={`Use “${shown(option)}”`} onPress={() => setText(shown(option))} />)}
      <Input multiline label="Answer" value={text} onChange={setText} maxLength={8000} />
      <Button command title="Record answer" disabled={!text.trim()} onPress={() => agents.answer(item, text)} />
    </Card>
  );
}
export function AgentsScreen() {
  const { agents, connectors, workspace } = useApp(); const nav = useNav(); const project = useProject();
  // The approvals block reports its own failure, which must not stop the agents from refreshing.
  useLoad('agents', signal => Promise.all([agents.load(signal), connectors.access() ? connectors.loadApprovals(signal).catch(() => {}) : null]), 'live', !!project && workspace.isHuman());
  if (!project) return <NoProject />;
  return (
    <Screen loadKey="agents">
      <OwnerOnly need="human">
        <PendingToolApprovals />
        <Text variant="title">Open questions</Text>
        <PagedList list={agents.questions} keyOf={item => `${item.run_id}:${item.question_id}`} empty={{ title: 'No agent is waiting for an answer.', text: 'Questions from hosted agents appear here.' }} render={item => <Question item={item} />} />
        <Text variant="title">Agents</Text>
        <PagedList list={agents.agents} keyOf={item => item.agent} empty={{ title: 'No hosted agents in this project.', text: 'Agents appear here once their host reports to the control plane.' }} render={item => (
          <Card label={`Open agent ${item.agent}`} onPress={() => nav.push({ name: 'agent', agent: item.agent })}>
            <Text variant="heading">{item.agent}</Text>
            <Tag value={item.killed ? 'project kill active' : item.paused ? 'paused' : agentField(item, 'state')} />
            <Text variant="muted">{`Last run: ${lastRunText(item)}`}</Text>
            <Text variant="muted">{`Harness: ${harnessText(agentHarnessCode(item))}`}</Text>
            <Text variant="muted">{`Last report: ${shown(item.reported_at)}`}</Text>
          </Card>
        )} />
      </OwnerOnly>
    </Screen>
  );
}

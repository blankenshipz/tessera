import { useState } from 'react';
import type { AgentQuestion } from '../../api/types';
import { shown } from '../../core/format';
import { useStore } from '../../core/store';
import { useNav } from '../../navigation/useNav';
import { useApp } from '../../ui/AppContext';
import { Button } from '../../ui/Button';
import { Card } from '../../ui/Card';
import { Input } from '../../ui/Field';
import { NoProject } from '../../ui/NoProject';
import { OwnerOnly } from '../../ui/OwnerOnly';
import { PagedList } from '../../ui/PagedList';
import { Screen, useLoad, useProject } from '../../ui/Screen';
import { Text } from '../../ui/Text';
import { PendingToolApprovals } from '../connectors/ConnectorParts';
import { AgentStatus } from './AgentStatus';
import { AutonomyCard } from './AutonomyCard';
import { MemoryCard } from './MemoryCard';
import { agentHarnessCode, agentWaits, harnessText, lastRunText, LEVELS_READ } from './model';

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
  // The autonomy card shows its own failures too, and still ends its reads when the agents cannot be read.
  useLoad('agents', async signal => {
    const list = agents.load(signal); const card = agents.autonomy.load(signal).catch(() => {});
    try { await Promise.all([list, connectors.access() ? connectors.loadApprovals(signal).catch(() => {}) : null]); } finally { await card; }
  }, 'live', !!project && workspace.isHuman());
  // Each read of this card downloads every shared file, so it has no interval: it is read when the screen
  // opens, for each newly selected project, and when the screen is pulled down.
  const memoryKey = `agents-memory:${project?.id ?? ''}`;
  useLoad(memoryKey, signal => agents.memory.load(signal), 'none', !!project && workspace.isHuman(), true);
  const items = useStore(agents.agents.state).items;
  if (!project) return <NoProject />;
  return (
    <Screen loadKey="agents" pullKeys={[memoryKey]}>
      <OwnerOnly need="human">
        <AutonomyCard />
        <MemoryCard />
        <PendingToolApprovals />
        <Text variant="title">Open questions</Text>
        <PagedList list={agents.questions} keyOf={item => `${item.run_id}:${item.question_id}`} empty={{ title: 'No agent is waiting for an answer.', text: 'Questions from hosted agents appear here.' }} render={item => <Question item={item} />} />
        <Text variant="title">Agents</Text>
        <PagedList list={agents.agents} keyOf={item => item.agent} empty={{ title: 'No hosted agents in this project.', text: 'Agents appear here once their host reports to the control plane.' }} render={item => (
          <Card label={`Open agent ${item.agent}`} urgent={agentWaits(item).length > 0} onPress={() => nav.push({ name: 'agent', agent: item.agent })}>
            <Text variant="heading">{item.agent}</Text>
            <AgentStatus agent={item} listed={items.indexOf(item) < LEVELS_READ} />
            <Text variant="muted">{`Last run: ${lastRunText(item)}`}</Text>
            {agentHarnessCode(item) ? <Text variant="muted">{`Cut short: ${harnessText(agentHarnessCode(item))}`}</Text> : null}
            <Text variant="muted">{`Last report: ${shown(item.reported_at)}`}</Text>
          </Card>
        )} />
      </OwnerOnly>
    </Screen>
  );
}

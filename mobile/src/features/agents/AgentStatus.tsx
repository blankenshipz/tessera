import type { HostedAgent } from '../../api/types';
import { useStore } from '../../core/store';
import { useApp } from '../../ui/AppContext';
import { Tag } from '../../ui/Tag';
import { Text } from '../../ui/Text';
import { levelLine } from '../inbox/model';
import { agentTag, agentWaits, reportWarning, waitText } from './model';

/** What an owner needs first: the state, the involvement level, and why the agent does not go on. `listed` is false
 * for an agent whose level the list does not read. */
export function AgentStatus({ agent, listed = true }: { agent: HostedAgent; listed?: boolean }) {
  const { agents } = useApp(); const levels = useStore(agents.levels); const old = reportWarning(agent);
  return (
    <>
      <Tag value={agentTag(agent)} />
      <Text>{`Involvement: ${listed || levels.has(agent.agent) ? levelLine(levels.get(agent.agent)) : 'open the agent to read it'}`}</Text>
      {old ? <Text>{old}</Text> : null}
      {agentWaits(agent).map(wait => <Text key={wait.key}>{`${wait.title}. ${waitText(wait)} ${wait.next}`}</Text>)}
    </>
  );
}

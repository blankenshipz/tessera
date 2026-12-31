import type { HostedAgent } from '../../api/types';
import { useApp } from '../../ui/AppContext';
import { Card } from '../../ui/Card';
import { EmptyState } from '../../ui/EmptyState';
import { RecordView } from '../../ui/PagedList';
import { RecordFields } from '../../ui/RecordFields';
import { Tag } from '../../ui/Tag';
import { Text } from '../../ui/Text';
import { agentAccess, agentPrincipal, grantRows, upstream } from './model';

/** Which connectors an agent can reach now, from the project's grants and their connections. */
export function AgentConnectorAccess({ agent }: { agent: HostedAgent }) {
  const { connectors } = useApp(); const principal = agentPrincipal(agent);
  if (!connectors.access()) return null;
  return <>
    <Text variant="title">Connector access</Text>
    {principal === null ? <EmptyState text="No principal is recorded for this agent, so its grants cannot be matched." /> : <>
      <Text variant="muted">{`Active grants to ${upstream(principal)}. Agents on the same host can share this principal.`}</Text>
      <RecordView store={connectors.agent} render={value => { const rows = agentAccess(principal, value, connectors.now()); return <>
        {rows.map(({ grant, connector, badge, status }) => (
          <Card key={grant.grant_id}><Text variant="heading">{connector}</Text><Tag value={badge} /><Text>{status}</Text><RecordFields rows={grantRows(grant)} /></Card>
        ))}
        {rows.length ? null : <EmptyState text="No active grant returned to you names this agent." />}
        {value.complete ? null : <Text variant="muted">More grants or connections exist than were read.</Text>}
      </>; }} />
    </>}
  </>;
}

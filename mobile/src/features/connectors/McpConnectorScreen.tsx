import { useStore } from '../../core/store';
import { useApp } from '../../ui/AppContext';
import { Button } from '../../ui/Button';
import { Card } from '../../ui/Card';
import { EmptyState } from '../../ui/EmptyState';
import { NoProject } from '../../ui/NoProject';
import { RecordView } from '../../ui/PagedList';
import { RecordFields } from '../../ui/RecordFields';
import { Screen, useLoad, useProject } from '../../ui/Screen';
import { Tag } from '../../ui/Tag';
import { Text } from '../../ui/Text';
import { ConnectionCard, GrantCard, McpPersonOnly } from './ConnectorParts';
import { OWNER_NEEDED } from './controller';
import { callRows, connectorRows, egressText, principalBadge, snapshotRows, toolRows, toolTag, upstream } from './model';

export function McpConnectorScreen({ connectorId }: { connectorId: string }) {
  const { connectors } = useApp(); const project = useProject(); const access = connectors.access(); const key = `mcpConnector:${connectorId}`;
  useLoad(key, signal => connectors.open(connectorId, signal), 'none', !!project && !!access);
  const linked = useStore(connectors.connections).value;
  if (!project) return <NoProject />;
  const own = linked?.items.filter(item => item.connector_id === connectorId) ?? [];
  const connection = (id: string | undefined) => own.find(item => item.connection_id === id);
  return (
    <Screen loadKey={key}>
      <McpPersonOnly>
        {access === 'owner' ? <>
          <RecordView store={connectors.detail} render={item => { const hosts = egressText(item); const tools = item.tools ?? []; return <>
            <Text variant="title">{upstream(item.display_name)}</Text>
            <RecordFields rows={connectorRows(item)} />
            <Text variant="title">Allowed hosts</Text>
            {hosts.length ? hosts.map((host, index) => <Text key={index} variant="mono" selectable>{host}</Text>) : <EmptyState text="No allowed host is recorded." />}
            <Text variant="title">Tools</Text>
            {tools.map((tool, index) => (
              <Card key={index}><Text variant="heading">{upstream(tool.exposed_name ?? tool.upstream_name)}</Text><Tag value={toolTag(tool)} />
                <Text variant="muted">Description from the server, not verified</Text><Text selectable>{upstream(tool.description)}</Text>
                <RecordFields rows={toolRows(tool)} /></Card>
            ))}
            {tools.length ? null : <EmptyState text="No tools are recorded." />}
          </>; }} />
          <Text variant="title">Snapshot history</Text>
          <RecordView store={connectors.snapshots} render={({ items }) => (items.length ? [...items].sort((left, right) => (right.seq ?? 0) - (left.seq ?? 0)).map(item => (
            <Card key={item.snapshot_id}><Text variant="heading">{`Snapshot ${upstream(item.seq)}`}</Text><Tag value={upstream(item.status)} /><RecordFields rows={snapshotRows(item)} />
              {item.status === 'pending_review' ? <Text variant="muted">Review this change from the desktop app or the owner CLI.</Text> : null}</Card>
          )) : <EmptyState text="No snapshot has been captured." />)} />
        </> : <EmptyState text={`${OWNER_NEEDED} Tools, snapshots and calls are not requested for you.`} />}
        <Text variant="title">Connections</Text>
        <RecordView store={connectors.connections} render={({ complete }) => <>
          {own.map(item => <ConnectionCard key={item.connection_id} item={item} />)}
          {own.length ? null : <EmptyState text="No account is connected." />}
          {complete ? null : <Text variant="muted">More connections exist than were read.</Text>}
        </>} />
        <Text variant="title">Grants in this project</Text>
        <RecordView store={connectors.grants} render={({ items, complete }) => {
          const granted = items.filter(item => item.connector_id === connectorId || connection(item.connection_id));
          return <>
            {granted.map(item => <GrantCard key={item.grant_id} item={item} badge={principalBadge(connection(item.connection_id))} />)}
            {granted.length ? null : <EmptyState text="No agent has an active grant for this connector here." />}
            {complete ? null : <Text variant="muted">More grants exist than were read.</Text>}
          </>;
        }} />
        {access === 'owner' ? <>
          <Text variant="title">Recent calls</Text>
          <RecordView store={connectors.calls} render={({ items, next }) => <>
            {items.map(item => <Card key={item.call_id}><Text variant="heading">{upstream(item.tool_name)}</Text><Tag value={upstream(item.outcome)} /><RecordFields rows={callRows(item)} /></Card>)}
            {items.length ? null : <EmptyState text="No call or refusal is recorded." />}
            {next === null ? null : <Button title="More calls" onPress={() => connectors.loadCalls(connectorId, true)} />}
          </>} />
        </> : null}
      </McpPersonOnly>
    </Screen>
  );
}

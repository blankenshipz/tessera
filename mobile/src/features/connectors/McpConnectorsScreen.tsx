import { useStore } from '../../core/store';
import { useNav } from '../../navigation/useNav';
import { useApp } from '../../ui/AppContext';
import { Banner } from '../../ui/Banner';
import { Button } from '../../ui/Button';
import { Card } from '../../ui/Card';
import { EmptyState } from '../../ui/EmptyState';
import { RecordView } from '../../ui/PagedList';
import { Screen, useLoad } from '../../ui/Screen';
import { Tag } from '../../ui/Tag';
import { Text } from '../../ui/Text';
import { ConnectionCard, McpPersonOnly } from './ConnectorParts';
import { OWNER_NEEDED } from './controller';
import { handshakeText, upstream } from './model';

export const DECIDE_ON_DESKTOP = 'Register, admit, review, connect and grant from the desktop app or the owner CLI. Here you can revoke access.';

export function McpConnectorsScreen() {
  const { connectors } = useApp(); const nav = useNav(); const access = connectors.access(); const known = useStore(connectors.directory).value;
  useLoad('mcpConnectors', signal => connectors.load(signal), 'none', !!access);
  return (
    <Screen loadKey="mcpConnectors">
      <McpPersonOnly>
        <Banner title="No new access from this app" lines={[DECIDE_ON_DESKTOP]} />
        <Text variant="title">Connectors</Text>
        {access === 'owner' ? <RecordView store={connectors.directory} render={items => (items.length ? items.map(item => (
          <Card key={item.connector_id} label={`Open connector ${upstream(item.display_name)}`} onPress={() => nav.push({ name: 'mcpConnector', connectorId: item.connector_id })}>
            <Text variant="heading">{upstream(item.display_name)}</Text>
            <Tag value={upstream(item.state)} />
            {item.state_reason ? <Text variant="muted">{upstream(item.state_reason)}</Text> : null}
            <Text variant="muted">{`Last handshake ${handshakeText(item)}`}</Text>
            <Text variant="muted">{`Last use ${upstream(item.last_used_at)}`}</Text>
          </Card>
        )) : <EmptyState text="No connector is registered." />)} /> : <EmptyState text={`${OWNER_NEEDED} Your connections are below.`} />}
        <Text variant="title">Connections</Text>
        <RecordView store={connectors.connections} render={({ items, complete }) => <>
          {items.map(item => { const id = item.connector_id; return (
            <ConnectionCard key={item.connection_id} item={item} connector={upstream(known?.find(entry => entry.connector_id === id)?.display_name ?? id)}>
              {id ? <Button title="Show grants" onPress={() => nav.push({ name: 'mcpConnector', connectorId: id })} /> : null}
            </ConnectionCard>
          ); })}
          {items.length ? null : <EmptyState text="No account is connected." />}
          {complete ? null : <Text variant="muted">More connections exist than are shown.</Text>}
        </>} />
      </McpPersonOnly>
    </Screen>
  );
}

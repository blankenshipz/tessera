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
import { connectionNeed, connectorNeed } from './hub';
import { HubCard } from './HubCard';
import { handshakeText, upstream } from './model';
import { PostureCard } from './PostureCard';

export const DECIDE_ON_DESKTOP = 'Register, admit, review, connect and grant from the desktop app or the owner CLI. Here you can revoke access.';

/** What the filter hides from a list. */
function Shown({ only, shown, total, what }: { only: boolean; shown: number; total: number; what: string }) {
  return only && total ? <Text variant="muted">{`Showing ${shown} of ${total} ${what}: only those that need attention. Choose Show everything to see the rest.`}</Text> : null;
}

export function McpConnectorsScreen() {
  const { connectors } = useApp(); const nav = useNav(); const access = connectors.access(); const known = useStore(connectors.directory).value;
  const { attentionOnly } = useStore(connectors.overview.state);
  // With an interval, so that a read which failed for now, also with a 408, is asked again.
  useLoad('mcpConnectors', signal => connectors.load(signal), 'live', !!access);
  const only = <T,>(items: T[], need: (item: T) => string | null) => (attentionOnly ? items.filter(item => need(item)) : items);
  return (
    <Screen loadKey="mcpConnectors">
      <McpPersonOnly>
        <Banner title="No new access from this app" lines={[DECIDE_ON_DESKTOP]} />
        <HubCard />
        <PostureCard />
        <Text variant="title">Connectors</Text>
        {access === 'owner' ? <RecordView store={connectors.directory} render={items => <>
          {only(items, connectorNeed).map(item => { const need = connectorNeed(item); return (
            <Card key={item.connector_id} urgent={!!need} label={`Open connector ${upstream(item.display_name)}`} onPress={() => nav.push({ name: 'mcpConnector', connectorId: item.connector_id })}>
              <Text variant="heading">{upstream(item.display_name)}</Text>
              <Tag value={upstream(item.state)} />
              {need ? <Text>{`Needs attention: ${need}.`}</Text> : null}
              {item.state_reason ? <Text variant="muted">{upstream(item.state_reason)}</Text> : null}
              <Text variant="muted">{`Last handshake ${handshakeText(item)}`}</Text>
              <Text variant="muted">{`Last use ${upstream(item.last_used_at)}`}</Text>
            </Card>
          ); })}
          {items.length ? null : <EmptyState text="No connector is registered." />}
          <Shown only={attentionOnly} shown={only(items, connectorNeed).length} total={items.length} what="connector(s)" />
        </>} /> : <EmptyState text={`${OWNER_NEEDED} Your connections are below.`} />}
        <Text variant="title">Connections</Text>
        <RecordView store={connectors.connections} render={({ items, complete }) => <>
          {only(items, connectionNeed).map(item => { const id = item.connector_id; const need = connectionNeed(item); return (
            <ConnectionCard key={item.connection_id} item={item} connector={upstream(known?.find(entry => entry.connector_id === id)?.display_name ?? id)}>
              {need ? <Text>{`Needs attention: ${need}.`}</Text> : null}
              {id ? <Button title="Show grants" onPress={() => nav.push({ name: 'mcpConnector', connectorId: id })} /> : null}
            </ConnectionCard>
          ); })}
          {items.length ? null : <EmptyState text="No account is connected." />}
          <Shown only={attentionOnly} shown={only(items, connectionNeed).length} total={items.length} what="connection(s)" />
          {complete ? null : <Text variant="muted">More connections exist than are shown.</Text>}
        </>} />
      </McpPersonOnly>
    </Screen>
  );
}

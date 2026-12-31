import type { ReactNode } from 'react';
import type { McpConnection, McpGrant } from '../../api/types';
import { useStore } from '../../core/store';
import { useNav } from '../../navigation/useNav';
import { useApp } from '../../ui/AppContext';
import { Button } from '../../ui/Button';
import { Card } from '../../ui/Card';
import { EmptyState } from '../../ui/EmptyState';
import { RecordView } from '../../ui/PagedList';
import { RecordFields } from '../../ui/RecordFields';
import { Tag } from '../../ui/Tag';
import { Text } from '../../ui/Text';
import { PERSON_NEEDED } from './controller';
import { connectionRows, grantRows, mcpAccess, principalBadge, upstream, waitingApprovals } from './model';

/** Nothing below is mounted, and so nothing is requested, for any other identity. */
export function McpPersonOnly({ children }: { children: ReactNode }) {
  const { status } = useStore(useApp().session.state);
  return mcpAccess(status) ? children : <EmptyState text={PERSON_NEEDED} />;
}

export function ConnectionCard({ item, connector, children }: { item: McpConnection; connector?: string; children?: ReactNode }) {
  const { connectors, workspace } = useApp();
  return (
    <Card>
      <Tag value={principalBadge(item)} />
      <Text variant="heading">{upstream(item.external_account_label)}</Text>
      <Text variant="muted">{`${connector ? `${connector} · ` : ''}${upstream(item.state)}`}</Text>
      <RecordFields rows={connectionRows(item)} />
      {children}
      {connectors.canRevokeConnection(item) ? <Button command title="Revoke connection" onPress={() => workspace.sheet.set(connectors.connectionRevocationForm(item))} /> : null}
    </Card>
  );
}
export function GrantCard({ item, badge }: { item: McpGrant; badge: string }) {
  const { connectors, workspace } = useApp();
  return (
    <Card>
      <Tag value={badge} />
      <RecordFields rows={grantRows(item)} />
      {connectors.canRevokeGrant(item) ? <Button command title="Revoke grant" onPress={() => workspace.sheet.set(connectors.grantRevocationForm(item))} /> : null}
    </Card>
  );
}

export function PendingToolApprovals() {
  const { connectors } = useApp(); const nav = useNav();
  if (!connectors.access()) return null;
  return <>
    <Text variant="title">Pending tool approvals</Text>
    <RecordView store={connectors.approvals} render={({ items, complete }) => {
      const waiting = waitingApprovals(items, connectors.now());
      return <>
        {waiting.map(item => (
          <Card key={item.approval_id} urgent label={`Review tool call ${upstream(item.exposed_name)} by ${upstream(item.agent_principal_id)}`}
            onPress={() => nav.openModal({ name: 'mcpToolApproval', approvalId: item.approval_id })}>
            <Text variant="heading">{upstream(item.exposed_name)}</Text>
            <Tag value={upstream(item.effect_class)} />
            <Text variant="muted">{`${upstream(item.connector_name ?? item.connector_id)} · ${principalBadge(item)}`}</Text>
            <Text variant="muted">{`Agent ${upstream(item.agent_principal_id)} · expires ${upstream(item.expires_at)}`}</Text>
          </Card>
        ))}
        {waiting.length ? null : <EmptyState text="No tool call is waiting for approval." />}
        {complete ? null : <Text variant="muted">More requests are waiting than are shown.</Text>}
      </>;
    }} />
  </>;
}

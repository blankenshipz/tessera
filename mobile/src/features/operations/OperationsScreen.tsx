import { isRecord, shown } from '../../core/format';
import { useNav } from '../../navigation/useNav';
import { useApp } from '../../ui/AppContext';
import { Card } from '../../ui/Card';
import { Disclosure } from '../../ui/Disclosure';
import { JsonTree } from '../../ui/JsonTree';
import { PagedList } from '../../ui/PagedList';
import { Screen, useLoad } from '../../ui/Screen';
import { Tag } from '../../ui/Tag';
import { Text } from '../../ui/Text';
import { workflowText } from './controller';

const field = (value: unknown, name: string) => (isRecord(value) ? value[name] : null);
export function OperationsScreen() {
  const { operations } = useApp(); const nav = useNav();
  useLoad('operations', async signal => { await Promise.all([operations.workflows.refresh(signal), operations.workers.refresh(signal)]); });
  return (
    <Screen loadKey="operations">
      <Text variant="title">Remote workflows</Text>
      <PagedList list={operations.workflows} keyOf={item => item.operation_id} empty={{ title: 'No remote workflows.', text: 'Remote work appears here once the control plane records it.' }} more="More workflows" render={item => (
        <Card urgent={item.reconciliation_required === true} label={`Open workflow ${item.operation_id}`} onPress={() => nav.push({ name: 'remoteWorkflow', operationId: item.operation_id })}>
          <Text variant="heading">{item.operation_id}</Text><Tag value={item.state} /><Text variant="muted">{workflowText(item)}</Text>
        </Card>
      )} />
      <Text variant="title">Workers</Text>
      <PagedList list={operations.workers} keyOf={item => item.id} empty={{ title: 'No enrolled workers.', text: 'Workers are enrolled on the control plane, not from this app.' }} more="More workers" render={item => (
        <Card><Text variant="heading">{`Worker ${item.id}`}</Text><Tag value={`lifecycle: ${shown(field(item.lifecycle, 'state'))}`} />
          <Text variant="muted">{`Freshness ${shown(field(item.freshness, 'status'))} · credential ${shown(field(item.lifecycle, 'credential_status'))} · build ${shown(field(item.approved_metadata, 'build_identifier'))}`}</Text>
          <Text variant="muted">Registration is not scheduling. Capabilities are not probed.</Text><Disclosure title="Worker record"><JsonTree value={item} /></Disclosure></Card>
      )} />
    </Screen>
  );
}

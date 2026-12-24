import type { Open } from '../../api/types';
import { useApp } from '../../ui/AppContext';
import { Card } from '../../ui/Card';
import { EmptyState } from '../../ui/EmptyState';
import { JsonTree } from '../../ui/JsonTree';
import { RecordView } from '../../ui/PagedList';
import { RecordFields } from '../../ui/RecordFields';
import { Screen, useLoad } from '../../ui/Screen';
import { Text } from '../../ui/Text';

function Group({ title, items }: { title: string; items: Open[] }) {
  return <Card><Text variant="heading">{title}</Text>{items.length ? items.map((item, index) => <Card key={index}><JsonTree value={item} /></Card>) : <EmptyState text="None recorded." />}</Card>;
}
export function AuthorityScreen() {
  const { campaigns } = useApp();
  useLoad('authority', signal => campaigns.loadAuthority(signal));
  return (
    <Screen loadKey="authority">
      <RecordView store={campaigns.authority} render={view => <>
        <RecordFields rows={[['As of', view.as_of], ['Approver healthy', view.approver_healthy === undefined ? null : view.approver_healthy ? 'yes' : 'no'], ['Boundary', view.boundary]]} />
        <Group title="May run without a person" items={view.may_run_unattended ?? []} />
        <Group title="Needs a person" items={view.requires_human ?? []} />
        <Group title="Delegations" items={view.delegations ?? []} />
      </>} />
    </Screen>
  );
}

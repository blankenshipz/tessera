import { cents, shown } from '../../core/format';
import { useNav } from '../../navigation/useNav';
import { Actions } from '../../ui/Actions';
import { useApp } from '../../ui/AppContext';
import { Button } from '../../ui/Button';
import { Card } from '../../ui/Card';
import { NoProject } from '../../ui/NoProject';
import { PagedList } from '../../ui/PagedList';
import { Screen, useLoad, useProject } from '../../ui/Screen';
import { Tag } from '../../ui/Tag';
import { Text } from '../../ui/Text';

export function CampaignsScreen() {
  const { campaigns } = useApp(); const nav = useNav(); const project = useProject();
  useLoad('campaigns', signal => campaigns.list.refresh(signal), 'live', !!project);
  if (!project) return <NoProject />;
  return (
    <Screen loadKey="campaigns">
      <Actions>
        <Button title="Approval delegations" onPress={() => nav.push({ name: 'delegations' })} />
        <Button title="Unattended authority" onPress={() => nav.push({ name: 'authority' })} />
      </Actions>
      <PagedList list={campaigns.list} keyOf={item => item.id} empty={{ title: 'No campaigns in this project.', text: 'Submitted campaigns appear here for review. This app does not submit them.' }} more="More campaigns" render={item => (
        <Card urgent={item.status === 'submitted'} label={`Open campaign ${item.id}, ${shown(item.status)}`} onPress={() => nav.push({ name: 'campaign', campaignId: item.id })}>
          <Text variant="heading">{item.id}</Text><Tag value={item.status} />
          <Text variant="muted">{`Cap ${cents(item.budget_cap_cents)} · held ${cents(item.held_cents)} · settled ${cents(item.settled_cents)}`}</Text>
          <Text variant="muted">{`Submitted ${shown(item.created_at)}`}</Text>
          {item.stop_reason ? <Text variant="muted">{`Stop reason: ${item.stop_reason}`}</Text> : null}
          {item.waiting ? <Text variant="muted">{`Waiting: ${shown(item.waiting)}`}</Text> : null}
        </Card>
      )} />
    </Screen>
  );
}

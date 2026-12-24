import { cents, shown } from '../../core/format';
import { useNav } from '../../navigation/useNav';
import { useApp } from '../../ui/AppContext';
import { Button } from '../../ui/Button';
import { Card } from '../../ui/Card';
import { EmptyState } from '../../ui/EmptyState';
import { RecordView } from '../../ui/PagedList';
import { RecordFields } from '../../ui/RecordFields';
import { Screen, useLoad } from '../../ui/Screen';

export function PendingCampaignsScreen({ delegationId }: { delegationId: string }) {
  const { campaigns } = useApp(); const nav = useNav(); const key = `pending:${delegationId}`;
  useLoad(key, signal => campaigns.loadPending(delegationId, false, signal));
  return (
    <Screen loadKey={key}>
      <RecordView store={campaigns.pending} render={view => <>
        <RecordFields rows={[['Delegation', view.delegationId], ['State', view.state]]} />
        {view.campaigns.map((item, index) => (
          <Card key={item.campaign_id ?? index}>
            <RecordFields rows={[['Campaign', item.campaign_id], ['Budget cap', cents(item.budget_cap_cents)], ['Submitted', item.submitted_at], ['Rerun', item.is_rerun ? 'yes' : 'no'], ['Route', shown(item.route)]]} />
            {item.campaign_id ? <Button title="Open campaign" onPress={() => nav.push({ name: 'campaign', campaignId: item.campaign_id! })} /> : null}
          </Card>
        ))}
        {view.campaigns.length ? null : <EmptyState title="No pending campaigns under this delegation." text="Campaigns that wait for approval under it appear here." />}
        {view.more ? <Button title="More campaigns" onPress={() => campaigns.loadPending(delegationId, true)} /> : null}
      </>} />
    </Screen>
  );
}

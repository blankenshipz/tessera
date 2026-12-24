import { cents } from '../../core/format';
import { useNav } from '../../navigation/useNav';
import { Actions } from '../../ui/Actions';
import { useApp } from '../../ui/AppContext';
import { Button } from '../../ui/Button';
import { DataTable } from '../../ui/DataTable';
import { RecordView } from '../../ui/PagedList';
import { RecordFields } from '../../ui/RecordFields';
import { Screen, useLoad } from '../../ui/Screen';
import { STAGE_HEADERS, stageRows } from '../campaigns/model';

export function CampaignRunScreen({ campaignId }: { campaignId: string }) {
  const { campaigns } = useApp(); const nav = useNav();
  useLoad(`run:${campaignId}`, signal => campaigns.open(campaignId, signal), 'live');
  return (
    <Screen loadKey={`run:${campaignId}`}>
      <RecordView store={campaigns.detail} render={item => <>
        <RecordFields rows={[['Campaign', campaignId], ['Status', item.status], ['Settled', cents(item.settled_cents)]]} />
        <DataTable caption="Stages" headers={STAGE_HEADERS} rows={stageRows(item)} />
        <DataTable caption="Attempts" headers={['Stage', 'Attempt', 'Status', 'Provider', 'Failure class', 'Settled']}
          rows={(item.attempts ?? []).map(attempt => [attempt.stage_key, attempt.attempt, attempt.status, attempt.provider_id, attempt.failure_class, cents(attempt.settled_cents)])} />
      </>} />
      <Actions>
        <Button title="Status and logs" onPress={() => nav.push({ name: 'campaignLogs', campaignId })} />
        <Button title="Outputs" onPress={() => nav.push({ name: 'campaignOutputs', campaignId })} />
      </Actions>
    </Screen>
  );
}

import { shown } from '../../core/format';
import { useApp } from '../../ui/AppContext';
import { Card } from '../../ui/Card';
import { DataTable } from '../../ui/DataTable';
import { EmptyState } from '../../ui/EmptyState';
import { RecordView } from '../../ui/PagedList';
import { RecordFields } from '../../ui/RecordFields';
import { Screen, useLoad } from '../../ui/Screen';
import { Tag } from '../../ui/Tag';
import { Text } from '../../ui/Text';
import { RAW_OUTPUT_BOUNDARY } from './controller';

export function CampaignLogsScreen({ campaignId }: { campaignId: string }) {
  const { runs } = useApp();
  useLoad(`logs:${campaignId}`, signal => runs.loadLogs(campaignId, signal));
  return (
    <Screen loadKey={`logs:${campaignId}`}>
      <Text variant="muted">{RAW_OUTPUT_BOUNDARY}</Text>
      <RecordView store={runs.logs} render={value => <>
        <DataTable caption="Stage status" headers={['Stage', 'Status', 'Updated']} rows={(value.stages ?? []).map(stage => [stage.stage_key, stage.status, stage.updated_at])} />
        {value.attempts?.length ? value.attempts.map((attempt, index) => (
          <Card key={index}>
            <Text variant="heading">{`${shown(attempt.stage_key)} · attempt ${shown(attempt.attempt)}`}</Text><Tag value={attempt.status} />
            <RecordFields rows={[['Exit code', attempt.exit_code], ['Failure class', attempt.failure_class], ['Failure detail', attempt.failure_detail]]} />
          </Card>
        )) : <EmptyState title="No attempts are recorded." text="Attempts appear here once a stage starts." />}
      </>} />
    </Screen>
  );
}

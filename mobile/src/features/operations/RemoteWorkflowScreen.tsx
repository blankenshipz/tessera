import { useNav } from '../../navigation/useNav';
import { Actions } from '../../ui/Actions';
import { useApp } from '../../ui/AppContext';
import { Button } from '../../ui/Button';
import { Disclosure } from '../../ui/Disclosure';
import { EmptyState } from '../../ui/EmptyState';
import { JsonTree } from '../../ui/JsonTree';
import { RecordView } from '../../ui/PagedList';
import { RecordFields } from '../../ui/RecordFields';
import { Screen, useLoad } from '../../ui/Screen';
import { Tag } from '../../ui/Tag';
import { Text } from '../../ui/Text';
import { canCancelRecovery, canRequestStop, workflowText } from './controller';

export function RemoteWorkflowScreen({ operationId }: { operationId: string }) {
  const { operations, workspace } = useApp(); const nav = useNav(); const key = `workflow:${operationId}`; const human = workspace.isHuman();
  useLoad(key, signal => operations.openWorkflow(operationId, signal));
  return (
    <Screen loadKey={key}>
      <RecordView store={operations.workflow} render={item => <>
        <Tag value={item.state} /><Text>{workflowText(item)}</Text>
        <RecordFields rows={[['Operation', operationId], ['Desired state', item.operation_desired_state], ['Grant', item.grant_id], ['Task', item.task_id], ['Lease', item.lease_id], ['Worker', item.worker_principal_id],
          ['Epoch', item.epoch], ['Last heartbeat', item.last_heartbeat_at], ['Last checkpoint', item.last_checkpoint_sequence], ['Last observed', item.last_observed_at],
          ['Last observed state', item.last_observed_state], ['Reconciliation required', item.reconciliation_required ? 'yes' : 'no'],
          ['Termination confirmed', item.reconciliation?.termination_confirmed ? 'yes, by operational evidence only' : 'no'], ['Experiment', item.experiment_id], ['Attempt', item.experiment_attempt_id]]} />
        <Actions>
          {human && item.grant_id && canRequestStop(item) ? <Button command title="Request stop" onPress={() => workspace.sheet.set(operations.stopForm(item))} /> : null}
          {item.grant_id ? <Button title="Open grant" onPress={() => nav.push({ name: 'grant', grantId: item.grant_id! })} /> : null}
          {item.grant_id ? <Button title="Read recovery record" onPress={() => operations.loadRecovery(item)} /> : null}
        </Actions>
        <RecordView onDemand store={operations.recovery} render={({ record }) => (record ? <>
          <RecordFields rows={[['Recovery state', record.state], ['Recovery revision', record.revision], ['Grant revision', record.grant_revision]]} />
          {human && canCancelRecovery(record) ? <Button command title="Review recovery cancellation" onPress={() => workspace.sheet.set(operations.recoveryForm(item, record))} /> : null}
        </> : <EmptyState text="No recovery record exists for this operation." />)} />
        <Disclosure title="Complete workflow record"><JsonTree value={item} /></Disclosure>
      </>} />
    </Screen>
  );
}

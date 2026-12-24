import { cents, shown } from '../../core/format';
import { useStore } from '../../core/store';
import { Actions } from '../../ui/Actions';
import { useApp } from '../../ui/AppContext';
import { Banner } from '../../ui/Banner';
import { Button } from '../../ui/Button';
import { Card } from '../../ui/Card';
import { EmptyState } from '../../ui/EmptyState';
import { JsonTree } from '../../ui/JsonTree';
import { LoadStatus, useTrackedLoad } from '../../ui/LoadStatus';
import { RecordView } from '../../ui/PagedList';
import { RecordFields } from '../../ui/RecordFields';
import { Screen } from '../../ui/Screen';
import { Tag } from '../../ui/Tag';
import { Text } from '../../ui/Text';
import { planTermLines, remoteChoices, visibleText } from './model';

export function PlanScreen({ taskId }: { taskId: string }) {
  const { plans, conversation, workspace } = useApp(); const { value, loading, error } = useStore(plans.plan); const key = `plan:${taskId}`;
  const load = useTrackedLoad(key, signal => plans.openPlan(taskId, signal));
  return (
    <Screen loadKey={key}>
      {loading || error || (value && !load.error) ? null : <LoadStatus state={load} />}
      <RecordView store={plans.plan} render={view => { const { lines, blocked } = planTermLines(view.plan); return <>
        <Text variant="title">{visibleText(shown(view.plan.title))}</Text><Tag value={view.task.status} />
        <Text>{visibleText(shown(view.plan.purpose))}</Text>
        <RecordFields rows={[['Plan digest', view.plan.plan_digest], ['Plan revision', view.plan.revision], ['Task revision', view.task.revision], ...lines]} />
        {blocked === null ? null : <Banner title={blocked} />}
        <Text variant="muted">Approving a plan does not run an experiment, issue a grant or spend funds.</Text>
        <Actions>
          {view.task.status === 'draft' && workspace.isHuman() ? <Button primary command title="Review approval" disabled={blocked !== null} onPress={() => workspace.sheet.set(plans.approveForm(view))} /> : null}
          <Button command title="Revise proposal" onPress={() => workspace.sheet.set(plans.reviseForm(view))} />
          <Button title="Toggle coordinator context" onPress={() => { conversation.toggleContext({ kind: 'task', record_id: taskId, expected_revision: view.task.revision ?? 0 });
            workspace.say(`Coordinator context: ${conversation.context.get().length} record(s) selected.`); }} />
        </Actions>
        <Button title="Revision history" onPress={() => plans.loadRevisions(taskId)} />
        <RecordView onDemand store={plans.revisions} render={value => <JsonTree value={value} />} />
        <Button title="Autonomy sessions" onPress={() => plans.loadAutonomy(taskId)} />
        <RecordView onDemand store={plans.autonomy} render={({ sessions }) => (sessions.length ? <>{sessions.map((item, index) => <Card key={index}><JsonTree value={item} /></Card>)}</> : <EmptyState text="No autonomy sessions." />)} />
        <Button title="Remote executions" onPress={() => plans.loadRemote(taskId)} />
        <RecordView onDemand store={plans.remote} render={({ routes }) => (routes.length ? <>{routes.map(route => (
          <Card key={route.id}>
            <RecordFields rows={[['Route', route.id], ['State', route.state], ['Desired', route.desired], ['Cancellation', route.cancellation], ['Provider status', route.provider_status],
              ['Go / no-go', route.go_no_go], ['Cost', cents(route.cost_cents)], ['Target', route.proposal?.selection?.target], ['Proposal digest', route.proposal_digest]]} />
            <Text variant="muted">Live provider activation is blocked for this route.</Text>
            {workspace.isHuman() ? <Actions>{remoteChoices(route).map(({ choice, label }) => <Button key={choice} command title={label} onPress={() => workspace.sheet.set(plans.remoteForm(taskId, route, choice, label))} />)}</Actions> : null}
          </Card>
        ))}</> : <EmptyState text="No remote execution proposals." />)} />
      </>; }} />
    </Screen>
  );
}

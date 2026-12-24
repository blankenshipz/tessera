import type { ReactNode } from 'react';
import type { Ledger } from '../../api/types';
import { list, shown } from '../../core/format';
import { Actions } from '../../ui/Actions';
import { useApp } from '../../ui/AppContext';
import { Button } from '../../ui/Button';
import { Card } from '../../ui/Card';
import { Disclosure } from '../../ui/Disclosure';
import { JsonText } from '../../ui/JsonTree';
import { RecordView } from '../../ui/PagedList';
import { RecordFields } from '../../ui/RecordFields';
import { Screen, useLoad } from '../../ui/Screen';
import { Tag } from '../../ui/Tag';
import { Text } from '../../ui/Text';

const NOT_VALIDITY = 'Records only; they do not establish scientific success. Scientific validity: not assessed.';
const UNRESOLVED = ['unknown', 'restart_pending'];

function Section({ title, items, render }: { title: string; items: Ledger[]; render: (item: Ledger) => ReactNode }) {
  return <><Text variant="title">{`${title} (${items.length})`}</Text>{items.length ? items.map(item => <Card key={item.id}>{render(item)}</Card>) : <Text variant="muted">None recorded.</Text>}</>;
}
function Design({ design }: { design: Ledger }) {
  return <Card>
    <RecordFields rows={[['Design revision', design.revision], ['Goal', design.goal], ['Success criterion', design.success_criterion], ['Protocol', design.protocol]]} />
    {design.variants.map((variant: Ledger) => <Disclosure key={variant.id} title={`${variant.kind}: ${variant.name}`}>
      <RecordFields rows={[['Variant', variant.id], ['Method digest', variant.method_digest], ['Input digest', variant.input_digest], ['Execution task', variant.execution_task_id], ['Immutable plan', variant.execution_plan_digest]]} />
      <JsonText value={variant.metadata} />
    </Disclosure>)}
  </Card>;
}
function Evidence({ ledger, attemptId }: { ledger: Ledger; attemptId: string }) {
  const links = ledger.artifact_links.filter((link: Ledger) => link.attempt_id === attemptId).map((link: Ledger) => link.artifact_id);
  const measurements = ledger.measurements.filter((item: Ledger) => item.attempt_id === attemptId);
  return <>
    <Text variant="muted">{`Linked artifacts: ${list(links)}`}</Text>
    <Text variant="muted">{`Linked measurements: ${list(measurements.map((item: Ledger) => `${item.name}: ${shown(item.value)}`))}`}</Text>
  </>;
}

export function ExperimentScreen({ experimentId }: { experimentId: string }) {
  const { experiments, conversation, workspace } = useApp(); const key = `experiment:${experimentId}`;
  useLoad(key, signal => experiments.open(experimentId, signal));
  const sheet = workspace.sheet.set;
  return (
    <Screen loadKey={key}>
      <RecordView store={experiments.ledger} render={ledger => {
        const { experiment } = ledger; const current = experiment.current_design_revision;
        const history = ledger.designs.filter((design: Ledger) => design.revision !== current);
        return <>
          <Text variant="title">{experiment.goal}</Text>
          <Design design={experiment.design} />
          <Actions>
            <Button command title="Revise design" onPress={() => sheet(experiments.reviseForm(ledger))} />
            <Button command title="Author conclusion" onPress={() => sheet(experiments.conclusionForm(ledger, null))} />
            <Button title="Export experiment" onPress={() => experiments.exportExperiment(experimentId)} />
            <Button title="Toggle coordinator context" onPress={() => { conversation.toggleContext({ kind: 'experiment', record_id: experimentId, expected_revision: current });
              workspace.say(`Coordinator context: ${conversation.context.get().length} record(s) selected.`); }} />
          </Actions>
          <Section title="Current variants" items={experiment.design.variants} render={variant => <>
            <Text variant="heading">{`${variant.kind}: ${variant.name}`}</Text>
            {variant.execution_task_id && variant.execution_plan_digest
              ? <Button command title="Admit execution attempt" onPress={() => sheet(experiments.admissionForm(ledger, variant))} />
              : <Text variant="muted">No approved execution task is bound to this variant.</Text>}
          </>} />
          <Section title="Recorded attempts" items={ledger.attempts} render={attempt => <>
            <Text variant="heading">{`Attempt ${attempt.id}`}</Text><Tag value={`recorded outcome: ${attempt.outcome}`} />
            <RecordFields rows={[['Variant', attempt.variant_id], ['Design revision', attempt.design_revision], ['Provenance', attempt.provenance_kind],
              ...(attempt.provenance_kind === 'human_reported_observation' ? [['Human-reported observation', attempt.human_observation]] as [string, unknown][] : [
                ['Operation', attempt.operation_id], ['Desired state', attempt.operation_desired_state], ['Observed state', attempt.operation_observed_state], ['Package digest', attempt.package_digest],
                ['Termination', attempt.termination_status === 'confirmed' ? 'confirmed by an attributed operational observation' : `${attempt.termination_status} — unresolved; exposure remains visible`]] as [string, unknown][]),
              ['Reason', attempt.reason]]} />
            <Evidence ledger={ledger} attemptId={attempt.id} /><Text variant="muted">{NOT_VALIDITY}</Text>
          </>} />
          <Section title="Admitted execution attempts" items={ledger.admitted_attempts} render={attempt => {
            const state = attempt.operational_state ?? attempt.state;
            return <>
              <Text variant="heading">{`Admitted attempt ${attempt.id}`}</Text><Tag value={`operational state: ${state}`} />
              <RecordFields rows={[['Variant', attempt.variant_id], ['Design revision', attempt.design_revision], ['Revision', attempt.revision], ['Grant', attempt.grant_id], ['Task', attempt.task_id],
                ['Plan digest', attempt.plan_digest], ['Operation', attempt.operation_id ?? 'no package or external operation has been recorded'], ['Package digest', attempt.package_digest],
                ['Latest observation', attempt.operational_observed_state], ['Termination', attempt.operational_termination_confirmed === true ? 'confirmed (operational evidence only)' : 'unconfirmed'],
                ['Human-recorded outcome', attempt.outcome], ['Reason', attempt.reason]]} />
              {state === 'interrupted' ? <Text variant="muted">Interrupted is a control operational label, not proof of workload failure.</Text> : null}
              {UNRESOLVED.includes(state) ? <Text variant="muted">{`State ${state} is unresolved; external execution and exposure remain visible.`}</Text> : null}
              <Actions>
                {attempt.outcome === null ? <Button command title="Record human outcome" onPress={() => sheet(experiments.outcomeForm(ledger, attempt))} /> : null}
                {attempt.outcome === null && attempt.operation_id !== null && attempt.package_digest !== null
                  ? <Button command title="Review Kubernetes dispatch" onPress={() => sheet(experiments.dispatchForm(ledger, attempt))} /> : null}
                <Button command title="Record measurement" onPress={() => sheet(experiments.measurementForm(ledger, attempt))} />
                <Button command title="Link retained artifact evidence" onPress={() => sheet(experiments.artifactLinkForm(ledger, attempt))} />
              </Actions>
              <Disclosure title={`State history (${attempt.state_history.length})`}>
                {attempt.state_history.map((entry: Ledger) => <Text key={entry.sequence} variant="muted">{`#${entry.sequence}: ${entry.state} · observed ${shown(entry.observed_state)} · actor ${entry.actor_principal_id}${entry.reason ? ` · reason: ${entry.reason}` : ''}`}</Text>)}
              </Disclosure>
              <Evidence ledger={ledger} attemptId={attempt.id} /><Text variant="muted">{NOT_VALIDITY}</Text>
            </>;
          }} />
          <Section title="Linked artifact records" items={ledger.artifacts} render={artifact => <>
            <RecordFields rows={[['Artifact', artifact.id], ['Path', artifact.relative_path], ['Digest', artifact.sha256], ['Quarantine status', artifact.status], ['Classification', artifact.classification],
              ['Retention state', artifact.retention_state], ['Custody state', artifact.custody_state]]} />
            <Text variant="muted">Listing this record does not release custody.</Text>
          </>} />
          <Section title="Measurements" items={ledger.measurements} render={item => <>
            <Text variant="heading">{item.name}</Text><RecordFields rows={[['Measurement', item.id], ['Attempt', item.attempt_id], ['Artifact', item.artifact_id]]} />
            <Disclosure title="Recorded value"><JsonText value={item.value} /></Disclosure>
          </>} />
          <Section title="Human conclusions" items={ledger.conclusions} render={item => <>
            <Text variant="heading">{`${item.status === 'reviewed' ? 'Reviewed human conclusion' : 'Draft conclusion'} ${item.id}`}</Text>
            <Text>{item.statement}</Text>
            <RecordFields rows={[['Design snapshot', item.design_snapshot === null ? 'unknown (not bound to a design revision)' : `revision ${item.design_revision}`],
              ['Evidence', item.evidence.map((entry: Ledger) => `${entry.attempt_id} · ${entry.artifact_id ? `artifact ${entry.artifact_id}` : `measurement ${entry.measurement_id}`}`).join('\n')]]} />
            {item.lineage.map((entry: Ledger) => <Text key={entry.id} variant="muted">{`Lineage revision ${entry.lineage_revision}: ${entry.relation} · ${entry.reason} · ${entry.actor_principal_id} · ${entry.created_at}`}</Text>)}
            <Text variant="muted">Human review records an interpretation; it does not establish scientific success.</Text>
            <Actions>
              {item.status === 'draft' ? <><Button command title="Revise draft conclusion" onPress={() => sheet(experiments.conclusionForm(ledger, item))} />
                <Button command title="Review conclusion" onPress={() => sheet(experiments.reviewForm(ledger, item))} /></> : null}
              {item.status === 'reviewed' && !item.lineage.length ? <Button command title="Amend reviewed conclusion" onPress={() => sheet(experiments.amendmentForm(ledger, item))} /> : null}
            </Actions>
          </>} />
          <Disclosure title={`Historical design revisions (${history.length})`}>{history.map((design: Ledger) => <Design key={design.revision} design={design} />)}</Disclosure>
          <RecordFields rows={[['Experiment', experiment.id], ['Completeness', ledger.completeness]]} />
        </>;
      }} />
    </Screen>
  );
}

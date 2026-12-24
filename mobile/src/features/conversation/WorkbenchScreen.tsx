import { useState } from 'react';
import { list, shown } from '../../core/format';
import { useStore } from '../../core/store';
import { useApp } from '../../ui/AppContext';
import { Button } from '../../ui/Button';
import { Card } from '../../ui/Card';
import { Disclosure } from '../../ui/Disclosure';
import { EmptyState } from '../../ui/EmptyState';
import { Choices, Input } from '../../ui/Field';
import { JsonTree } from '../../ui/JsonTree';
import { RecordView } from '../../ui/PagedList';
import { RecordFields } from '../../ui/RecordFields';
import { Screen, useLoad } from '../../ui/Screen';
import { Tag } from '../../ui/Tag';
import { Text } from '../../ui/Text';
import { consumerAvailable, COORDINATOR_MODES, eventLabel, type CoordinatorMode, type WorkbenchEntry } from './model';

function Entry({ entry }: { entry: WorkbenchEntry }) {
  const { conversation, workspace } = useApp(); const { kind, record, at } = entry;
  if (kind === 'message') return <Card><Text variant="muted">{`${record.sender_kind} · ${shown(at)}`}</Text><Text selectable>{shown(record.body)}</Text></Card>;
  if (kind === 'event') return <Card><Text>{eventLabel(record)}</Text><Text variant="muted">{shown(at)}</Text></Card>;
  if (kind === 'turn') return <Card><Tag value={`explain status: ${shown(record.state)}`} /><Text selectable>{shown(record.answer?.body ?? 'No answer yet.')}</Text>
    <Disclosure title="Turn record"><JsonTree value={record} /></Disclosure></Card>;
  return (
    <Card>
      <Tag value="human review needed" /><Text selectable>{shown(record.body)}</Text><Text variant="muted">{`Recap: ${shown(record.recap)}`}</Text>
      <Text variant="muted">{`Status: ${list(record.status)} · ${shown(at)}`}</Text>
      <Text variant="muted">This proposal has no authority and does not authorize execution.</Text>
      {record.design ? <><Disclosure title="Candidate design"><JsonTree value={record.design} /></Disclosure>
        {record.registration
          ? <Text variant="muted">{`Registered design revision ${record.registration.design_revision} for experiment ${record.registration.experiment_id}. Execution remains unauthorized.`}</Text>
          : workspace.isHuman() && record.context_digest ? <Button command title="Review design registration" onPress={() => workspace.sheet.set(conversation.registerForm(record))} /> : null}</> : null}
      <Disclosure title="Proposal record"><JsonTree value={record} /></Disclosure>
    </Card>
  );
}
export function WorkbenchScreen() {
  const { conversation, workspace } = useApp(); const context = useStore(conversation.context); const { value } = useStore(conversation.workbench);
  const [mode, setMode] = useState<CoordinatorMode>('Discuss'); const [prompt, setPrompt] = useState('');
  useLoad('workbench', signal => conversation.loadWorkbench(false, signal));
  const available = consumerAvailable(value?.consumer ?? null);
  const send = async () => { if (await conversation.requestTurn(mode, prompt)) setPrompt(''); };
  return (
    <Screen loadKey="workbench">
      <RecordView store={conversation.workbench} render={view => <>
        <Card><Text variant="heading">{available ? 'Coordinator available' : 'Coordinator unavailable'}</Text>
          <RecordFields rows={[['Availability', view.consumer.availability], ['Health', view.consumer.health], ['Freshness', view.consumer.freshness], ['Credential', view.consumer.credential_status], ['Conversation revision', view.revision]]} />
          <Text variant="muted">The coordinator is provider-disabled. It cannot approve, grant, dispatch, or execute work.</Text></Card>
        {view.entries.length ? view.entries.map(entry => <Entry key={entry.id} entry={entry} />) : <EmptyState title="No coordinator activity yet." text="Requested turns and proposals appear here." />}
        {view.more ? <Button title="More activity" onPress={() => conversation.loadWorkbench(true)} /> : null}
      </>} />
      <Choices label="Mode" options={COORDINATOR_MODES.map(item => ({ value: item, label: item }))} chosen={[mode]} onToggle={item => setMode(item as CoordinatorMode)} />
      <Text variant="label">{`Selected context (${context.length} of 16)`}</Text>
      {context.length ? context.map(item => <Button key={`${item.kind}:${item.record_id}`} title={`Remove ${item.kind} ${item.record_id} · revision ${item.expected_revision}`} onPress={() => conversation.toggleContext(item)} />)
        : <EmptyState title="No context selected." text="Open an experiment or a plan and choose “Toggle coordinator context”." />}
      <Input multiline label="Request" value={prompt} onChange={setPrompt} maxLength={7900} />
      <Button primary command title="Request turn" disabled={!available || !prompt.trim() || !workspace.isHuman()} onPress={send} />
    </Screen>
  );
}

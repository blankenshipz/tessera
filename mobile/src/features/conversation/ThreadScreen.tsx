import { useState } from 'react';
import type { Delivery } from '../../api/types';
import { isRevision, shown } from '../../core/format';
import { useStore } from '../../core/store';
import { useApp } from '../../ui/AppContext';
import { Button } from '../../ui/Button';
import { Card } from '../../ui/Card';
import { Disclosure } from '../../ui/Disclosure';
import { Choices, Input } from '../../ui/Field';
import { LoadStatus, useTrackedLoad } from '../../ui/LoadStatus';
import { PagedList, RecordView } from '../../ui/PagedList';
import { RecordFields } from '../../ui/RecordFields';
import { Screen } from '../../ui/Screen';
import { Text } from '../../ui/Text';
import { deliveryLabel, INTENTS } from './model';

function DeliveryView({ delivery }: { delivery: Delivery }) {
  const { conversation, workspace } = useApp();
  return <>
    <Text variant="muted">{deliveryLabel(delivery.state)}</Text>
    <Text variant="muted">{`Delivery revision ${shown(delivery.revision)} · context digest ${shown(delivery.context_digest)}`}</Text>
    {delivery.error_code ? <Text variant="error">{`Delivery error: ${delivery.error_code}`}</Text> : null}
    {['queued', 'delivered'].includes(delivery.state ?? '') && isRevision(delivery.revision) && workspace.isHuman() ? <Button command title="Cancel queued context" onPress={() => conversation.cancelDelivery(delivery)} /> : null}
  </>;
}
export function ThreadScreen({ threadId }: { threadId: string }) {
  const { conversation, workspace } = useApp(); const thread = useStore(conversation.activeThread); const messages = useStore(conversation.messages.state);
  const [intent, setIntent] = useState('question'); const [text, setText] = useState(''); const [bindingId, setBinding] = useState('');
  const key = `thread:${threadId}`;
  const load = useTrackedLoad(key, signal => conversation.openThread(threadId, signal));
  const send = async () => { if (await conversation.send(intent, text)) setText(''); };
  return (
    <Screen loadKey={key}>
      <Text variant="title">{shown(thread?.id === threadId ? thread.title : threadId)}</Text>
      {messages.loading || messages.error || (messages.loadedAt !== null && !load.error) ? null : <LoadStatus state={load} />}
      <PagedList list={conversation.messages} keyOf={(item, index) => item.id ?? String(index)} empty={{ title: 'No messages yet.', text: 'Write the first message below.' }} more="More messages" render={item => (
        <Card>
          <Text variant="muted">{`${shown(item.sender_kind ?? item.sender_principal_id)} · ${shown(item.intent)} · ${shown(item.created_at)}`}</Text>
          <Text selectable>{shown(item.body)}</Text>
          {item.delivery ? <DeliveryView delivery={item.delivery} /> : null}
        </Card>
      )} />
      <Choices label="Intent" options={INTENTS} chosen={[intent]} onToggle={setIntent} />
      <Input multiline label="Message" value={text} onChange={setText} maxLength={8000} help="Recorded in the conversation only. It is not sent to a harness." />
      <Button primary command title="Record message" disabled={!text.trim()} onPress={send} />
      <Disclosure title="Send context to a harness">
        <Text variant="muted">Context needs a current server-derived binding. It is not an answer, execution, or acceptance.</Text>
        <Input label="Harness binding ID" value={bindingId} onChange={setBinding} maxLength={128} />
        <Button title="Read binding" disabled={!bindingId.trim()} onPress={() => conversation.loadBinding(bindingId)} />
        <RecordView onDemand store={conversation.binding} render={binding => <>
          <RecordFields rows={[['Binding', binding.id], ['Admitted attempt', binding.admitted_attempt_id], ['Attempt revision', binding.attempt_revision], ['Adapter', binding.adapter_profile]]} />
          <Button command title="Write context message" onPress={() => workspace.sheet.set(conversation.harnessForm())} />
        </>} />
      </Disclosure>
    </Screen>
  );
}

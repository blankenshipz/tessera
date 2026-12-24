import { shown } from '../../core/format';
import { useNav } from '../../navigation/useNav';
import { Actions } from '../../ui/Actions';
import { useApp } from '../../ui/AppContext';
import { Button } from '../../ui/Button';
import { Card } from '../../ui/Card';
import { PagedList } from '../../ui/PagedList';
import { Screen, useLoad } from '../../ui/Screen';
import { Text } from '../../ui/Text';

export function ThreadsScreen() {
  const { conversation, workspace } = useApp(); const nav = useNav(); const open = (threadId: string) => nav.push({ name: 'thread', threadId });
  useLoad('threads', signal => conversation.threads.refresh(signal));
  return (
    <Screen loadKey="threads">
      <Actions>
        <Button title="Coordinator workbench" onPress={() => nav.push({ name: 'workbench' })} />
        <Button command title="New thread" onPress={() => workspace.sheet.set(conversation.threadForm(open))} />
      </Actions>
      <PagedList list={conversation.threads} keyOf={item => item.id} empty={{ title: 'No threads yet.', text: 'Choose “New thread” to start a recorded conversation.' }} more="More threads" render={item => (
        <Card label={`Open thread ${shown(item.title)}`} onPress={() => open(item.id)}><Text variant="heading">{shown(item.title)}</Text><Text variant="muted">{item.id}</Text></Card>
      )} />
    </Screen>
  );
}

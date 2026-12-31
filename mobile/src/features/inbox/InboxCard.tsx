import { useStore } from '../../core/store';
import { useNav } from '../../navigation/useNav';
import { useApp } from '../../ui/AppContext';
import { Card } from '../../ui/Card';
import { Tag } from '../../ui/Tag';
import { Text } from '../../ui/Text';
import { waitingText } from './model';

/** The way from a project into the inbox, with the number of items that wait. The screen that shows it loads the
 * count; without one, or at zero, there is no badge. */
export function InboxCard({ text }: { text: string }) {
  const app = useApp(); const nav = useNav(); useStore(app.session.state);
  const count = useStore(app.inbox.count); const waiting = app.workspace.isHuman() ? waitingText(count) : null;
  return (
    <Card label={`Inbox & involvement${waiting ? `: ${waiting}` : ''}`} onPress={() => nav.switchTab('inbox')}>
      <Text variant="heading">Inbox & involvement</Text>
      {waiting ? <Tag value={waiting} /> : null}
      <Text variant="muted">{text}</Text>
    </Card>
  );
}

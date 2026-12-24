import { shown } from '../../core/format';
import { useNav } from '../../navigation/useNav';
import { useApp } from '../../ui/AppContext';
import { Button } from '../../ui/Button';
import { Card } from '../../ui/Card';
import { PagedList } from '../../ui/PagedList';
import { Screen, useLoad } from '../../ui/Screen';
import { Tag } from '../../ui/Tag';
import { Text } from '../../ui/Text';

export function StudiesScreen() {
  const { ledger, workspace } = useApp(); const nav = useNav(); const open = (studyId: string) => nav.push({ name: 'study', studyId });
  useLoad('studies', signal => ledger.studies.refresh(signal));
  return (
    <Screen loadKey="studies">
      <Button command title="New study" onPress={() => workspace.sheet.set(ledger.createForm(open))} />
      <PagedList list={ledger.studies} keyOf={item => item.id} empty={{ title: 'No studies in this project.', text: 'A study groups sources, variants and findings. Start one with “New study”.' }} more="More studies" render={item => (
        <Card label={`Open study ${shown(item.purpose)}`} onPress={() => open(item.id)}>
          <Text variant="heading">{shown(item.purpose)}</Text><Tag value={item.status} /><Text variant="muted">{`${item.id} · ${shown(item.mode)}`}</Text>
        </Card>
      )} />
    </Screen>
  );
}

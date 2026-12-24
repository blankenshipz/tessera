import { shown } from '../../core/format';
import { useNav } from '../../navigation/useNav';
import { Actions } from '../../ui/Actions';
import { useApp } from '../../ui/AppContext';
import { Button } from '../../ui/Button';
import { Card } from '../../ui/Card';
import { PagedList } from '../../ui/PagedList';
import { Screen, useLoad } from '../../ui/Screen';
import { Tag } from '../../ui/Tag';
import { Text } from '../../ui/Text';
import { visibleText } from './model';

export function PlansScreen() {
  const { plans, workspace } = useApp(); const nav = useNav();
  useLoad('plans', signal => plans.tasks.refresh(signal));
  return (
    <Screen loadKey="plans">
      <Actions>
        <Button title="Pending decisions" onPress={() => nav.push({ name: 'decisions' })} />
        <Button command title="Draft a research plan" onPress={() => workspace.sheet.set(plans.createForm())} />
      </Actions>
      <PagedList list={plans.tasks} keyOf={item => item.id} empty={{ title: 'No research plans yet.', text: 'Choose “Draft a research plan” to propose one for review.' }} more="More plans" render={item => (
        <Card label={`Open plan ${visibleText(shown(item.title))}`} onPress={() => nav.push({ name: 'plan', taskId: item.id })}>
          <Text variant="heading">{visibleText(shown(item.title))}</Text><Tag value={item.status} /><Text variant="muted">{`${item.id} · revision ${shown(item.revision)}`}</Text>
        </Card>
      )} />
    </Screen>
  );
}

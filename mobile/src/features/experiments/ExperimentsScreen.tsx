import { shown } from '../../core/format';
import { useNav } from '../../navigation/useNav';
import { useApp } from '../../ui/AppContext';
import { Button } from '../../ui/Button';
import { Card } from '../../ui/Card';
import { PagedList } from '../../ui/PagedList';
import { Screen, useLoad } from '../../ui/Screen';
import { Text } from '../../ui/Text';

export function ExperimentsScreen() {
  const { experiments, workspace } = useApp(); const nav = useNav();
  const open = (experimentId: string) => nav.push({ name: 'experiment', experimentId });
  useLoad('experiments', signal => experiments.experiments.refresh(signal));
  return (
    <Screen loadKey="experiments">
      <Button command title="Register experiment design" onPress={() => workspace.sheet.set(experiments.createForm(open))} />
      <PagedList list={experiments.experiments} keyOf={item => item.id} empty={{ title: 'No experiments in this project.', text: 'Register an experiment design with the button above to start one.' }} more="More experiments" render={item => (
        <Card label={`Open experiment ${item.id}`} onPress={() => open(item.id)}>
          <Text variant="heading">{shown(item.goal ?? item.design?.goal)}</Text>
          <Text variant="muted">{`${item.id} · design revision ${shown(item.current_design_revision)}`}</Text>
        </Card>
      )} />
    </Screen>
  );
}

import { isText, shown } from '../../core/format';
import { useApp } from '../../ui/AppContext';
import { Button } from '../../ui/Button';
import { Card } from '../../ui/Card';
import { EmptyState } from '../../ui/EmptyState';
import { JsonTree } from '../../ui/JsonTree';
import { RecordView } from '../../ui/PagedList';
import { Screen, useLoad } from '../../ui/Screen';
import { Text } from '../../ui/Text';
import type { Open } from '../../api/types';
import { DECIDE_ELSEWHERE } from './controller';

export function ExperimentDefinitionsScreen() {
  const { admin } = useApp();
  useLoad('definitions', signal => admin.loadDefinitions(signal));
  return (
    <Screen loadKey="definitions">
      <Text variant="muted">{DECIDE_ELSEWHERE}</Text>
      <RecordView onDemand store={admin.definition} render={value => <Card><Text variant="heading">Selected definition</Text><JsonTree value={value} /></Card>} />
      <RecordView store={admin.definitions} render={value => {
        const items = Array.isArray(value.experiments) ? value.experiments as Open[] : [];
        return items.length ? <>{items.map((item, index) => {
          const { id } = item;
          return <Card key={index}><Text variant="heading">{shown(item.latest_title ?? item.title ?? id)}</Text><Text variant="muted">{`${shown(id)} · ${shown(item.type)} · ${shown(item.state)} · locked version ${shown(item.current_version)} · attempts ${shown(item.attempts ?? 0)}`}</Text>
            {isText(id) ? <Button title="Read definition" onPress={() => admin.openDefinition(id)} /> : null}</Card>;
        })}</> : <EmptyState text="No plans or gates are defined." />;
      }} />
    </Screen>
  );
}

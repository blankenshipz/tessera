import { shown, withheldShown } from '../../core/format';
import { useApp } from '../../ui/AppContext';
import { Card } from '../../ui/Card';
import { Disclosure } from '../../ui/Disclosure';
import { EmptyState } from '../../ui/EmptyState';
import { JsonTree } from '../../ui/JsonTree';
import { RecordView } from '../../ui/PagedList';
import { RecordFields } from '../../ui/RecordFields';
import { Screen, useLoad } from '../../ui/Screen';
import { Tag } from '../../ui/Tag';
import { Text } from '../../ui/Text';
import { DECIDE_ELSEWHERE, moduleStatusLabel } from './controller';

export function ModulesScreen() {
  const { admin } = useApp();
  useLoad('modules', signal => admin.loadModules(signal));
  return (
    <Screen loadKey="modules">
      <RecordView store={admin.modules} render={view => <>
        {view.pending.map((item, index) => <Card key={index} urgent><Text variant="heading">{`Pending: ${shown(item.action)} ${shown(item.module_id)}`}</Text><JsonTree value={withheldShown(item)} /><Text variant="muted">{DECIDE_ELSEWHERE}</Text></Card>)}
        {view.modules.length ? view.modules.map(item => (
          <Card key={item.module_id}><Text variant="heading">{item.module_id}</Text><Tag value={moduleStatusLabel(item)} />
            <RecordFields rows={[['Version', item.module_version], ['Module digest', item.module_digest], ['Problem', item.activation_problem ?? item.broken], ['Required checks', item.required_check_status]]} />
            <Disclosure title="Module record"><JsonTree value={withheldShown(item)} /></Disclosure></Card>
        )) : <EmptyState text="No research modules are listed." />}
        <Text variant="muted">{DECIDE_ELSEWHERE}</Text>
      </>} />
    </Screen>
  );
}

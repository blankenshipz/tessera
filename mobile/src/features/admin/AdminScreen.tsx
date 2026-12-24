import type { Open } from '../../api/types';
import { isRecord, shown } from '../../core/format';
import { useNav } from '../../navigation/useNav';
import { Actions } from '../../ui/Actions';
import { useApp } from '../../ui/AppContext';
import { Banner } from '../../ui/Banner';
import { Button } from '../../ui/Button';
import { Card } from '../../ui/Card';
import { Disclosure } from '../../ui/Disclosure';
import { EmptyState } from '../../ui/EmptyState';
import { JsonTree } from '../../ui/JsonTree';
import { RecordView } from '../../ui/PagedList';
import { Screen, useLoad } from '../../ui/Screen';
import { Text } from '../../ui/Text';
import { DECIDE_ELSEWHERE, READ_ONLY_REASON } from './controller';

const spec = (item: Open, name: string) => (isRecord(item.spec) ? item.spec[name] : null);
export function AdminScreen() {
  const { admin } = useApp(); const nav = useNav();
  useLoad('admin', signal => admin.loadRecords(false, signal));
  return (
    <Screen loadKey="admin">
      <Banner title="Read-only" lines={[READ_ONLY_REASON]} />
      <Actions>
        <Button title="Research modules" onPress={() => nav.push({ name: 'modules' })} />
        <Button title="Plans and gates" onPress={() => nav.push({ name: 'experimentDefinitions' })} />
      </Actions>
      <RecordView store={admin.records} render={view => <>
        {view.records.length ? view.records.map((item, index) => (
          <Card key={index}><Text variant="heading">{`${shown(spec(item, 'kind'))} · ${shown(spec(item, 'provider'))} · ${shown(item.state)}`}</Text>
            <Text variant="muted">{`${shown(item.id)} · revision ${shown(item.revision)} · version ${shown(item.version)}`}</Text>
            <Text variant="muted">{`Health ${shown(item.health)} · verification ${shown(item.verification)} · last used ${item.last_used_at ? shown(item.last_used_at) : 'unknown / never observed'}`}</Text>
            {item.state === 'proposed' ? <Text variant="muted">{DECIDE_ELSEWHERE}</Text> : null}
            <Disclosure title="Record"><JsonTree value={item} /></Disclosure></Card>
        )) : <EmptyState text="No visible records in this page. Nothing is implicitly configured or enabled." />}
        {view.next !== null ? <Button title="More records" onPress={() => admin.loadRecords(true)} /> : null}
      </>} />
      <Button title="Read audit events" onPress={() => admin.loadAudit()} />
      <RecordView onDemand store={admin.audit} render={view => <>
        {view.events.length ? view.events.map((item, index) => <Card key={index}><JsonTree value={item} /></Card>) : <EmptyState text="No audit events." />}
        {view.next !== null ? <Button title="More audit events" onPress={() => admin.loadAudit(true)} /> : null}
      </>} />
    </Screen>
  );
}

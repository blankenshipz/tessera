import { list, shown } from '../../core/format';
import { useApp } from '../../ui/AppContext';
import { Card } from '../../ui/Card';
import { DataTable } from '../../ui/DataTable';
import { Disclosure } from '../../ui/Disclosure';
import { EmptyState } from '../../ui/EmptyState';
import { JsonTree } from '../../ui/JsonTree';
import { OwnerOnly } from '../../ui/OwnerOnly';
import { RecordView } from '../../ui/PagedList';
import { RecordFields } from '../../ui/RecordFields';
import { Screen, useLoad } from '../../ui/Screen';
import { Tag } from '../../ui/Tag';
import { Text } from '../../ui/Text';
import { areaDetails, bytes, duration, groupAlerts } from './model';

export function HealthScreen() {
  const { health, workspace } = useApp();
  useLoad('health', signal => health.load(signal), 'health', workspace.isRootOwner());
  return (
    <Screen loadKey="health">
      <OwnerOnly need="local_owner">
        <RecordView store={health.health} render={value => {
          const groups = groupAlerts(value.alerts); const { backups, disk_state: disk, credentials, worker_enrollments: enrollments } = value;
          return <>
            <Text variant="muted">{`Recorded ${value.projection_at ?? 'at an unknown time'}`}</Text>
            {groups.length ? groups.map(group => (
              <Card key={group.id} urgent={group.severity === 'critical'}>
                <Text variant="heading">{group.title}</Text><Tag value={group.severity} />
                {group.alerts.map((alert, index) => <Text key={index}>{`${alert.severity}: ${alert.code}`}</Text>)}
                {areaDetails(group.id, value).map((line, index) => <Text key={`d${index}`} variant="muted">{line}</Text>)}
              </Card>
            )) : <EmptyState text="No alerts are recorded." />}
            <Card><Text variant="heading">Backups</Text><RecordFields rows={[['Status', backups?.status], ['Last success', backups?.last_success_at], ['Age', typeof backups?.age_seconds === 'number' ? duration(backups.age_seconds) : 'unknown'],
              ['Freshness', backups?.freshness], ['Last failure', backups?.last_failure_at ? `${shown(backups.last_failure_at)} · ${shown(backups.last_failure_code)}` : 'none recorded'],
              ['Scheduled backups', backups?.scheduled?.enabled === undefined ? 'unknown' : backups.scheduled.enabled ? 'enabled' : 'disabled'], ['Last scheduled result', backups?.scheduled?.status],
              ['Quarantined in 7 days', backups?.scheduled?.quarantined_count_7d]]} /><Text variant="muted">A recorded backup is not a tested restore.</Text></Card>
            <Card><Text variant="heading">Disk</Text><RecordFields rows={[['Level', disk?.level], ['Warn below', bytes(disk?.thresholds?.warn_free_bytes)], ['Stop below', bytes(disk?.thresholds?.floor_free_bytes)]]} />
              {disk?.filesystems?.length ? <DataTable caption="Filesystems" headers={['Used for', 'Level', 'Free', 'Total']}
                rows={disk.filesystems.map(item => [list(item.roles), item.level, bytes(item.free_bytes), bytes(item.total_bytes)])} /> : null}</Card>
            {credentials?.items?.length ? <DataTable caption="Provider credentials" headers={['Provider', 'Reference', 'State', 'Reason']}
              rows={credentials.items.map(item => [item.provider_id, item.reference, item.state, item.reason])} /> : <EmptyState text="No provider credential is recorded." />}
            {enrollments?.items?.length ? <DataTable caption="Worker credentials" headers={['Credential', 'Severity', 'Deadline', 'Reason']}
              rows={enrollments.items.map(item => [item.credential_id, item.severity, item.deadline_at, item.reason])} /> : null}
            <Disclosure title="Complete health record"><JsonTree value={value} /></Disclosure>
          </>;
        }} />
      </OwnerOnly>
    </Screen>
  );
}

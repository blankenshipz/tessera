import { useStore } from '../../core/store';
import { useApp } from '../../ui/AppContext';
import { Button } from '../../ui/Button';
import { Card } from '../../ui/Card';
import { EmptyState } from '../../ui/EmptyState';
import { NoProject } from '../../ui/NoProject';
import { RecordView } from '../../ui/PagedList';
import { Screen, useLoad, useProject } from '../../ui/Screen';
import { Text } from '../../ui/Text';
import { moduleGuidance, projectModuleRows, REMOVAL_KEEPS, serverListNewer } from './modules';

export function ProjectModulesScreen() {
  const { projects: { modules }, workspace } = useApp(); const project = useProject();
  const server = useStore(modules.server); const read = useStore(modules.used); const stale = read.error !== null; const human = workspace.isHuman();
  useLoad('projectModules', signal => modules.load(signal), 'none', !!project);
  if (!project) return <NoProject />;
  return (
    <Screen loadKey="projectModules">
      <Text variant="muted">{REMOVAL_KEEPS}</Text>
      {human ? null : <Text variant="muted">You can see these modules but not change them.</Text>}
      {server.error ? <Text variant="muted">{server.value ? 'The modules on this server could not be read again, so whether each one is enabled there may be out of date. Pull down to read them again; until then, none can be added.'
        : 'The modules on this server could not be read. Only those this project uses are listed.'}</Text> : null}
      {human && stale ? <Text variant="muted">Modules can be changed again once this list has been read.</Text> : null}
      <RecordView store={modules.used} render={used => {
        const rows = projectModuleRows(server.value, used, { serverNewer: serverListNewer(server, read) });
        if (!rows.length) return server.value && !server.error ? <EmptyState text="No domain modules are installed on this server." /> : null;
        return rows.map(row => {
          const state = row.active ? 'Active on this project' : 'Not active on this project';
          return (
            <Card key={row.id}>
              <Text variant="heading">{row.label}</Text><Text variant="muted">{row.description}</Text>
              <Text>{row.note ? `${state} · ${row.note}` : state}</Text>
              <Text variant="muted">{moduleGuidance(row)}</Text>
              {human && !stale && (row.active || (row.available && !server.error))
                ? <Button command title={row.active ? 'Remove from project' : 'Add to project'} hint={row.label} onPress={() => modules.change(row)} /> : null}
            </Card>
          );
        });
      }} />
    </Screen>
  );
}

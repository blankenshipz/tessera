import { useEffect, useRef } from 'react';
import { useStore } from '../../core/store';
import { shown } from '../../core/format';
import { useNav } from '../../navigation/useNav';
import { useApp } from '../../ui/AppContext';
import { Button } from '../../ui/Button';
import { Card } from '../../ui/Card';
import { PagedList } from '../../ui/PagedList';
import { Screen, useLoad } from '../../ui/Screen';
import { Tag } from '../../ui/Tag';
import { Text } from '../../ui/Text';
import type { Project } from '../../api/types';

export function ProjectsScreen() {
  const { projects, workspace } = useApp(); const nav = useNav();
  const selected = useStore(workspace.project);
  useLoad('projects', signal => projects.projects.refresh(signal));
  const mounted = useRef(true);
  useEffect(() => { mounted.current = true; return () => { mounted.current = false; }; }, []);
  const create = async () => {
    const scope = workspace.scope();
    const choices = await projects.loadChoices();
    // The person may have left this screen while the modules were read.
    if (mounted.current && workspace.current(scope)) workspace.sheet.set(projects.createForm(() => nav.push({ name: 'hub' }), choices));
  };
  const open = (project: Project) => { if (selected?.id !== project.id) workspace.select(project); nav.push({ name: 'hub' }); };
  return (
    <Screen loadKey="projects">
      <Button command title="New project" onPress={create} />
      <PagedList list={projects.projects} keyOf={item => item.id} empty={{ title: 'No projects yet.', text: 'Choose “New project” to create the first one.' }} more="More projects" render={item => (
        <Card onPress={() => open(item)} label={`Open project ${shown(item.name)}`}>
          <Text variant="heading">{shown(item.name)}</Text><Text variant="muted">{item.id}</Text>
          {selected?.id === item.id ? <Tag value="selected" /> : null}
        </Card>
      )} />
    </Screen>
  );
}

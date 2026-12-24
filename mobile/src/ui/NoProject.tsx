import { useNav } from '../navigation/useNav';
import { EmptyState } from './EmptyState';
import { Screen } from './Screen';

/** Stands in for a project screen while no project is selected. */
export function NoProject() {
  const nav = useNav();
  return <Screen><EmptyState title="Select a project first." text="This screen shows one project at a time."
    action={{ title: 'Choose a project', onPress: () => nav.openTab('workspace', { name: 'projects' }) }} /></Screen>;
}

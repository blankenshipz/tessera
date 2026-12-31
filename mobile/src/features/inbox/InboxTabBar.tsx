import { useStore } from '../../core/store';
import type { RouteName, TabId } from '../../navigation/routes';
import { useApp } from '../../ui/AppContext';
import { useLoad, useProject } from '../../ui/Screen';
import { TabBar } from '../../ui/TabBar';
import { waitingText } from './model';

/** The tab bar with the number of items that wait. It keeps the count current on every screen
 * except those that read it themselves. A count that cannot be read shows no badge, not an error. */
export function InboxTabBar({ active, route, onSelect }: { active: TabId; route: RouteName; onSelect: (tab: TabId) => void }) {
  const { inbox, workspace } = useApp(); const project = useProject(); const count = useStore(inbox.count); const owner = workspace.isHuman();
  useLoad(`inbox-count:${project?.id ?? ''}`, signal => inbox.loadCount(signal), 'live', owner && route !== 'inbox' && route !== 'hub', true);
  return <TabBar active={active} onSelect={onSelect} waiting={{ inbox: owner ? waitingText(count) : null }} />;
}

import { useStore } from '../../core/store';
import type { Route, TabId } from '../../navigation/routes';
import { useNav } from '../../navigation/useNav';
import { useApp } from '../../ui/AppContext';
import { Card } from '../../ui/Card';
import { LoadStatus, useTrackedLoad } from '../../ui/LoadStatus';
import { NoProject } from '../../ui/NoProject';
import { Screen, useProject } from '../../ui/Screen';
import { Text } from '../../ui/Text';
import { waitingApprovals } from '../connectors/model';
import { InboxCard } from '../inbox/InboxCard';
import { GlanceStrip } from './GlanceStrip';
import { ModuleReadinessCard } from './ModuleReadinessCard';
import { projectUsesTrading } from './modules';

const TILES: { title: string; text: string; route: Route }[] = [
  { title: 'Experiments', text: 'Designs, attempts, measurements and conclusions', route: { name: 'experiments' } },
  { title: 'Plans and decisions', text: 'Research plans and pending human decisions', route: { name: 'plans' } },
  { title: 'Research ledger', text: 'Studies, sources, variants and findings', route: { name: 'studies' } },
  { title: 'Conversation', text: 'Threads and the coordinator workbench', route: { name: 'threads' } },
  { title: 'Operations', text: 'Workers, remote workflows and grants', route: { name: 'operations' } },
  { title: 'Artifacts', text: 'Quarantine manifests and released files', route: { name: 'artifacts' } },
  { title: 'Domain modules', text: 'What this project uses, such as Trading or Materials science', route: { name: 'projectModules' } },
  { title: 'Administration', text: 'Read-only records, modules, definitions and connectors', route: { name: 'admin' } },
];

const TRADING: typeof TILES[number] = { title: 'Trading', text: 'Read-only paper research on this server', route: { name: 'trading' } };

export function HubScreen() {
  const app = useApp(); const nav = useNav(); const project = useProject();
  const human = app.workspace.isHuman();
  const decisions = useStore(app.plans.decisions.state); const campaigns = useStore(app.campaigns.list.state); const questions = useStore(app.agents.questions.state); const approvals = useStore(app.connectors.approvals);
  const mcp = !!app.connectors.access();
  const used = useStore(app.projects.modules.used); const offered = useStore(app.trading.offered);
  // A failed read keeps the project's last answer, and selecting another project drops it.
  const trading = offered && projectUsesTrading(used.value);
  const load = useTrackedLoad('hub', async signal => {
    // An instance without an inbox shows no badge, not an error. The strip shows the same count.
    const counted = human ? app.inbox.loadCount(signal) : null;
    // Each count stands alone: one refused read must not hide the others.
    const results = await Promise.allSettled([app.plans.decisions.refresh(signal), app.campaigns.list.refresh(signal), human ? app.agents.questions.refresh(signal) : null,
      counted?.catch(() => {}),
      // Its card says when it cannot be read: a control plane without connectors still has a hub.
      mcp ? app.connectors.loadApprovals(signal).catch(() => {}) : null,
      // Reads the project's modules, which also decide with the offer whether Trading is listed. The strip and the card show their own failures.
      app.projects.loadCards(counted, signal), app.trading.checkOffered(signal).catch(() => {})]);
    const failed = results.find(result => result.status === 'rejected');
    if (failed) throw (failed as PromiseRejectedResult).reason;
  }, 'live', !!project);
  if (!project) return <NoProject />;
  const count = (state: { loadedAt: number | null; more: boolean; items: unknown[] }, found: number) => (state.loadedAt === null ? '…' : `${found}${state.more ? '+' : ''}`);
  const waiting: { label: string; value: string; failed?: boolean; tab?: TabId; route?: Route }[] = [
    { label: 'Pending decisions', value: count(decisions, decisions.items.length), route: { name: 'decisions' } },
    { label: 'Campaigns awaiting approval', value: count(campaigns, campaigns.items.filter(item => item.status === 'submitted').length), tab: 'campaigns' },
    ...(human ? [{ label: 'Open agent questions', value: count(questions, questions.items.length), tab: 'agents' as const }] : []),
    ...(mcp ? [{ label: 'Pending tool approvals', failed: approvals.error !== null, tab: 'agents' as const,
      value: approvals.value ? `${waitingApprovals(approvals.value.items, app.connectors.now()).length}${approvals.value.complete ? '' : '+'}` : '…' }] : []),
  ];
  return (
    <Screen loadKey="hub">
      {load.error ? <LoadStatus state={load} /> : null}
      <GlanceStrip />
      {waiting.map(item => (
        <Card key={item.label} label={`${item.label}: ${item.value === '…' ? load.error || item.failed ? 'not available' : 'loading' : item.value}`} onPress={() => { if (item.tab) nav.switchTab(item.tab); else if (item.route) nav.push(item.route); }}>
          <Text variant="title">{item.value}</Text><Text variant="muted">{item.failed ? `${item.label} (could not be refreshed)` : item.label}</Text>
        </Card>
      ))}
      <InboxCard text="Decisions that wait for you in this project, and its involvement level" />
      <ModuleReadinessCard />
      {(trading ? [TRADING, ...TILES] : TILES).map(tile => (
        <Card key={tile.title} label={tile.title} onPress={() => nav.push(tile.route)}><Text variant="heading">{tile.title}</Text><Text variant="muted">{tile.text}</Text></Card>
      ))}
    </Screen>
  );
}

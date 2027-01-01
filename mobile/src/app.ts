import { createStore, type Store } from './core/store';
import { createAdminController } from './features/admin/controller';
import { createAgentsController } from './features/agents/controller';
import { createArtifactsController } from './features/artifacts/controller';
import { createCampaignsController } from './features/campaigns/controller';
import { createConnectionController } from './features/connection/controller';
import { createConnectorsController } from './features/connectors/controller';
import { createConversationController } from './features/conversation/controller';
import { createExperimentsController } from './features/experiments/controller';
import { createHealthController } from './features/health/controller';
import { createInboxController } from './features/inbox/controller';
import { createInboxData } from './features/inbox/data';
import { createLedgerController } from './features/ledger/controller';
import { createOperationsController } from './features/operations/controller';
import { createPlansController } from './features/plans/controller';
import { createProjectsController } from './features/projects/controller';
import { createRunsController } from './features/runs/controller';
import { createTradingController } from './features/trading/controller';
import { initialNav, navReducer, type NavAction, type NavState } from './navigation/navReducer';
import type { Platform } from './platform/types';
import { CommandLedger } from './session/commands';
import { ProfileStore } from './session/profiles';
import { SessionManager } from './session/session';
import { SettingsStore } from './session/settings';
import { Workspace } from './session/workspace';
import { createLifecycle } from './sync/lifecycle';
import { PollingManager } from './sync/polling';
import { createReconnect } from './sync/reconnect';

/** Composition root. No React and no native imports, so tests build the whole app with a
 * fake platform. */
export function createApp(platform: Platform) {
  const profiles = new ProfileStore(platform.kv, platform.secure);
  const settings = new SettingsStore(platform.kv);
  const session = new SessionManager(platform, profiles);
  const commands = new CommandLedger({ held: () => session.held(), online: () => session.online(), generation: () => session.generation() }, platform.randomUUID);
  const polling = new PollingManager({ clock: platform.clock, random: platform.random, unlocked: () => session.status() !== null });
  const reconnect = createReconnect({ clock: platform.clock, session, refresh: () => polling.refresh() });
  const workspace = new Workspace(session, commands, polling);
  const nav: Store<NavState> = createStore(initialNav());
  const dispatch = (action: NavAction) => nav.set(state => navReducer(state, action));
  const now = () => platform.clock.now();

  workspace.project.subscribe(() => dispatch({ type: 'projectChanged' }));
  session.onEnd(() => dispatch({ type: 'reset', to: 'signedOut' }));
  let signedIn = false;
  session.state.subscribe(() => {
    const next = session.status() !== null;
    if (next && !signedIn) dispatch({ type: 'reset', to: 'signedIn' });
    signedIn = next;
  });
  settings.settings.subscribe(() => polling.reschedule());
  const onPhase = createLifecycle({ clock: platform.clock, polling, reconnect, autoLockMinutes: () => settings.settings.get().autoLockMinutes,
    locked: () => session.status() === null, lock: () => session.lock('Locked after time in the background.') });

  return {
    platform, profiles, settings, session, commands, polling, reconnect, workspace, nav, dispatch,
    connection: createConnectionController({ platform, profiles, settings, session }),
    projects: createProjectsController(workspace, now),
    campaigns: createCampaignsController(workspace, now),
    agents: createAgentsController(workspace, now),
    connectors: createConnectorsController(workspace, now),
    health: createHealthController(workspace),
    plans: createPlansController(workspace),
    conversation: createConversationController(workspace),
    experiments: createExperimentsController(workspace, platform),
    runs: createRunsController(workspace),
    artifacts: createArtifactsController(workspace, platform),
    operations: createOperationsController(workspace),
    ledger: createLedgerController(workspace, platform, now),
    inbox: createInboxController(workspace, createInboxData(session), now),
    admin: createAdminController(workspace),
    trading: createTradingController(workspace),
    /** Follow app foreground changes, then load preferences and profiles. Auto-lock must work
     * even when storage cannot be read, so a failed load keeps the defaults and is not thrown. */
    async start(): Promise<() => void> {
      const stop = platform.onAppPhase(onPhase);
      await Promise.allSettled([settings.load(), profiles.load()]);
      return stop;
    },
    /** Check the connection, then reload the visible screen either way. See `checkNow` for what it rejects with. */
    retryNow: (): Promise<void> => reconnect.checkNow(),
  };
}
export type App = ReturnType<typeof createApp>;

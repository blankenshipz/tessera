import type { Project, ProjectModule, ResearchModule } from '../../api/types';
import { ApiError, isKind, MESSAGES, UserError } from '../../core/errors';
import type { Read } from '../../core/guards';
import type { Scope, Workspace } from '../../session/workspace';
import { createPagedList, createRecord, requireProject, type RecordResource } from '../../sync/resource';
import { createStore, type Store } from '../../core/store';
import type { FormSpec } from '../../ui/form';
import { summarizeLevel, summarizePostures } from '../agents/autonomy';
import { createOverview, type OverviewParts } from '../agents/controller';
import type { InboxPage } from '../inbox/model';
import { GLANCE_CONNECTIONS, glanceParts, mergeGlance, summarizeConnectors, summarizeModules, summarizeWaiting, type GlanceAnswers, type GlanceCard } from './glance';
import { MODULE_IN_USE, moduleChoices, projectBody, projectFields, type ModuleChoice, type ModuleRow } from './modules';
import { READINESS_CAMPAIGNS, readinessAttributed, readinessCampaignModule, readinessCampaigns, readinessFinish, readinessHidden, readinessInterrupted, readinessModules, readinessRefused, readinessServer, readinessStart, readinessUnattributed, type Answer, type ReadinessCard } from './readiness';

export function createProjectsController(ws: Workspace, now: () => number) {
  const card = createStore<ReadinessCard | null>(null);
  const glance = createGlance(ws, now);
  // Whichever screen reads the list, its refusal also removes what the two cards of the workspace showed.
  const modules = createProjectModules(ws, () => { card.set(null); glance.refuse(); });
  const readiness = createReadiness(ws, modules, card, now);
  const projects = createPagedList<Project>(ws, 'project', { pageSize: 100, until: 'session', check: item => typeof item?.id === 'string',
    fetch: async (page, signal) => (await ws.session.apiFor(signal).projects(page)).projects });
  return { projects, modules, readiness, glance,
    /** Reads both cards of the workspace. They share the project's modules, and the strip also takes `inbox`, the
     * count that the workspace reads anyway, or null where this identity may not read it. */
    async loadCards(inbox: Promise<InboxPage> | null, signal?: AbortSignal): Promise<void> {
      let listed!: (used: Answer) => void;
      const used = new Promise<Answer>(resolve => { listed = resolve; });
      // A readiness read that ends without an answer was replaced, which says nothing about the server.
      const ready = readiness.load(signal, listed).finally(() => listed(REPLACED));
      await Promise.allSettled([ready, glance.load(signal, { used, inbox })]);
    },
    /** What the form can offer, or null when the server does not say. The form must open either way. */
    async loadChoices(): Promise<ModuleChoice[] | null> {
      try {
        const reply = await ws.api.listModules();
        return Array.isArray(reply?.modules) ? moduleChoices(reply) : null;
      } catch { return null; }
    },
    createForm: (created: () => void, choices: ModuleChoice[] | null = []): FormSpec => ({ title: 'New project', submit: 'Create project', fields: projectFields(choices),
      async onSubmit(values) {
        const body = projectBody(values, choices ?? []);
        const { result, live } = await ws.command('project', body, key => ws.api.createProject(body, key));
        if (!live) return;
        await projects.refresh().catch(() => {});
        ws.select(result);
        created();
      } }) };
}

/** The domain modules of the selected project, beside those installed on the server. */
function createProjectModules(ws: Workspace, onUsedRefused: () => void) {
  const used = createRecord<{ modules?: ProjectModule[] }>(ws, 'project module list');
  const server = createRecord<{ modules?: ResearchModule[] }>(ws, 'server module list', 'session');
  const listed = (value: { modules?: unknown }) => Array.isArray(value.modules);
  let changes = 0;
  /** A failed read keeps the last answer, but a refusal removes it: this identity may not see it. This belongs to the
   * request itself, so it also holds for a repeated read and for one that a newer, still unanswered read replaced.
   * A refusal older than the last answer changes nothing. */
  const refusable = <T>(record: RecordResource<T>, live: (scope: Scope) => boolean, onRefused: () => void = () => {}) => {
    let asked = 0; let answered = 0;
    return (fetch: () => Promise<T>) => async (): Promise<T> => {
      const turn = ++asked; const scope = ws.scope();
      try {
        const value = await fetch();
        answered = Math.max(answered, turn);
        return value;
      } catch (error) {
        if (readinessHidden(error) && turn > answered && live(scope)) {
          answered = turn;
          record.state.set(state => ({ ...state, value: null }));
          onRefused();
        }
        throw error;
      }
    };
  };
  const readUsed = refusable(used, scope => ws.current(scope), onUsedRefused);
  const readServer = refusable(server, scope => ws.sameSession(scope));
  /** Resolves to null when a newer read of the list replaced this one. */
  const loadUsed = async (signal?: AbortSignal) => {
    const project = requireProject(ws);
    return used.load(readUsed(() => ws.session.apiFor(signal).listProjectModules(project.id)), listed);
  };
  return { used: used.state, server: server.state, loadUsed,
    /** What the project uses is shown even when the server's own list cannot be read. */
    async load(signal?: AbortSignal) {
      await Promise.all([loadUsed(signal), server.load(readServer(() => ws.session.apiFor(signal).listModules()), listed).catch(() => {})]);
    },
    async change(row: ModuleRow) {
      const project = requireProject(ws); const scope = ws.scope();
      try {
        const { live } = await ws.command(`project-module:${project.id}:${row.id}`, { active: !row.active, revision: row.revision, changes }, async key => {
          if (row.active) await ws.api.deactivateProjectModule(project.id, row.id, key);
          else await ws.api.activateProjectModule(project.id, row.id, null, key);
        });
        // A confirmed change holds even when the list cannot be read again below.
        const { value } = used.state.get();
        if (live && value?.modules) {
          const others = value.modules.filter(item => item.module_id !== row.id);
          used.set({ ...value, modules: row.active ? others
            : [...others, { project_id: project.id, module_id: row.id, installed: true, enabled: row.available, revision: 1 }] });
        }
      } catch (error) {
        // Another named conflict keeps its own message.
        throw row.active && isKind(error, 'conflict') && [null, 'module_in_use_by_active_campaigns'].includes(error.code) ? new UserError(MODULE_IN_USE) : error;
      } finally {
        // The list is read again below, so the next change is a new decision even when this answer
        // was lost. A module added again restarts at revision 1, so an old key could replay an old
        // result. Without one, repeating a change that did arrive is harmless.
        changes++;
        if (ws.current(scope)) await loadUsed().catch(() => {});
      }
    } };
}

const REPLACED: Answer = { error: new ApiError('stale', MESSAGES.cancelled) };
interface GlanceGiven { used: Promise<Answer>; inbox: Promise<InboxPage> | null }
/** The "Project at a glance" strip. Only the parts that this identity may see are asked for. */
function createGlance(ws: Workspace, now: () => number) {
  const names = () => glanceParts(ws.identity());
  const overview = createOverview<GlanceAnswers, GlanceCard, GlanceGiven>(ws, { id: 'project-glance', allowed: () => ws.identity() !== null,
    blank: () => ({ level: null, modules: null, inbox: null, agents: null, connectors: null }),
    merge: (previous, answers) => mergeGlance(previous, answers, new Date(now()).toISOString()),
    parts: ({ given, project, api }) => {
      const works: OverviewParts<GlanceAnswers> = {
        level: async () => summarizeLevel(await api.involvement(project, { campaignId: null, agent: null }), project),
        modules: async () => { const used = (await given?.used) ?? REPLACED; if ('error' in used) throw used.error; return summarizeModules(used.value); },
        inbox: async () => summarizeWaiting(await given?.inbox),
        agents: async () => summarizePostures(await api.hostedAgents(project), now()),
        connectors: async () => summarizeConnectors(await api.listMcpConnections({ offset: 0, limit: GLANCE_CONNECTIONS })),
      };
      return Object.fromEntries(names().map(name => [name, works[name]]));
    } });
  return { ...overview, names };
}

/** The module readiness card of the selected project. Its failures are shown on the card itself. */
function createReadiness(ws: Workspace, modules: ReturnType<typeof createProjectModules>, card: Store<ReadinessCard | null>, now: () => number) {
  const READ = 'module readiness';
  ws.onClear(() => card.set(null));
  const answer = (work: Promise<unknown>): Promise<Answer> => work.then(value => ({ value }), (error: unknown) => ({ error }));
  const cancelled = (result: Answer) => 'error' in result && isKind(result.error, 'stale');
  const time = () => new Date(now()).toISOString();
  /** Reads which module the newest campaigns use: one after the other, and only those not known yet. A refusal or a
   * second failure ends it. A cancelled read ends it too, and what was answered before stays. */
  const attribute = async (read: Read<Scope>, projectId: string, signal?: AbortSignal): Promise<void> => {
    const api = ws.session.apiFor(signal); const started = card.get(); let failures = 0; let cut = false;
    if (!started?.attributing) return;
    for (const campaign of readinessUnattributed(started)) {
      const result = await answer((async () => api.campaign(campaign.id))());
      // Another screen may have removed the card meanwhile, because the project's modules were refused.
      if (!read.live() || !card.get()) return;
      cut = cancelled(result);
      if (cut) break;
      card.set(state => state && readinessCampaignModule(state, campaign, projectId, result));
      if ('error' in result && (readinessRefused(result.error) || ++failures === 2)) break;
    }
    card.set(state => state && readinessAttributed(state, cut));
  };
  return { card,
    /** Reads the project's modules and, only when the card covers one of them, the server's modules and the
     * newest campaigns, then which module the newest few use. Each answer shows as soon as it arrives. A newer read, another project or a closed
     * screen ends this one. A cancelled request, as when the app goes to the background, says nothing about the
     * server, so the card stays as it was. `listed` hears the answer about the project's modules, unless a newer
     * read of them replaced it. */
    async load(signal?: AbortSignal, listed: (used: Answer) => void = () => {}): Promise<void> {
      const read = ws.reads.begin(READ); const project = requireProject(ws);
      // This ends an earlier read, which may still have been reading modules.
      card.set(state => (state?.attributing ? readinessAttributed(state, true) : state));
      // A change confirmed on another screen holds even when the list cannot be read again below.
      const known = modules.used.get().value;
      card.set(state => (state && known ? (readinessModules(known).length ? { ...state, used: known } : null) : state));
      let used = await answer(modules.loadUsed(signal));
      // The list was read again after a change, so this answer was dropped: ask once more.
      if ('value' in used && used.value === null && read.live()) used = await answer(modules.loadUsed(signal));
      if (!('value' in used) || used.value !== null) listed(used);
      if (!read.live() || ('value' in used ? used.value === null : cancelled(used))) return;
      const before = card.get(); const started = readinessStart(before, used);
      // A repeated read keeps the notes of the last one until it is answered, so polling does not make the card flicker.
      card.set(started?.reading && before && !before.reading && !before.usedOld ? { ...started, reading: false } : started);
      if (!started?.reading) return;
      const api = ws.session.apiFor(signal);
      const update = async (work: Promise<unknown>, apply: (state: ReadinessCard, result: Answer) => ReadinessCard): Promise<boolean> => {
        const result = await answer(work);
        if (cancelled(result)) return false;
        if (read.live()) card.set(state => state && apply(state, result));
        return true;
      };
      const [serverAnswered, campaignsAnswered] = await Promise.all([update(api.listModules(), readinessServer), update(api.recentCampaigns(project.id, { offset: 0, limit: READINESS_CAMPAIGNS }), (state, result) => readinessCampaigns(state, result, time()))]);
      if (!read.live()) return;
      card.set(state => state && (serverAnswered && campaignsAnswered ? readinessFinish(state, time()) : readinessInterrupted(before, state, campaignsAnswered)));
      if (serverAnswered && campaignsAnswered) await attribute(read, project.id, signal);
    },
    /** The screen was closed. What was read stays for the next visit, but other screens may contradict it
     * meanwhile, so no module is called ready until the server confirms it again. */
    leave(): void {
      ws.reads.cancel(READ);
      card.set(state => state && { ...state, serverFailed: true, reading: true, attributing: false });
    } };
}

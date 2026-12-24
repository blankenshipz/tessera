import type { Open, ResearchModule } from '../../api/types';
import type { Workspace } from '../../session/workspace';
import { createRecord, requireProject } from '../../sync/resource';

export const DECIDE_ELSEWHERE = 'Decide this from the desktop app or the owner CLI.';
export const READ_ONLY_REASON = 'Administration is read-only here. The control plane accepts module and experiment-version decisions only from credentials labelled as the desktop app or owner CLI, and this app labels itself truthfully as mobile-owner.';

export function moduleStatusLabel(item: ResearchModule): string {
  if (!item.installed) return item.enabled ? 'not installed (still enabled)' : 'not installed';
  if (item.enabled && item.active) return 'enabled';
  if (item.enabled) return item.activation_problem ? `enabled, not active (${item.activation_problem})` : 'enabled, not active';
  return 'installed, disabled';
}
export interface AdminRecords { records: Open[]; next: number | null; rootAdmin: boolean; meta: Open }

/** Reads only (decision D3). */
export function createAdminController(ws: Workspace) {
  const { session } = ws;
  const records = createRecord<AdminRecords>(ws, 'administration record list');
  const audit = createRecord<{ events: Open[]; next: number | null }>(ws, 'administration audit');
  const modules = createRecord<{ modules: ResearchModule[]; pending: Open[] }>(ws, 'module list');
  const definitions = createRecord<Open>(ws, 'experiment definition list');
  const definition = createRecord<Open>(ws, 'experiment definition');
  return { records: records.state, audit: audit.state, modules: modules.state, definitions: definitions.state, definition: definition.state,
    async loadRecords(append = false, signal?: AbortSignal) {
      const project = requireProject(ws); const previous = append ? records.state.get().value : null;
      await records.load(async () => {
        const { records: items, next_offset: next, ...meta } = await session.apiFor(signal).adminWorkspace(project.id, { offset: previous?.next ?? 0, limit: 100 });
        return { records: [...(previous?.records ?? []), ...(items as Open[])], next: next ?? null, rootAdmin: meta.root_admin === true, meta };
      });
    },
    async loadAudit(append = false) {
      const project = requireProject(ws); const previous = append ? audit.state.get().value : null;
      await audit.load(async () => {
        const events = (await ws.api.adminAudit(project.id, previous?.next ?? 0)).events as Open[];
        const last = events[events.length - 1]; const cursor = last?.cursor ?? last?.sequence ?? last?.id;
        return { events: [...(previous?.events ?? []), ...events], next: events.length === 100 && Number.isSafeInteger(cursor) ? cursor as number : null };
      });
    },
    async loadModules(signal?: AbortSignal) {
      await modules.load(async () => {
        const value = await session.apiFor(signal).listModules();
        return { modules: value.modules as ResearchModule[], pending: value.pending_proposals ?? [] };
      }, value => Array.isArray(value.modules));
    },
    async loadDefinitions(signal?: AbortSignal) { await definitions.load(() => session.apiFor(signal).listExperimentDefinitions(null)); },
    async openDefinition(id: string) { definition.clear(); await definition.load(() => ws.api.experimentDefinition(id)); } };
}

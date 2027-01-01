/** Pure rules for a project's domain modules: what the New project form offers and sends, and
 * what an existing project uses and can add or remove. */
import type { CreateProject, InvolvementLevel } from '../../api/types';
import { isRecord } from '../../core/format';
import { picked, type FieldSpec, type FormValues, type Option } from '../../ui/form';

const MODULES = new Map<string, [label: string, description: string]>([
  ['tessera.trading', ['Trading', 'Paper research on market data: previews, diagnostics and paper seasons. No orders are placed.']],
  ['tessera.materials', ['Materials science', 'Research on materials: their structure, properties and candidates.']],
  ['tessera.robotics', ['Robotics', 'Research on robot behavior and control.']],
  ['tessera.worldsim', ['World simulation', 'Research with simulated environments and world models.']],
]);
export const NOT_ENABLED = 'Not enabled on this server';
export const NOT_INSTALLED = 'Not installed on this server';
export const NO_MODULES = 'No domain modules are installed on this server. You can add them later.';
export const MODULES_UNREADABLE = 'The modules on this server could not be read. You can still create the project without choosing any and add them later.';
export const MODULES_HELP = 'Leave all unchecked for a general research project. You can change this later in the project.';
export const MODULE_IN_USE = 'Unfinished campaigns in this project still use this module. Finish or cancel them first.';
export const REMOVAL_KEEPS = 'Removing a module hides it from this project. Its campaigns, studies and results are kept.';
export const GUIDANCE = {
  notInstalled: 'New campaigns cannot use it: its packages are not installed on this server. An operator installs them and restarts the control service.',
  notEnabled: 'New campaigns cannot use it until the owner enables it for this server on the Modules page of Desktop or Remote Web.',
  addLater: 'It can be added here after the owner enables it for this server on the Modules page of Desktop or Remote Web.',
  inactive: 'Campaigns in this project cannot use it until the owner adds it here.',
  trading: 'Open Trading in this project’s workspace to use it.',
  campaigns: 'This app has no separate screen for this module, and adding it starts nothing. To use it, submit a campaign that names it with the API, the command line or an agent. The campaign then appears under Campaigns.',
};
const LEVELS: { value: InvolvementLevel; label: string }[] = [
  { value: 'hands_on', label: 'Hands-on: I decide everything' },
  { value: 'escalation', label: 'Escalation: signed delegations decide what they cover, the rest comes to me' },
  { value: 'autonomous', label: 'Autonomous: signed delegations decide within their limits' },
];

export interface ModuleChoice { id: string; label: string; description: string; available: boolean; note: string }
export interface ModuleRow extends ModuleChoice { active: boolean; revision: number | null }

/** The usable entries of a module list. An unreadable reply has none. */
function entries(reply: unknown): (Record<string, unknown> & { module_id: string })[] {
  const items: unknown[] = isRecord(reply) && Array.isArray(reply.modules) ? reply.modules : [];
  return items.filter((item): item is Record<string, unknown> & { module_id: string } => isRecord(item) && typeof item.module_id === 'string');
}
function choice(item: Record<string, unknown> & { module_id: string }): ModuleChoice {
  const [label, description] = MODULES.get(item.module_id) ?? [item.module_id, 'A domain module installed on this server.'];
  const available = item.enabled === true;
  return { id: item.module_id, label, description, available, note: available ? '' : NOT_ENABLED };
}

/** The modules installed on the server, enabled or not. */
export function moduleChoices(reply: unknown): ModuleChoice[] {
  return entries(reply).filter(item => item.installed === true).map(choice);
}
export function moduleOptions(choices: ModuleChoice[]): Option[] {
  return choices.map(item => ({ value: item.id, label: item.note ? `${item.label} (${item.note})` : item.label, disabled: !item.available }));
}
/** `choices` is null when the server's module list could not be read. */
export function projectFields(choices: ModuleChoice[] | null): FieldSpec[] {
  return [
    { name: 'name', label: 'Project name', kind: 'text', required: true, maxLength: 200, help: 'What are you investigating?' },
    { name: 'modules', label: 'Domain modules', kind: 'choices', options: moduleOptions(choices ?? []), help: !choices ? MODULES_UNREADABLE : choices.length ? MODULES_HELP : NO_MODULES },
    { name: 'involvement_level', label: 'Involvement level', kind: 'select', options: LEVELS, initial: 'hands_on',
      help: 'A level above hands-on only takes effect while the project has a usable delegation.' },
  ];
}
/** What creating a project sends. Only modules enabled on the server are included. */
export function projectBody(values: FormValues, choices: ModuleChoice[]): CreateProject {
  const available = new Set(choices.filter(item => item.available).map(item => item.id));
  return { name: values.name ?? '', modules: picked(values, 'modules').filter(id => available.has(id)),
    involvement_level: LEVELS.find(level => level.value === values.involvement_level)?.value ?? 'hands_on' };
}

export function projectUsesTrading(reply: unknown): boolean {
  return entries(reply).some(item => item.module_id === 'tessera.trading');
}
interface ListRead { value: unknown; error: unknown; loadedAt: number | null }
/** Whether the server list that is shown was read after the project's own list. */
export function serverListNewer(server: ListRead, used: ListRead): boolean {
  if (!server.value) return false;
  if (!server.error !== !used.error) return !server.error;
  return (server.loadedAt ?? 0) > (used.loadedAt ?? 0);
}
/** One row for each installed module, then those the project uses that the server list lacks. Both
 * replies say whether a module in use is installed and enabled. The project's own reply decides,
 * unless `serverNewer` says that the server list was read after it. */
export function projectModuleRows(serverReply: unknown, projectReply: unknown, { serverNewer = false } = {}): ModuleRow[] {
  const active = new Map(entries(projectReply).map(item => [item.module_id, item]));
  const listed = moduleChoices(serverReply); const known = new Set(listed.map(item => item.id));
  const inUse = (item: Record<string, unknown> & { module_id: string }, installed: boolean): ModuleChoice =>
    (installed ? choice(item) : { ...choice(item), available: false, note: NOT_INSTALLED });
  const rows = listed.map(row => {
    const item = serverNewer ? undefined : active.get(row.id);
    return item ? inUse(item, item.installed !== false) : row;
  });
  const others = [...active.values()].filter(item => !known.has(item.module_id))
    .map(item => inUse(item, !serverNewer && item.installed !== false));
  return [...rows, ...others].map(item => {
    const revision = active.get(item.id)?.revision;
    return { ...item, active: active.has(item.id), revision: typeof revision === 'number' ? revision : null };
  });
}
/** What the state of a module means for the project and what to do next. */
export function moduleGuidance({ id, active, available, note }: ModuleRow): string {
  if (note === NOT_INSTALLED) return GUIDANCE.notInstalled;
  if (!available) return active ? GUIDANCE.notEnabled : GUIDANCE.addLater;
  if (!active) return GUIDANCE.inactive;
  return id === 'tessera.trading' ? GUIDANCE.trading : GUIDANCE.campaigns;
}

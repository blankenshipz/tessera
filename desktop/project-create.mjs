/** Pure rules for a project's domain modules: what the New project dialog offers and sends, and
 * what an existing project uses and can add or remove. */
export { PHYSICAL_AI_CAMPAIGNS, physicalAiAttributed, physicalAiCampaignModule, physicalAiCampaigns, physicalAiFinish, physicalAiRefused, physicalAiServer, physicalAiStart, physicalAiUnattributed, physicalAiView } from './physical-ai-overview.mjs';
const MODULES = {
  'tessera.trading': ['Trading', 'Paper research on market data: previews, diagnostics and paper seasons. No orders are placed.'],
  'tessera.materials': ['Materials science', 'Research on materials: their structure, properties and candidates.'],
  'tessera.robotics': ['Robotics', 'Research on robot behavior and control.'],
  'tessera.worldsim': ['World simulation', 'Research with simulated environments and world models.'],
};
export const NOT_ENABLED = 'Not enabled on this server';
export const NOT_INSTALLED = 'Not installed on this server';
export const NO_MODULES = 'No domain modules are installed on this server. You can add them later.';
export const MODULES_UNREADABLE = 'The modules on this server could not be read. You can still create the project without choosing any and add them later.';
export const GUIDANCE = {
  notInstalled: 'New campaigns cannot use it: its packages are not installed on this server. An operator installs them and restarts the control service.',
  notEnabled: 'New campaigns cannot use it until the owner enables it for this server on the Modules page of Desktop or Remote Web.',
  addLater: 'It can be added here after the owner enables it for this server on the Modules page of Desktop or Remote Web.',
  inactive: 'Campaigns in this project cannot use it until the owner adds it here.',
  trading: 'Open Trading in this project’s workspace to use it.',
  campaigns: 'This app has no separate screen for this module, and adding it starts nothing. To use it, submit a campaign that names it with the API, the command line or an agent. The campaign then appears under Campaigns.',
};
const LEVELS = ['hands_on', 'escalation', 'autonomous'];

/** The installed modules in a GET /modules reply. An unreadable reply offers none. */
export function moduleChoices(reply) {
  const items = Array.isArray(reply?.modules) ? reply.modules : [];
  return items.filter(item => item?.installed === true && typeof item.module_id === 'string').map(item => {
    const [label, description] = Object.hasOwn(MODULES, item.module_id) ? MODULES[item.module_id]
      : [item.module_id, 'A domain module installed on this server.'];
    const available = item.enabled === true;
    return { id: item.module_id, label, description, available, note: available ? '' : NOT_ENABLED };
  });
}

/** The POST /projects body. No module and the hands-on level are the defaults. */
export function projectBody({ name, modules = [], involvementLevel }) {
  return { name, modules: [...modules], involvement_level: LEVELS.includes(involvementLevel) ? involvementLevel : 'hands_on' };
}

/** The modules in a GET /projects/{id}/modules reply. An unreadable reply has none. */
function activeModules(reply) {
  return (Array.isArray(reply?.modules) ? reply.modules : []).filter(item => typeof item?.module_id === 'string');
}
/** Whether the project uses Trading. An unreadable reply means it does not. */
export function projectUsesTrading(reply) {
  return activeModules(reply).some(item => item.module_id === 'tessera.trading');
}
/** One row for each installed module, then those the project uses that the server list lacks. Both
 * replies say whether a module in use is installed and enabled. The project's own reply decides,
 * unless `serverNewer` says that the server list was read after it. */
export function projectModuleRows(serverReply, projectReply, { serverNewer = false } = {}) {
  const active = new Map(activeModules(projectReply).map(item => [item.module_id, item]));
  const listed = moduleChoices(serverReply); const known = new Set(listed.map(choice => choice.id));
  const inUse = (item, installed) => {
    const [choice] = moduleChoices({ modules: [{ ...item, installed: true }] });
    return installed ? choice : { ...choice, available: false, note: NOT_INSTALLED };
  };
  const rows = listed.map(choice => {
    const item = serverNewer ? null : active.get(choice.id);
    return item ? inUse(item, item.installed !== false) : choice;
  });
  const others = [...active.values()].filter(item => !known.has(item.module_id))
    .map(item => inUse(item, !serverNewer && item.installed !== false));
  return [...rows, ...others].map(choice => ({ ...choice, active: active.has(choice.id),
    revision: active.get(choice.id)?.revision ?? null }));
}
/** What the state of a module means for the project and what to do next. */
export function moduleGuidance({ id, active, available, note }) {
  if (note === NOT_INSTALLED) return GUIDANCE.notInstalled;
  if (!available) return active ? GUIDANCE.notEnabled : GUIDANCE.addLater;
  if (!active) return GUIDANCE.inactive;
  return id === 'tessera.trading' ? GUIDANCE.trading : GUIDANCE.campaigns;
}
/** The project's module list after a confirmed change, for when it cannot be read again. */
export function withModuleChange(reply, row) {
  const others = activeModules(reply).filter(item => item.module_id !== row.id);
  return { ...reply, modules: row.active ? others
    : [...others, { module_id: row.id, installed: true, enabled: row.available, revision: 1 }] };
}

/** What the "Module readiness & recent activity" card says for a project that uses Materials
 * science, Robotics or World simulation. Pure: no DOM, no bridge. Replies may be malformed; the
 * result is plain text for the view to write as text.
 */
import { visibleText } from './plan-terms.mjs';

/** How many of the project's newest campaigns one card reads. */
export const PHYSICAL_AI_CAMPAIGNS = 50;
/** For how many of them it reads which module they use. The list does not say, so each needs a read of its own. */
export const PHYSICAL_AI_ATTRIBUTED = 10;
const MODULE_NAMES = { 'tessera.materials': 'Materials science', 'tessera.robotics': 'Robotics', 'tessera.worldsim': 'World simulation' };
const READINESS = {
  ready: ['Ready', 'good'],
  inactive: ['Enabled but not active on this server', 'warn'],
  unconfirmed: ['Enabled; activation not confirmed on this server', 'neutral'],
  notEnabled: ['Not enabled on this server', 'warn'],
  notInstalled: ['Not installed on this server', 'warn'],
  unknown: ['Readiness not reported', 'neutral'],
};
const PROBLEMS = {
  not_installed: 'its packages are not installed',
  digest_mismatch: 'the installed version differs from the approved one',
  registered_digest_mismatch: 'the installed version differs from the one the control service loaded',
  config_invalid: 'its configuration is not valid',
  config_digest_mismatch: 'its configuration differs from the approved one',
};
const STATUS_NAMES = { submitted: 'waiting for approval', running: 'running', paused_delegation_lapsed: 'paused, approval lapsed', stopping: 'stopping',
  cancel_requested: 'cancellation requested', blocked: 'blocked', succeeded: 'succeeded', stopped: 'stopped', failed: 'failed', cancelled: 'cancelled' };
/** Every status falls into one of these groups, in plain words; one this version does not know is the last. */
const GROUPS = [['active', ['running', 'stopping', 'cancel_requested']], ['waiting for approval', ['submitted', 'paused_delegation_lapsed']], ['completed', ['succeeded']],
  ['failed or blocked', ['failed', 'blocked']], ['stopped or cancelled', ['stopped', 'cancelled']], ['in another state', []]];
export const PHYSICAL_AI_TEXT = {
  reading: 'Reading module readiness and recent activity…',
  modulesOld: 'The modules of this project could not be read again, so everything shown here may be out of date.',
  serverOld: 'The module details of this server could not be read again and may be out of date.',
  serverMissing: 'The module details of this server could not be read, so it is not known whether an enabled module is active.',
  activityOld: 'Recent activity could not be read again and may be out of date.',
  activityMissing: 'Recent activity could not be read.',
  empty: 'No campaigns are recorded in this project yet.',
  guidance: 'Submit one with the API, the command line or an agent. It then appears under Campaigns & approvals.',
  scope: 'These are all campaigns of the project, whichever module they use.',
  truncated: 'Older campaigns were not read, so these are not all-time totals.',
  moduleNone: 'No campaigns use this module yet.',
  moduleReading: 'Reading which recent campaigns use this module…',
  moduleTruncated: `Only the ${PHYSICAL_AI_ATTRIBUTED} newest campaigns of the project are checked for their module, so this is not an all-time total.`,
};

const isRecord = value => Boolean(value) && typeof value === 'object' && !Array.isArray(value);
const nameOf = (names, key) => (typeof key === 'string' && Object.hasOwn(names, key) ? names[key] : null);
const words = value => visibleText(value).slice(0, 200);
const shownTime = value => new Date(value).toLocaleString();
const timeText = (value, formatTime) => (typeof value === 'string' && Number.isFinite(Date.parse(value)) ? formatTime(value) : 'not recorded');

/** A refusal that means this identity may not see the data, so no earlier answer may stay. */
export function physicalAiRefused(error) { return [401, 403, 404].includes(error?.httpStatus); }

/** The modules of a GET /projects/{id}/modules reply that this card covers, in a fixed order. */
export function physicalAiModules(reply) {
  const items = Array.isArray(reply?.modules) ? reply.modules : [];
  return Object.keys(MODULE_NAMES).map(id => items.find(item => item?.module_id === id)).filter(Boolean);
}

/** Whether the server's own list says that a module can be used: active, and not disabled or uninstalled. */
function confirmsActive(listed) { return listed?.active === true && listed.enabled !== false && listed.installed !== false; }
/** Readiness from the reported booleans. Without both of them nothing is claimed. Only the server's
 * own list says whether the control service activated an enabled module, so without its word, or
 * when it or the project's list could not be read again (`serverOld`), the module is not called ready. */
function readiness(item, listed, serverOld) {
  if (item.installed === false) return 'notInstalled';
  if (item.enabled === false) return 'notEnabled';
  if (item.installed !== true || item.enabled !== true) return 'unknown';
  if (listed?.enabled === true && listed.active === false) return 'inactive';
  return confirmsActive(listed) && !serverOld ? 'ready' : 'unconfirmed';
}
function checksText(listed) {
  const checks = (Array.isArray(listed?.required_checks) ? listed.required_checks : []).filter(check => typeof check === 'string' && check);
  if (!checks.length) return null;
  const statuses = isRecord(listed.required_check_status) ? listed.required_check_status : {};
  return `Required checks: ${checks.map(check => words(check) + (Object.hasOwn(statuses, check) && statuses[check] === 'unverifiable' ? ' (this server cannot verify it)' : '')).join(', ')}.`;
}
/** Both lists say whether a module is installed and enabled; the one read last is right. */
function newestFacts(item, listed, serverNewer) {
  if (!serverNewer) return item;
  const facts = ['installed', 'enabled'].filter(key => typeof listed?.[key] === 'boolean');
  return { ...item, ...Object.fromEntries(facts.map(key => [key, listed[key]])) };
}
/** One row for each covered module of the project. `serverReply` is GET /modules, or
 * null; `serverOld` says that it is an earlier answer because a later read failed, and
 * `serverNewer` that it was read after the project's list. */
export function physicalAiRows(projectReply, serverReply, { formatTime = shownTime, serverOld = false, serverNewer = false } = {}) {
  const server = Array.isArray(serverReply?.modules) ? serverReply.modules : [];
  return physicalAiModules(projectReply).map(item => {
    const listed = server.find(entry => entry?.module_id === item.module_id);
    const state = readiness(newestFacts(item, listed, serverNewer), listed, serverOld); const [label, tone] = READINESS[state];
    const details = [`Active on this project since: ${timeText(item.activated_at, formatTime)}`];
    if (state === 'inactive') {
      const problem = listed.activation_problem;
      details.push(typeof problem === 'string' && problem ? `Problem: ${nameOf(PROBLEMS, problem) ?? words(problem)}.` : 'The server did not report why.');
    }
    if (['ready', 'inactive', 'unconfirmed'].includes(state)) details.push(checksText(listed));
    return { id: item.module_id, name: MODULE_NAMES[item.module_id], state, readiness: label, tone, details: details.filter(Boolean) };
  });
}

const groupOf = status => (GROUPS.find(([, statuses]) => statuses.includes(status)) ?? GROUPS.at(-1))[0];
/** `2 active · 1 completed`: how many of these campaigns are in each group, without the empty groups. */
function overviewText(campaigns) {
  return GROUPS.map(([group]) => [campaigns.filter(campaign => campaign.group === group).length, group]).filter(([count]) => count).map(([count, group]) => `${count} ${group}`).join(' · ');
}
/** When the control plane last recorded a change of a campaign, or else when it was submitted. */
const changedAt = campaign => [campaign.updated_at, campaign.created_at].find(value => typeof value === 'string' && Number.isFinite(Date.parse(value))) ?? null;
/** The campaign that changed last, or null when none has a usable time. The first, and so newest, one wins a tie. */
function latestOf(campaigns) {
  return campaigns.reduce((latest, campaign) => (campaign.changedAt !== null && (!latest || Date.parse(campaign.changedAt) > Date.parse(latest.changedAt)) ? campaign : latest), null);
}
/** How long before the campaigns were read something happened. Measured to that read and not to now, because the
 * card stays on screen. Null when that is not known or the two clocks disagree. */
function ageText(value, readAt) {
  const minutes = Math.floor((Date.parse(readAt) - Date.parse(value)) / 60000);
  if (!(minutes >= 0)) return null;
  if (!minutes) return 'less than a minute';
  const [count, unit] = minutes < 60 ? [minutes, 'minute'] : minutes < 1440 ? [Math.floor(minutes / 60), 'hour'] : [Math.floor(minutes / 1440), 'day'];
  return `${count} ${unit}${count === 1 ? '' : 's'}`;
}
function latestText(campaigns, readAt, formatTime) {
  const latest = latestOf(campaigns); if (!latest) return 'Latest activity: not recorded';
  const age = ageText(latest.changedAt, readAt);
  return `Latest activity: ${formatTime(latest.changedAt)}${age ? `, ${age} before this was read` : ''} (${latest.status})`;
}

/** The counts of a GET /projects/{id}/campaigns page, newest first, or null for an unusable reply.
 * `readAt` says when the page was read. */
export function summarizeCampaigns(reply, limit = PHYSICAL_AI_CAMPAIGNS, readAt = null) {
  if (!Array.isArray(reply?.campaigns)) return null;
  const found = { total: 0, partial: reply.campaigns.length >= limit || Number.isInteger(reply.next_offset), statuses: [], malformed: 0, newest: null, campaigns: [], readAt };
  const counts = new Map();
  for (const campaign of reply.campaigns) {
    if (!isRecord(campaign) || typeof campaign.id !== 'string' || typeof campaign.status !== 'string' || !campaign.status) { found.malformed += 1; continue; }
    const status = nameOf(STATUS_NAMES, campaign.status) ?? words(campaign.status);
    found.total += 1; found.newest ??= { status, createdAt: campaign.created_at };
    counts.set(status, (counts.get(status) ?? 0) + 1);
    // The digest covers the module that a spec names, so campaigns with the same digest use the same module.
    found.campaigns.push({ id: campaign.id, spec: typeof campaign.spec_digest === 'string' && campaign.spec_digest ? campaign.spec_digest : campaign.id,
      status, group: groupOf(campaign.status), changedAt: changedAt(campaign) });
  }
  const order = Object.values(STATUS_NAMES); const rank = status => (order.includes(status) ? order.indexOf(status) : order.length);
  found.statuses = [...counts].sort(([a], [b]) => rank(a) - rank(b));
  return found;
}
export function activityLines(activity, { formatTime = shownTime } = {}) {
  if (!activity) return [PHYSICAL_AI_TEXT.activityMissing];
  const { total, partial, statuses, malformed, newest, campaigns, readAt } = activity;
  if (!total && !malformed) return [PHYSICAL_AI_TEXT.empty, PHYSICAL_AI_TEXT.guidance];
  return [
    `Campaigns in this project: ${partial ? `at least ${total} (only the newest ${total + malformed} were read)` : total}`,
    partial && PHYSICAL_AI_TEXT.truncated,
    total && `Overview: ${overviewText(campaigns)}`,
    statuses.length && `By status: ${statuses.map(([status, count]) => `${count} ${status}`).join(' · ')}`,
    total && latestText(campaigns, readAt, formatTime),
    newest && `Newest campaign: ${newest.status}, submitted ${timeText(newest.createdAt, formatTime)}`,
    malformed && `${malformed} campaign record(s) could not be recognized and are not counted.`,
    PHYSICAL_AI_TEXT.scope,
  ].filter(Boolean);
}

/** The campaigns whose module the card names: the newest ones of the page. */
const checkedCampaigns = activity => activity.campaigns.slice(0, PHYSICAL_AI_ATTRIBUTED);
/** The campaigns whose module still has to be read, one for each spec. */
export function physicalAiUnattributed({ activity, modules }) {
  const open = activity ? checkedCampaigns(activity).filter(campaign => !Object.hasOwn(modules, campaign.spec)) : [];
  return open.filter((campaign, index) => open.findIndex(other => other.spec === campaign.spec) === index);
}
/** What one module's row says about its own campaigns, and the one that changed last. Only campaigns whose
 * spec was read count, so a campaign is never given to a module because of its name or the project's modules. */
function moduleActivity(moduleId, { activity, modules, attributing, reading }, formatTime) {
  if (!activity) return { lines: [], latest: null };
  const { total, partial, malformed, campaigns, readAt } = activity;
  if (!total) return { lines: malformed || partial ? [] : [PHYSICAL_AI_TEXT.moduleNone], latest: null };
  const checked = checkedCampaigns(activity); const known = checked.filter(campaign => Object.hasOwn(modules, campaign.spec));
  const own = known.filter(campaign => modules[campaign.spec] === moduleId); const unread = checked.length - known.length;
  const older = partial || campaigns.length > checked.length;
  const lines = [
    known.length && `Campaigns that use this module: ${older || unread || malformed ? `${own.length} of the ${known.length} recent campaign${known.length === 1 ? '' : 's'} checked` : own.length}`,
    own.length && `Overview: ${overviewText(own)}`,
    own.length && latestText(own, readAt, formatTime),
    unread && (attributing || reading ? PHYSICAL_AI_TEXT.moduleReading : `The module of ${unread} recent campaign${unread === 1 ? '' : 's'} could not be read.`),
    older && PHYSICAL_AI_TEXT.moduleTruncated,
  ];
  return { lines: lines.filter(Boolean), latest: latestOf(own)?.id ?? own[0]?.id ?? null };
}

/** The card's state after the project's own module list was read, or null when no card is due.
 * `reply` is null when that read failed: an earlier card of the same project then stays, marked old,
 * unless the read was refused. After a failed read, the earlier server list confirms nothing until it is read again.
 * `pending` says that the card's reads that are still open will be used, so their answers are awaited, not missing. */
export function physicalAiStart(previous, reply, error = null, { pending = false } = {}) {
  if (reply) return physicalAiModules(reply).length ? { server: null, activity: null, modules: {}, readAt: null, ...previous, attributing: false, used: reply, usedOld: false, serverNewer: false, serverFailed: Boolean(previous?.serverFailed || previous?.usedOld), reading: true } : null;
  return previous && !physicalAiRefused(error) ? { ...previous, usedOld: true, reading: pending && previous.reading, attributing: pending && previous.attributing } : null;
}
const kept = (result, value, before) => value ?? (physicalAiRefused(result.error) ? null : before);
/** What a server list that was asked for before the project's list was read may still change: it can
 * take a confirmation away but not give one, so such an entry leaves the earlier entry as it was. */
function withdrawnOnly(before, reply) {
  const earlier = id => (before?.modules ?? []).find(entry => entry?.module_id === id);
  return { ...reply, modules: reply.modules.flatMap(entry => {
    const held = earlier(entry?.module_id);
    return confirmsActive(entry) && !confirmsActive(held) ? held ?? [] : [entry];
  }) };
}
/** Whether a server list changes anything that the card shows without one. */
function addsDetails({ used, serverNewer }, server) {
  const rows = list => JSON.stringify(physicalAiRows(used, list, { formatTime: String, serverNewer }));
  return rows(server) !== rows(null);
}
/** The state after any read of the server's module list, `{ value }` or `{ error }`. A failed one keeps
 * the earlier list, marked old, unless it was refused. `older` says that it was asked for before the
 * project's list was read: it can then only withdraw Ready, and the project's list still decides
 * whether a module is installed and enabled. If it then adds nothing to a card without server details, the
 * card still has none, so a failed read after it is not called a failure to read them again. */
export function physicalAiServer(state, server, { older = false } = {}) {
  const modules = Array.isArray(server.value?.modules) ? server.value : null;
  if (modules && older) {
    const next = withdrawnOnly(state.server, modules);
    return { ...state, server: state.server || addsDetails(state, next) ? next : null };
  }
  return { ...state, server: kept(server, modules, state.server), serverFailed: !modules, serverNewer: modules ? true : state.serverNewer };
}
/** The state after the read of the project's campaigns, `{ value }` or `{ error }`. A failed one keeps the
 * earlier counts, marked old, unless it was refused. `readAt` says when it was answered. */
export function physicalAiCampaigns(state, campaigns, readAt = null) {
  const activity = summarizeCampaigns(campaigns.value, PHYSICAL_AI_CAMPAIGNS, readAt);
  return { ...state, activity: kept(campaigns, activity, state.activity), modules: kept(campaigns, activity && state.modules, state.modules) ?? {}, activityFailed: !activity };
}
/** The state after the read of one campaign, `{ value }` or `{ error }`, which names the module in its spec or none.
 * An answer about another campaign, project or spec is not used. A refusal removes what earlier ones said. */
export function physicalAiCampaignModule(state, campaign, projectId, { value, error }) {
  if (physicalAiRefused(error)) return { ...state, modules: {} };
  const named = isRecord(value?.spec) ? value.spec.module_id ?? null : undefined;
  const same = value?.id === campaign.id && value.project_id === projectId && (campaign.spec === campaign.id || value.spec_digest === campaign.spec);
  return same && (named === null || (typeof named === 'string' && named)) ? { ...state, modules: { ...state.modules, [campaign.spec]: named } } : state;
}
/** The state once no more campaigns are read for their module. */
export function physicalAiAttributed(state) { return { ...state, attributing: false }; }
/** The state after both of these reads, each `{ value }` or `{ error }`. A failed one keeps its earlier answer unless
 * it was refused. `server` is null when the state already has this or a newer answer about the server's modules.
 * The read is not complete if the project's modules could not be read again meanwhile. Afterwards the modules of the
 * newest campaigns are read, unless they are known or the campaigns could not be read. */
export function physicalAiFinish(state, server, campaigns, readAt) {
  const next = physicalAiCampaigns(server ? physicalAiServer(state, server) : state, campaigns, readAt);
  return { ...next, reading: false, attributing: !next.activityFailed && physicalAiUnattributed(next).length > 0, readAt: !next.usedOld && !next.serverFailed && !next.activityFailed ? readAt : state.readAt };
}
/** Everything the card shows, as text. Each row also has the lines about its own campaigns and the ID of the one that changed last. */
export function physicalAiView(state, { formatTime = shownTime } = {}) {
  const { used, usedOld, server, serverFailed, serverNewer, activity, activityFailed, reading, readAt } = state;
  const status = reading && !usedOld ? [PHYSICAL_AI_TEXT.reading] : [
    usedOld && PHYSICAL_AI_TEXT.modulesOld,
    reading && PHYSICAL_AI_TEXT.reading,
    !usedOld && serverFailed && (server ? PHYSICAL_AI_TEXT.serverOld : PHYSICAL_AI_TEXT.serverMissing),
    !usedOld && activityFailed && activity && PHYSICAL_AI_TEXT.activityOld,
    readAt && `Last complete read: ${timeText(readAt, formatTime)}.`,
  ];
  return { status: status.filter(Boolean).join(' '), rows: physicalAiRows(used, server, { formatTime, serverOld: Boolean(serverFailed || usedOld), serverNewer })
    .map(row => { const { lines, latest } = moduleActivity(row.id, state, formatTime); return { ...row, campaigns: lines, latestCampaign: latest }; }),
    activity: reading && !activity ? [] : activityLines(activity, { formatTime }) };
}

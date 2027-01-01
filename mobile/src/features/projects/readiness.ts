/** Pure rules of the "Module readiness & recent activity" card, aligned with
 * desktop/physical-ai-overview.mjs. Replies may be malformed; every result is plain text. */
import { isRecentCampaigns } from '../../api/validators';
import { ApiError } from '../../core/errors';
import { isRecord } from '../../core/format';
import { visibleText } from '../plans/model';

/** How many of the project's newest campaigns one card reads. */
export const READINESS_CAMPAIGNS = 50;
/** For how many of them it reads which module they use. The list does not say, so each needs a read of its own. */
export const READINESS_ATTRIBUTED = 10;
const MODULE_NAMES: ReadonlyMap<string, string> = new Map([['tessera.materials', 'Materials science'], ['tessera.robotics', 'Robotics'], ['tessera.worldsim', 'World simulation']]);
export type ReadinessTone = 'good' | 'warn' | 'neutral';
const READINESS = {
  ready: ['Ready', 'good'],
  inactive: ['Enabled but not active on this server', 'warn'],
  unconfirmed: ['Enabled; activation not confirmed on this server', 'neutral'],
  notEnabled: ['Not enabled on this server', 'warn'],
  notInstalled: ['Not installed on this server', 'warn'],
  unknown: ['Readiness not reported', 'neutral'],
} as const satisfies Record<string, readonly [string, ReadinessTone]>;
export type ReadinessState = keyof typeof READINESS;
const PROBLEMS: ReadonlyMap<string, string> = new Map([
  ['not_installed', 'its packages are not installed'],
  ['digest_mismatch', 'the installed version differs from the approved one'],
  ['registered_digest_mismatch', 'the installed version differs from the one the control service loaded'],
  ['config_invalid', 'its configuration is not valid'],
  ['config_digest_mismatch', 'its configuration differs from the approved one'],
]);
const STATUS_NAMES: ReadonlyMap<string, string> = new Map([['submitted', 'waiting for approval'], ['running', 'running'], ['paused_delegation_lapsed', 'paused, approval lapsed'],
  ['stopping', 'stopping'], ['cancel_requested', 'cancellation requested'], ['blocked', 'blocked'], ['succeeded', 'succeeded'], ['stopped', 'stopped'], ['failed', 'failed'], ['cancelled', 'cancelled']]);
/** Every status falls into one of these groups, in plain words; one this version does not know is the last. */
const OTHER_GROUP = 'in another state';
const GROUPS: readonly (readonly [group: string, statuses: readonly string[]])[] = [['active', ['running', 'stopping', 'cancel_requested']], ['waiting for approval', ['submitted', 'paused_delegation_lapsed']],
  ['completed', ['succeeded']], ['failed or blocked', ['failed', 'blocked']], ['stopped or cancelled', ['stopped', 'cancelled']], [OTHER_GROUP, []]];
export const READINESS_TITLE = 'Module readiness & recent activity';
export const READINESS_TEXT = {
  reading: 'Reading module readiness and recent activity…',
  modulesOld: 'The modules of this project could not be read again, so everything shown here may be out of date.',
  serverOld: 'The module details of this server could not be read again and may be out of date.',
  serverMissing: 'The module details of this server could not be read, so it is not known whether an enabled module is active.',
  activityOld: 'Recent activity could not be read again and may be out of date.',
  activityMissing: 'Recent activity could not be read.',
  empty: 'No campaigns are recorded in this project yet.',
  guidance: 'Submit one with the API, the command line or an agent. It then appears under Campaigns.',
  scope: 'These are all campaigns of the project, whichever module they use.',
  truncated: 'Older campaigns were not read, so these are not all-time totals.',
  moduleNone: 'No campaigns use this module yet.',
  moduleReading: 'Reading which recent campaigns use this module…',
  moduleTruncated: `Only the ${READINESS_ATTRIBUTED} newest campaigns of the project are checked for their module, so this is not an all-time total.`,
} as const;

type Item = Record<string, unknown>;
/** One recognized campaign of the page. `spec` is the same for campaigns with the same spec. */
export interface ActivityCampaign { id: string; spec: string; status: string; group: string; changedAt: string | null }
export interface ActivitySummary {
  total: number; partial: boolean; statuses: [status: string, count: number][]; malformed: number; newest: { status: string; createdAt: unknown } | null;
  campaigns: ActivityCampaign[]; /** When the page was read. */ readAt: string | null;
}
/** What the card last read. `used` is the project's module list and `server` the server's own. */
export interface ReadinessCard {
  used: unknown; usedOld: boolean; server: unknown; serverFailed: boolean; serverNewer: boolean;
  activity: ActivitySummary | null; activityFailed: boolean; reading: boolean; readAt: string | null;
  /** The module that each spec read so far names, or null when it names none. */
  modules: ReadonlyMap<string, string | null>;
  /** Whether the modules of the newest campaigns are still being read. */
  attributing: boolean;
  /** Whether that ended because it was cancelled, which is not a failure. */
  attributionCut: boolean;
}
export type Answer = { value: unknown } | { error: unknown };
export interface ReadinessRow { id: string; name: string; state: ReadinessState; readiness: string; tone: ReadinessTone; details: string[] }
/** A row with the lines about the module's own campaigns and the ID of the one that changed last. */
export interface ReadinessModuleRow extends ReadinessRow { campaigns: string[]; latestCampaign: string | null }
export interface ReadinessView { status: string; rows: ReadinessModuleRow[]; activity: string[] }
type FormatTime = (value: string) => string;

const shownTime: FormatTime = value => new Date(value).toLocaleString();
const words = (value: unknown) => visibleText(value).slice(0, 200);
const timeText = (value: unknown, formatTime: FormatTime) => (typeof value === 'string' && Number.isFinite(Date.parse(value)) ? formatTime(value) : 'not recorded');
const moduleList = (reply: unknown): unknown[] | null => (isRecord(reply) && Array.isArray(reply.modules) ? reply.modules : null);
const find = (reply: unknown, id: string) => (moduleList(reply) ?? []).find((item): item is Item => isRecord(item) && item.module_id === id);
const hasStatus = (error: unknown, statuses: readonly number[]) => error instanceof ApiError && error.status !== null && statuses.includes(error.status);
/** This identity may not see the data, so no earlier answer may stay. */
const HIDDEN = [401, 403, 404] as const;
export const readinessHidden = (error: unknown): boolean => hasStatus(error, HIDDEN);
/** A 409 says that the server has the module disabled, which also contradicts the earlier answer. */
const REFUSED = [...HIDDEN, 409] as const;
export const readinessRefused = (error: unknown): boolean => hasStatus(error, REFUSED);

/** The modules of a project's list that this card covers, in a fixed order. */
export function readinessModules(reply: unknown): (Item & { module_id: string })[] {
  return [...MODULE_NAMES.keys()].flatMap(id => { const item = find(reply, id); return item ? [{ ...item, module_id: id }] : []; });
}

/** Only the server's own list says whether the control service activated an enabled module, so without
 * its word, or when either list could not be read again (`serverOld`), the module is not called ready. */
function readiness(item: Item, listed: Item | undefined, serverOld: boolean): ReadinessState {
  if (item.installed === false) return 'notInstalled';
  if (item.enabled === false) return 'notEnabled';
  if (item.installed !== true || item.enabled !== true) return 'unknown';
  if (listed?.enabled === true && listed.active === false) return 'inactive';
  return listed?.active === true && listed.enabled !== false && listed.installed !== false && !serverOld ? 'ready' : 'unconfirmed';
}
function checksText(listed: Item | undefined): string | null {
  const found: unknown[] = Array.isArray(listed?.required_checks) ? listed.required_checks : [];
  const checks = found.filter((check): check is string => typeof check === 'string' && check !== '');
  if (!checks.length) return null;
  const statuses = new Map(isRecord(listed?.required_check_status) ? Object.entries(listed.required_check_status) : []);
  return `Required checks: ${checks.map(check => words(check) + (statuses.get(check) === 'unverifiable' ? ' (this server cannot verify it)' : '')).join(', ')}.`;
}
/** Both lists say whether a module is installed and enabled; the one read last is right. */
function newestFacts(item: Item, listed: Item | undefined, serverNewer: boolean): Item {
  if (!serverNewer || !listed) return item;
  return { ...item, ...Object.fromEntries(['installed', 'enabled'].filter(key => typeof listed[key] === 'boolean').map(key => [key, listed[key]])) };
}
export function readinessRows(used: unknown, server: unknown, { formatTime = shownTime, serverOld = false, serverNewer = false }: { formatTime?: FormatTime; serverOld?: boolean; serverNewer?: boolean } = {}): ReadinessRow[] {
  return readinessModules(used).map(item => {
    const listed = find(server, item.module_id);
    const state = readiness(newestFacts(item, listed, serverNewer), listed, serverOld); const [label, tone] = READINESS[state];
    const details: (string | null)[] = [`Active on this project since: ${timeText(item.activated_at, formatTime)}`];
    if (state === 'inactive') {
      const problem = listed?.activation_problem;
      details.push(typeof problem === 'string' && problem ? `Problem: ${PROBLEMS.get(problem) ?? words(problem)}.` : 'The server did not report why.');
    }
    if (state === 'ready' || state === 'inactive' || state === 'unconfirmed') details.push(checksText(listed));
    return { id: item.module_id, name: MODULE_NAMES.get(item.module_id) ?? item.module_id, state, readiness: label, tone, details: details.filter(line => line !== null) };
  });
}

const groupOf = (status: string): string => GROUPS.find(([, statuses]) => statuses.includes(status))?.[0] ?? OTHER_GROUP;
/** `2 active · 1 completed`: how many of these campaigns are in each group, without the empty groups. */
function overviewText(campaigns: ActivityCampaign[]): string {
  return GROUPS.map(([group]) => [campaigns.filter(campaign => campaign.group === group).length, group] as const).filter(([count]) => count).map(([count, group]) => `${count} ${group}`).join(' · ');
}
/** When the control plane last recorded a change of a campaign, or else when it was submitted. */
const changedAt = (campaign: Item): string | null => [campaign.updated_at, campaign.created_at].find((value): value is string => typeof value === 'string' && Number.isFinite(Date.parse(value))) ?? null;
/** The campaign that changed last, or null when none has a usable time. The first, and so newest, one wins a tie. */
function latestOf(campaigns: ActivityCampaign[]): (ActivityCampaign & { changedAt: string }) | null {
  let latest: (ActivityCampaign & { changedAt: string }) | null = null;
  for (const campaign of campaigns) {
    if (campaign.changedAt !== null && (!latest || Date.parse(campaign.changedAt) > Date.parse(latest.changedAt))) latest = { ...campaign, changedAt: campaign.changedAt };
  }
  return latest;
}
/** How long before the campaigns were read something happened. Measured to that read and not to now, because the
 * card stays on screen. Null when that is not known or the two clocks disagree. */
function ageText(value: string, readAt: string | null): string | null {
  const minutes = readAt === null ? NaN : Math.floor((Date.parse(readAt) - Date.parse(value)) / 60000);
  if (!(minutes >= 0)) return null;
  if (!minutes) return 'less than a minute';
  const [count, unit] = minutes < 60 ? [minutes, 'minute'] : minutes < 1440 ? [Math.floor(minutes / 60), 'hour'] : [Math.floor(minutes / 1440), 'day'];
  return `${count} ${unit}${count === 1 ? '' : 's'}`;
}
function latestText(campaigns: ActivityCampaign[], readAt: string | null, formatTime: FormatTime): string {
  const latest = latestOf(campaigns); if (!latest) return 'Latest activity: not recorded';
  const age = ageText(latest.changedAt, readAt);
  return `Latest activity: ${formatTime(latest.changedAt)}${age ? `, ${age} before this was read` : ''} (${latest.status})`;
}

/** The counts of one page of campaigns, newest first, or null for an unusable reply. `readAt` says when it was read. */
export function summarizeCampaigns(reply: unknown, limit = READINESS_CAMPAIGNS, readAt: string | null = null): ActivitySummary | null {
  if (!isRecentCampaigns(reply)) return null;
  const counts = new Map<string, number>(); const campaigns: ActivityCampaign[] = []; let malformed = 0; let newest: ActivitySummary['newest'] = null;
  for (const campaign of reply.campaigns) {
    if (!isRecord(campaign) || typeof campaign.id !== 'string' || typeof campaign.status !== 'string' || !campaign.status) { malformed++; continue; }
    const status = STATUS_NAMES.get(campaign.status) ?? words(campaign.status);
    newest ??= { status, createdAt: campaign.created_at };
    counts.set(status, (counts.get(status) ?? 0) + 1);
    // The digest covers the module that a spec names, so campaigns with the same digest use the same module.
    campaigns.push({ id: campaign.id, spec: typeof campaign.spec_digest === 'string' && campaign.spec_digest ? campaign.spec_digest : campaign.id,
      status, group: groupOf(campaign.status), changedAt: changedAt(campaign) });
  }
  const order = [...STATUS_NAMES.values()]; const rank = (status: string) => (order.includes(status) ? order.indexOf(status) : order.length);
  return { total: campaigns.length, partial: reply.campaigns.length >= limit || Number.isInteger(reply.next_offset), statuses: [...counts].sort(([a], [b]) => rank(a) - rank(b)), malformed, newest, campaigns, readAt };
}
export function activityLines(activity: ActivitySummary | null, { formatTime = shownTime }: { formatTime?: FormatTime } = {}): string[] {
  if (!activity) return [READINESS_TEXT.activityMissing];
  const { total, partial, statuses, malformed, newest, campaigns, readAt } = activity;
  if (!total && !malformed) return [READINESS_TEXT.empty, READINESS_TEXT.guidance];
  return [
    `Campaigns in this project: ${partial ? `at least ${total} (only the newest ${total + malformed} were read)` : total}`,
    ...(partial ? [READINESS_TEXT.truncated] : []),
    ...(total ? [`Overview: ${overviewText(campaigns)}`, `By status: ${statuses.map(([status, count]) => `${count} ${status}`).join(' · ')}`, latestText(campaigns, readAt, formatTime)] : []),
    ...(newest ? [`Newest campaign: ${newest.status}, submitted ${timeText(newest.createdAt, formatTime)}`] : []),
    ...(malformed ? [`${malformed} campaign record(s) could not be recognized and are not counted.`] : []),
    READINESS_TEXT.scope,
  ];
}

/** The campaigns whose module the card names: the newest ones of the page. */
const checkedCampaigns = (activity: ActivitySummary) => activity.campaigns.slice(0, READINESS_ATTRIBUTED);
/** The campaigns whose module still has to be read, one for each spec. */
export function readinessUnattributed({ activity, modules }: Pick<ReadinessCard, 'activity' | 'modules'>): ActivityCampaign[] {
  const open = activity ? checkedCampaigns(activity).filter(campaign => !modules.has(campaign.spec)) : [];
  return open.filter((campaign, index) => open.findIndex(other => other.spec === campaign.spec) === index);
}
/** What one module's row says about its own campaigns, and the one that changed last. Only campaigns whose
 * spec was read count, so a campaign is never given to a module because of its name or the project's modules. */
function moduleActivity(moduleId: string, { activity, modules, attributing, attributionCut, reading }: ReadinessCard, formatTime: FormatTime): Pick<ReadinessModuleRow, 'campaigns' | 'latestCampaign'> {
  if (!activity) return { campaigns: [], latestCampaign: null };
  const { total, partial, malformed, campaigns, readAt } = activity;
  if (!total) return { campaigns: malformed || partial ? [] : [READINESS_TEXT.moduleNone], latestCampaign: null };
  const checked = checkedCampaigns(activity); const known = checked.filter(campaign => modules.has(campaign.spec));
  const own = known.filter(campaign => modules.get(campaign.spec) === moduleId); const unread = checked.length - known.length;
  const older = partial || campaigns.length > checked.length;
  return { latestCampaign: latestOf(own)?.id ?? own[0]?.id ?? null, campaigns: [
    ...(known.length ? [`Campaigns that use this module: ${older || unread || malformed ? `${own.length} of the ${known.length} recent campaign${known.length === 1 ? '' : 's'} checked` : own.length}`] : []),
    ...(own.length ? [`Overview: ${overviewText(own)}`, latestText(own, readAt, formatTime)] : []),
    ...(unread ? [attributing || reading ? READINESS_TEXT.moduleReading : `The module of ${unread} recent campaign${unread === 1 ? '' : 's'} ${attributionCut ? 'has not been read yet' : 'could not be read'}.`] : []),
    ...(older ? [READINESS_TEXT.moduleTruncated] : []),
  ] };
}

/** The card after the project's own module list was read, or null when no card is due. A failed read
 * keeps an earlier card, marked old, unless this identity may no longer see the list. */
export function readinessStart(previous: ReadinessCard | null, used: Answer): ReadinessCard | null {
  if ('error' in used) return previous && !readinessHidden(used.error) ? { ...previous, usedOld: true, reading: false, attributing: false } : null;
  if (!readinessModules(used.value).length) return null;
  return { server: null, activity: null, activityFailed: false, readAt: null, modules: new Map(), attributionCut: false, ...previous, attributing: false, used: used.value, usedOld: false, serverNewer: false,
    serverFailed: Boolean(previous?.serverFailed || previous?.usedOld), reading: true };
}
const kept = <T>(answer: Answer, value: T | null, before: T | null): T | null => value ?? ('error' in answer && readinessRefused(answer.error) ? null : before);
/** The card after a read of the server's module list. A failed one keeps the earlier list, marked old, unless it was refused. */
export function readinessServer(card: ReadinessCard, answer: Answer): ReadinessCard {
  const value = 'value' in answer && moduleList(answer.value) ? answer.value : null;
  return { ...card, server: kept(answer, value, card.server), serverFailed: value === null, serverNewer: value !== null || card.serverNewer };
}
/** The card after a read of the campaigns. A failed one keeps the earlier counts, marked old, unless it was refused.
 * Afterwards the modules of the newest campaigns are read, unless they are known. `readAt` says when it was answered. */
export function readinessCampaigns(card: ReadinessCard, answer: Answer, readAt: string | null = null): ReadinessCard {
  const activity = 'value' in answer ? summarizeCampaigns(answer.value, READINESS_CAMPAIGNS, readAt) : null;
  const next = { ...card, activity: kept(answer, activity, card.activity), modules: kept(answer, activity && card.modules, card.modules) ?? new Map<string, null>(), activityFailed: !activity };
  return { ...next, attributing: activity !== null && readinessUnattributed(next).length > 0 };
}
/** The card after a read of one campaign, which names the module in its spec or none. An answer about another
 * campaign, project or spec is not used. A refusal removes what earlier ones said. */
export function readinessCampaignModule(card: ReadinessCard, campaign: ActivityCampaign, projectId: string, answer: Answer): ReadinessCard {
  if ('error' in answer) return readinessRefused(answer.error) ? { ...card, modules: new Map() } : card;
  const { value } = answer;
  if (!isRecord(value) || value.id !== campaign.id || value.project_id !== projectId || (campaign.spec !== campaign.id && value.spec_digest !== campaign.spec) || !isRecord(value.spec)) return card;
  const named = value.spec.module_id ?? null;
  return named === null || (typeof named === 'string' && named) ? { ...card, modules: new Map(card.modules).set(campaign.spec, named) } : card;
}
/** The card once no more campaigns are read for their module. `cut` says that this was cancelled. */
export function readinessAttributed(card: ReadinessCard, cut = false): ReadinessCard {
  return { ...card, attributing: false, attributionCut: cut };
}
/** The card once both of these reads are settled. */
export function readinessFinish(card: ReadinessCard, readAt: string): ReadinessCard {
  return { ...card, reading: false, readAt: !card.serverFailed && !card.activityFailed ? readAt : card.readAt };
}
/** The card when one or both of these reads were cancelled. What was answered stays and the notes of the last read stand.
 * A first read that was cut short shows no card, because nothing was confirmed or refuted yet. */
export function readinessInterrupted(before: ReadinessCard | null, card: ReadinessCard, campaignsAnswered: boolean): ReadinessCard | null {
  if (!before) return null;
  // The last read did not get as far as the campaigns, so earlier counts are still possibly out of date.
  // No campaign is read for its module any more. One that was not asked about yet did not fail.
  const open = readinessUnattributed(before); const unasked = readinessUnattributed(card).some(campaign => !open.some(other => other.spec === campaign.spec));
  return { ...card, reading: before.reading, attributing: false, attributionCut: card.attributionCut || unasked, activityFailed: card.activityFailed || (before.usedOld && !campaignsAnswered) };
}
/** Everything the card shows, as text. */
export function readinessView(card: ReadinessCard, { formatTime = shownTime }: { formatTime?: FormatTime } = {}): ReadinessView {
  const { used, usedOld, server, serverFailed, serverNewer, activity, activityFailed, reading, readAt } = card;
  const status = reading ? [READINESS_TEXT.reading] : [
    ...(usedOld ? [READINESS_TEXT.modulesOld] : []),
    ...(!usedOld && serverFailed ? [server ? READINESS_TEXT.serverOld : READINESS_TEXT.serverMissing] : []),
    ...(!usedOld && activityFailed && activity ? [READINESS_TEXT.activityOld] : []),
    ...(readAt ? [`Last complete read: ${timeText(readAt, formatTime)}.`] : []),
  ];
  return { status: status.join(' '), rows: readinessRows(used, server, { formatTime, serverOld: serverFailed || usedOld, serverNewer }).map(row => ({ ...row, ...moduleActivity(row.id, card, formatTime) })),
    activity: reading && !activity ? [] : activityLines(activity, { formatTime }) };
}

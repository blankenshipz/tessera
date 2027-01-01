/** Pure rules of the "Project at a glance" strip, aligned with desktop/project-glance.mjs. Replies may be
 * malformed and hold text from agents or outside services, so only counts, known level and module names and
 * times leave this module. */
import { UserError } from '../../core/errors';
import { isRecord } from '../../core/format';
import type { LevelSummary, OverviewState, PostureSummary } from '../agents/autonomy';
import { countText, summarizeConnections } from '../connectors/hub';
import { mcpAccess } from '../connectors/model';
import { LEVELS, levelName } from '../inbox/model';
import { moduleChoices } from './modules';

/** How many connections one strip reads. */
export const GLANCE_CONNECTIONS = 200;
export const GLANCE_TITLE = 'Project at a glance';
export const GLANCE_TEXT = {
  reading: 'Reading the project summary…',
  refreshing: 'Reading again. What is shown was read earlier.',
  refused: 'The control plane refused a read for this summary, so nothing is shown. Refresh to try again.',
  failed: 'The project summary could not be read. Refresh to retry.',
  empty: 'Nothing is set up or waiting here yet.',
  missing: 'Could not be read.',
  partial: 'Some parts could not be read and are marked. Refresh to retry.',
  sources: 'Some inbox sources could not be read.',
  connectors: 'Connections you can see on this server, not only for this project.',
} as const;

export interface ModulesSummary { names: string[]; other: number; unusable: number }
export interface WaitingSummary { total: number; partial: boolean }
export interface ConnectorsSummary { total: number; active: number; malformed: number; attention: number; partial: boolean }
export interface GlanceSummaries {
  level: Pick<LevelSummary, 'configured' | 'effective'>; modules: ModulesSummary; inbox: WaitingSummary;
  agents: Pick<PostureSummary, 'total' | 'running' | 'waiting' | 'stale' | 'partial'>; connectors: ConnectorsSummary;
}
export type GlancePart = keyof GlanceSummaries;
/** What one finished read found: a summary for each part, or null where its read failed or was not sent. */
export type GlanceAnswers = { [P in GlancePart]: GlanceSummaries[P] | null };
/** Each part as last read; `old` when it could not be read again, null when it never was. */
export type GlanceCard = { [P in GlancePart]: { value: GlanceSummaries[P]; readAt: string; old: boolean } | null };
export interface GlanceTile { name: GlancePart; title: string; value: string; note: string; attention: boolean; target: string | null }
export interface GlanceView { status: string; tiles: GlanceTile[] }

const MODULE_IDS = ['tessera.trading', 'tessera.materials', 'tessera.robotics', 'tessera.worldsim'];
/** The domain modules of the project by name. One this client does not know is only counted. */
export function summarizeModules(reply: unknown): ModulesSummary {
  const items: unknown = isRecord(reply) ? reply.modules : null;
  const usable = (item: unknown): item is Record<string, unknown> & { module_id: string } => isRecord(item) && typeof item.module_id === 'string';
  if (!Array.isArray(items) || !items.every(usable)) throw new UserError('The control plane did not return the modules of this project.');
  const used = new Map(items.map(item => [item.module_id, item]));
  const known = MODULE_IDS.filter(id => used.has(id));
  return { names: moduleChoices({ modules: known.map(id => ({ module_id: id, installed: true })) }).map(choice => choice.label), other: used.size - known.length,
    unusable: [...used.values()].filter(item => item.installed === false || item.enabled === false).length };
}

/** The undecided inbox items of the project, as the server counts them over all pages. */
export function summarizeWaiting(page: unknown): WaitingSummary {
  const total = isRecord(page) && isRecord(page.counts) ? page.counts.total : null;
  if (!isRecord(page) || typeof total !== 'number' || !Number.isSafeInteger(total) || total < 0) throw new UserError('The control plane did not return an inbox count.');
  return { total, partial: Array.isArray(page.sources_unavailable) && page.sources_unavailable.length > 0 };
}

/** The connections to outside services that this identity may see. */
export function summarizeConnectors(reply: unknown): ConnectorsSummary {
  if (!isRecord(reply) || !Array.isArray(reply.connections)) throw new UserError('The control plane did not return MCP connections.');
  const { connections, next_offset: next } = reply;
  // A full page can be the last one. Only a reply that does not say so leaves that open.
  const more = next === undefined ? connections.length >= GLANCE_CONNECTIONS : next !== null;
  const { total, active, malformed, attention } = summarizeConnections(connections, more);
  return { total, active, malformed, attention, partial: more || malformed > 0 };
}

const PARTS: GlancePart[] = ['level', 'modules', 'inbox', 'agents', 'connectors'];
/** The tiles this identity may see. The others are neither read nor shown. */
export function glanceParts(identity: { role: string | null; kind: string | null } | null): GlancePart[] {
  const human = identity?.role === 'human';
  return PARTS.filter(name => name === 'modules' || (name === 'connectors' ? mcpAccess(identity) !== null : human));
}

/** The strip after a read. A failed part keeps its earlier value, marked `old`, or is null when there is none.
 * A cancelled read is never merged. */
export function mergeGlance(previous: GlanceCard | null, answers: GlanceAnswers, readAt: string): GlanceCard {
  const part = <P extends GlancePart>(name: P): GlanceCard[P] => {
    const before: { value: GlanceSummaries[P]; readAt: string; old: boolean } | null = previous?.[name] ?? null; const answer: GlanceSummaries[P] | null = answers[name];
    return (answer ? { value: answer, readAt, old: false } : before && { ...before, old: true }) as GlanceCard[P];
  };
  return { level: part('level'), modules: part('modules'), inbox: part('inbox'), agents: part('agents'), connectors: part('connectors') };
}

const TITLES: Record<GlancePart, string> = { level: 'Involvement level', modules: 'Domain modules', inbox: 'Open escalations', agents: 'Hosted agents', connectors: 'External connectors' };
/** The screen that a tile opens, by its title. The others are not buttons. */
const TARGETS: Partial<Record<GlancePart, string>> = { inbox: 'Inbox & involvement', agents: 'Hosted agents', connectors: 'MCP connectors' };
interface TileText { value: string; attention?: boolean; notes: (string | false)[] }
const rank = (level: string | null) => (LEVELS as readonly (string | null)[]).indexOf(level);
const VIEWS: { [P in GlancePart]: (found: GlanceSummaries[P]) => TileText } = {
  level: ({ configured, effective }) => ({ value: rank(effective) >= 0 ? levelName(effective) : 'Not recognized',
    notes: [configured !== null && rank(effective) >= 0 && rank(configured) > rank(effective) && `Set to ${levelName(configured)}, but lowered.`] }),
  modules: ({ names, other, unusable }) => ({ value: [...names, ...(other ? [`${other} other`] : [])].join(', ') || 'None', attention: unusable > 0,
    notes: [unusable > 0 && `${unusable} cannot be used on this server now.`] }),
  inbox: ({ total, partial }) => ({ value: total ? `${countText(total, partial)} waiting` : partial ? 'None found' : 'Nothing waiting', attention: total > 0,
    notes: [partial && GLANCE_TEXT.sources] }),
  agents: ({ total, running, waiting, stale, partial }) => ({ value: total || partial ? `${countText(running, partial)} running of ${countText(total, partial)}` : 'None', attention: waiting > 0,
    notes: [waiting > 0 && `${countText(waiting, partial)} waiting on an unknown outcome.`, stale > 0 && `${countText(stale, partial)} not reporting lately.`] }),
  connectors: ({ total, active, attention, partial }) => ({ attention: attention > 0, notes: [GLANCE_TEXT.connectors],
    value: total || partial ? [`${countText(active, partial)} active`, ...(attention > 0 ? [`${countText(attention, partial)} ${attention === 1 ? 'needs' : 'need'} attention`] : [])].join(' · ') : 'None' }),
};
const shownTime = (value: string) => new Date(value).toLocaleString();

function tileOf<P extends GlancePart>(card: GlanceCard, name: P, formatTime: (value: string) => string): GlanceTile {
  const base = { name, title: TITLES[name], target: TARGETS[name] ?? null };
  const part: { value: GlanceSummaries[P]; readAt: string; old: boolean } | null = card[name];
  if (!part) return { ...base, value: 'Not known', note: GLANCE_TEXT.missing, attention: true };
  const { value, attention = false, notes } = VIEWS[name](part.value);
  return { ...base, value, attention: attention || part.old,
    note: [part.old && `Read at ${formatTime(part.readAt)}; may be out of date.`, ...notes].filter(Boolean).join(' ') };
}
/** Whether nothing is set up or waiting in the parts that are shown. Every project has a level. */
function isEmpty(card: GlanceCard, names: readonly GlancePart[]): boolean {
  return names.every(name => {
    if (name === 'level') return true;
    if (name === 'modules') return !card.modules?.value.names.length && !card.modules?.value.other;
    return !card[name]?.value.total && !card[name]?.value.partial;
  });
}
/** What the strip says once a read has ended, as plain text. `names` are the parts this identity sees. */
export function glanceView(card: GlanceCard, names: readonly GlancePart[], formatTime = shownTime): GlanceView {
  const found = names.map(name => card[name]).filter(part => part !== null);
  if (!found.length) return { status: GLANCE_TEXT.failed, tiles: [] };
  const tiles = names.map(name => tileOf(card, name, formatTime));
  if (found.length < names.length || found.some(part => part.old)) return { status: GLANCE_TEXT.partial, tiles };
  // The oldest time is the one that holds for all parts.
  const readAt = found.map(part => part.readAt).sort()[0]!;
  return { status: `${isEmpty(card, names) ? `${GLANCE_TEXT.empty} ` : ''}Read at ${formatTime(readAt)}.`, tiles };
}
/** Everything the strip shows. */
export function glanceShown({ card, refused, revisit }: OverviewState<GlanceCard>, names: readonly GlancePart[], formatTime = shownTime): GlanceView {
  if (refused) return { status: GLANCE_TEXT.refused, tiles: [] };
  if (!card) return { status: GLANCE_TEXT.reading, tiles: [] };
  const view = glanceView(card, names, formatTime);
  return revisit ? { ...view, status: view.tiles.length ? GLANCE_TEXT.refreshing : GLANCE_TEXT.reading } : view;
}
/** What a screen reader says for a tile. */
export const glanceLabel = ({ title, value, note, target }: GlanceTile): string => [`${title}: ${value}.`, note, target && `Open ${target}.`].filter(Boolean).join(' ');

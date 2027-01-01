/** Pure rules of the "Memory & context stores" card, aligned with desktop/agent-memory-overview.mjs.
 * src/api/endpoints.ts already leaves out every title, text, file and identifier; this module reads only
 * the counts, kinds and times it names, so nothing else could be shown either. */
import type { AgentContextFacts, AgentMemoryPart } from '../../api/types';
import { UserError } from '../../core/errors';
import { isRecord } from '../../core/format';
import { countText, type OverviewState } from './autonomy';

/** Bounds on what one card reads. The API refuses a longer page. */
export const MEMORY_CONTEXT_PAGE = 40;
export const MEMORY_CONTEXT_PAGES = 5;
/** The reads behind the memory counts: each gives a total, and the first two the newest change. */
export const MEMORY_READS: readonly AgentMemoryPart[] = ['pinned', 'unpinned', 'archived'];

export const MEMORY_TITLE = 'Memory & context stores';
export const MEMORY_INTRO = 'Read-only. It counts what this project’s agents remember and what was shared with external agents. It shows only counts and times, never the contents of memory or shared contexts, and no credentials.';
/** Only here: the phone downloads the shared files with each read, so the card does not follow the refresh interval. */
export const MEMORY_WHEN = 'Read when this screen opens and when you pull it down, not at the refresh interval.';
export const MEMORY_TEXT = {
  reading: 'Reading memory and context stores…',
  refreshing: 'Reading again. What is shown was read earlier.',
  refused: 'The control plane refused a read for this card, so nothing is shown.',
  failed: 'Memory and context stores could not be read. Refresh to retry.',
  empty: 'This project has no memory records and lists no shared contexts.',
  ready: 'Everything on this card was read.',
  inexact: 'Every part answered, but some of it may be incomplete.',
  old: 'This was read earlier and may be out of date.',
  missing: 'Could not be read. Refresh to retry.',
  memory: 'Agents and people wrote these. They are not verified results and grant nothing. Deleted records, and the notes that each host keeps for itself, are not counted.',
  near: 'Active memory is near one of its limits. Past a limit, a new record can be refused until something is archived.',
  changed: 'Records changed while they were read, so these counts may not add up. Refresh to read them again.',
  contexts: 'Text or files that a person released to one external agent. A file whose release was withdrawn is not listed, so it is not counted.',
  more: 'There may be more contexts than were read here. The newest come last, so the latest time is not known.',
} as const;
const KINDS: Record<string, string> = { fact: 'facts', lesson: 'lessons', anti_pattern: 'anti-patterns', preference: 'preferences', hypothesis: 'hypotheses',
  decision: 'decisions', working: 'work in progress', run_summary: 'run summaries', handoff: 'handoffs' };

export interface MemorySummary {
  total: number; active: number; pinned: number; archived: number; closed: number; kinds: Record<string, number>; unnamed: number; max: number | null;
  near: boolean; latest: string | null; undated: boolean; changed: boolean; partial: boolean;
}
export interface ContextPages { contexts: readonly unknown[]; more: boolean }
export interface ContextSummary {
  total: number; texts: number; files: number; public: number; project: number; malformed: number; undated: boolean; more: boolean; latest: string | null; partial: boolean;
}
export interface MemorySummaries { memory: MemorySummary; contexts: ContextSummary }
export type MemoryPart = keyof MemorySummaries;
/** Each part as last read; `old` when it could not be read again, null when it never was. */
export type MemoryCard = { [P in MemoryPart]: { value: MemorySummaries[P]; old: boolean } | null };
/** What one finished read found: a summary for each part, or null where its read failed. */
export type MemoryAnswers = { [P in MemoryPart]: MemorySummaries[P] | null };
export interface MemoryRow { name: MemoryPart; title: string; value: string; details: string[]; warning: string | null }
export type MemoryState = OverviewState<MemoryCard>;

const isCount = (value: unknown): value is number => Number.isSafeInteger(value) && (value as number) >= 0;
const time = (value: unknown): string | null => (typeof value === 'string' && /^[0-9T:.Z+-]{20,40}$/.test(value) && Number.isFinite(Date.parse(value)) ? value : null);
const latest = (values: (string | null)[]) => values.reduce((found, value) => (value && (!found || Date.parse(value) > Date.parse(found)) ? value : found), null);

interface Counts { total: number; active: number; by_kind: Record<string, unknown>; newest_at?: unknown; max_active?: unknown; near_limit?: unknown }
const usable = (reply: unknown): reply is Counts => isRecord(reply) && isCount(reply.total) && isCount(reply.active) && isRecord(reply.by_kind);
/** `replies` maps each of MEMORY_READS to its counts. Any other reply is a failed read. */
export function summarizeMemory(replies: unknown): MemorySummary {
  const { pinned, unpinned, archived } = isRecord(replies) ? replies : {};
  if (!usable(pinned) || !usable(unpinned) || !usable(archived)) throw new UserError('The control plane did not return agent memory counts.');
  const all = [pinned, unpinned, archived]; const total = pinned.total + unpinned.total; const { active } = unpinned;
  const kinds = Object.keys(KINDS).map((kind): [string, unknown] => [kind, Object.hasOwn(unpinned.by_kind, kind) ? unpinned.by_kind[kind] : 0])
    .filter((entry): entry is [string, number] => isCount(entry[1]) && entry[1] > 0);
  const closed = total - active - archived.total;
  // Three reads are not one moment: another write in between shows in the totals.
  const changed = closed < 0 || all.some(reply => reply.active !== active);
  const undated = [pinned, unpinned].some(reply => reply.total > 0 && !time(reply.newest_at));
  return { total, active, pinned: pinned.total, archived: archived.total, closed: Math.max(closed, 0), kinds: Object.fromEntries(kinds),
    unnamed: Math.max(active - kinds.reduce((sum, [, count]) => sum + count, 0), 0), max: isCount(unpinned.max_active) ? unpinned.max_active : null,
    near: all.some(reply => reply.near_limit === true), latest: undated ? null : latest([time(pinned.newest_at), time(unpinned.newest_at)]), undated, changed, partial: changed || undated };
}

/** Read the shared contexts, a bounded number of pages. The list leaves withdrawn files out of a page, so
 * even an empty page need not be the last one: only a null `next_offset` is the end. An older control plane
 * does not send it. Then an empty page stops the read, but there may be more. */
export async function readContextPages(fetchPage: (page: { offset: number; limit: number }) => Promise<AgentContextFacts>, pages = MEMORY_CONTEXT_PAGES): Promise<ContextPages> {
  const contexts: unknown[] = []; let offset = 0;
  for (let page = 0; page < pages; page++) {
    const reply = await fetchPage({ offset, limit: MEMORY_CONTEXT_PAGE });
    if (!isRecord(reply) || !Array.isArray(reply.contexts)) throw new UserError('The control plane did not return shared contexts.');
    contexts.push(...reply.contexts);
    const next = reply.next_offset;
    if (next === null) return { contexts, more: false };
    if (next === undefined && !reply.contexts.length) break;
    offset = next ?? offset + MEMORY_CONTEXT_PAGE;
  }
  return { contexts, more: true };
}
export function summarizeContexts({ contexts, more }: ContextPages): ContextSummary {
  const found = { total: 0, texts: 0, files: 0, public: 0, project: 0, malformed: 0, undated: false }; const times: (string | null)[] = [];
  for (const item of contexts) {
    if (!isRecord(item) || typeof item.artifact !== 'boolean' || (item.classification !== 'public' && item.classification !== 'project')) { found.malformed += 1; continue; }
    found.total += 1; found[item.artifact ? 'files' : 'texts'] += 1; found[item.classification] += 1;
    const at = time(item.created_at); if (at) times.push(at); else found.undated = true;
  }
  // The oldest come first, so a list that was cut short does not hold the newest.
  const partial = more || found.undated || found.malformed > 0;
  return { ...found, more, latest: partial ? null : latest(times), partial };
}

const TITLES: Record<MemoryPart, string> = { memory: 'Durable memory records', contexts: 'Shared context stores' };
export const MEMORY_PARTS = Object.keys(TITLES) as MemoryPart[];

/** The card after a read. A failed part keeps its earlier value, marked `old`, or is null when there
 * is none. A cancelled read is never merged. */
export function mergeMemory(previous: MemoryCard | null, answers: MemoryAnswers): MemoryCard {
  const part = <P extends MemoryPart>(name: P): MemoryCard[P] => {
    const before: { value: MemorySummaries[P]; old: boolean } | null = previous?.[name] ?? null; const answer: MemorySummaries[P] | null = answers[name];
    return (answer ? { value: answer, old: false } : before && { ...before, old: true }) as MemoryCard[P];
  };
  return { memory: part('memory'), contexts: part('contexts') };
}
/** failed: nothing to show. partial: a part is missing or old. inexact: every part answered, but not in
 * full. empty: everything was read in full and there is nothing to count. */
export function memoryState({ memory, contexts }: MemoryCard): 'failed' | 'partial' | 'inexact' | 'empty' | 'ready' {
  if (!memory && !contexts) return 'failed';
  if (!memory || !contexts || memory.old || contexts.old) return 'partial';
  if (memory.value.partial || contexts.value.partial) return 'inexact';
  return !memory.value.total && !contexts.value.total ? 'empty' : 'ready';
}
/** What the status line says once a read has ended. */
export function memoryStatus(card: MemoryCard): string {
  const state = memoryState(card);
  if (state !== 'partial') return MEMORY_TEXT[state];
  const named = (match: (part: MemoryCard[MemoryPart]) => boolean) => MEMORY_PARTS.filter(name => match(card[name])).map(name => TITLES[name]).join(', ');
  const old = named(part => part?.old === true); const missing = named(part => !part);
  return [old && `Could not be read again: ${old}. What is shown for this was read earlier and may be out of date.`,
    missing && `Could not be read: ${missing}. Refresh to retry.`].filter(Boolean).join(' ');
}

interface RowText { value: string; details: (string | false)[] }
function memoryRow(found: MemorySummary): RowText {
  const kinds = [...Object.entries(found.kinds).map(([kind, count]) => `${KINDS[kind]} ${count}`), ...(found.unnamed ? [`other ${found.unnamed}`] : [])];
  return { value: `${found.active} active`, details: [
    found.max !== null && `A project can hold at most ${found.max} active records.`,
    kinds.length > 0 && `Active by kind: ${kinds.join(', ')}.`,
    `Archived or expired: ${found.archived}. Superseded or refuted: ${found.closed}. Pinned by the owner: ${found.pinned}.`,
    found.latest ? `Latest change to a record: ${found.latest}.` : found.total > 0 && 'The time of the latest change was not reported.',
    found.near && MEMORY_TEXT.near, found.changed && MEMORY_TEXT.changed, MEMORY_TEXT.memory] };
}
function contextsRow(found: ContextSummary): RowText {
  const count = (name: 'total' | 'texts' | 'files' | 'public' | 'project') => countText(found[name], found.more || found.malformed > 0);
  return { value: `${count('total')} shared`, details: [
    `Texts: ${count('texts')}. Files: ${count('files')}.`, `Classified public: ${count('public')}. Classified project: ${count('project')}.`,
    found.latest ? `Latest shared: ${found.latest}.` : found.total > 0 && !found.more && 'The time of the latest one is not known.',
    found.more && MEMORY_TEXT.more, found.malformed > 0 && `${found.malformed} context record(s) could not be recognized and are not counted.`, MEMORY_TEXT.contexts] };
}
function rowText(card: MemoryCard, name: MemoryPart): RowText | null {
  switch (name) {
    case 'memory': return card.memory && memoryRow(card.memory.value);
    case 'contexts': return card.contexts && contextsRow(card.contexts.value);
  }
}

/** One row for each part, as plain text. `warning` marks a part that is old or missing. An empty or
 * failed card has no rows, because the status line says it all. */
export function memoryRows(card: MemoryCard): MemoryRow[] {
  if (['failed', 'empty'].includes(memoryState(card))) return [];
  return MEMORY_PARTS.map(name => {
    const text = rowText(card, name);
    if (!text) return { name, title: TITLES[name], value: 'Not known', details: [], warning: MEMORY_TEXT.missing };
    return { name, title: TITLES[name], value: text.value, details: text.details.filter(line => line !== false), warning: card[name]?.old ? MEMORY_TEXT.old : null };
  });
}
/** Everything the card shows, as text. */
export function memoryView({ card, refused, revisit }: MemoryState): { status: string; rows: MemoryRow[] } {
  if (refused) return { status: MEMORY_TEXT.refused, rows: [] };
  if (!card) return { status: MEMORY_TEXT.reading, rows: [] };
  const rows = memoryRows(card);
  return { status: !revisit ? memoryStatus(card) : rows.length ? MEMORY_TEXT.refreshing : MEMORY_TEXT.reading, rows };
}

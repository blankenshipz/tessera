/** Counts and plain-language text for the "Memory & context stores" card of the agents view. Pure: no
 * DOM, no bridge. The bridge already leaves out every title, text, file and identifier; this module
 * reads only the counts, kinds and times it names, so nothing else could be shown either.
 */
import { countText } from './mcp-hub-health.mjs';

/** Bounds on what one card reads. The bridge refuses a longer page. */
export const MEMORY_CONTEXT_PAGE = 40;
export const MEMORY_CONTEXT_PAGES = 5;
/** The reads behind the memory counts: each gives a total, and the first two the newest change. */
export const MEMORY_READS = ['pinned', 'unpinned', 'archived'];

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
};
const KINDS = { fact: 'facts', lesson: 'lessons', anti_pattern: 'anti-patterns', preference: 'preferences', hypothesis: 'hypotheses',
  decision: 'decisions', working: 'work in progress', run_summary: 'run summaries', handoff: 'handoffs' };

const isRecord = value => Boolean(value) && typeof value === 'object' && !Array.isArray(value);
const isCount = value => Number.isSafeInteger(value) && value >= 0;
const time = value => (typeof value === 'string' && /^[0-9T:.Z+-]{20,40}$/.test(value) && Number.isFinite(Date.parse(value)) ? value : null);
const latest = values => values.reduce((found, value) => (value && (!found || Date.parse(value) > Date.parse(found)) ? value : found), null);

/** `replies` maps each of MEMORY_READS to its counts. Any other reply is a failed read. */
export function summarizeMemory(replies) {
  const { pinned, unpinned, archived } = replies ?? {}; const all = [pinned, unpinned, archived];
  if (!all.every(reply => isRecord(reply) && isCount(reply.total) && isCount(reply.active) && isRecord(reply.by_kind))) {
    throw new Error('The control plane did not return agent memory counts.');
  }
  const total = pinned.total + unpinned.total; const { active } = unpinned;
  const kinds = Object.keys(KINDS).map(kind => [kind, Object.hasOwn(unpinned.by_kind, kind) ? unpinned.by_kind[kind] : 0]).filter(([, count]) => isCount(count) && count > 0);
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
export async function readContextPages(fetchPage, pages = MEMORY_CONTEXT_PAGES) {
  const contexts = []; let offset = 0;
  for (let page = 0; page < pages; page++) {
    const reply = await fetchPage({ offset, limit: MEMORY_CONTEXT_PAGE });
    if (!Array.isArray(reply?.contexts)) throw new Error('The control plane did not return shared contexts.');
    contexts.push(...reply.contexts);
    const next = reply.next_offset;
    if (next === null) return { contexts, more: false };
    if (next === undefined && !reply.contexts.length) break;
    offset = next ?? offset + MEMORY_CONTEXT_PAGE;
  }
  return { contexts, more: true };
}
export function summarizeContexts({ contexts, more }) {
  const found = { total: 0, texts: 0, files: 0, public: 0, project: 0, malformed: 0, undated: false }; const times = [];
  for (const item of contexts) {
    if (!isRecord(item) || typeof item.artifact !== 'boolean' || !['public', 'project'].includes(item.classification)) { found.malformed += 1; continue; }
    found.total += 1; found[item.artifact ? 'files' : 'texts'] += 1; found[item.classification] += 1;
    if (time(item.created_at)) times.push(item.created_at); else found.undated = true;
  }
  // The oldest come first, so a list that was cut short does not hold the newest.
  return { ...found, more, latest: more || found.undated || found.malformed ? null : latest(times), partial: more || found.undated || found.malformed > 0 };
}

const TITLES = { memory: 'Durable memory records', contexts: 'Shared context stores' };
export const MEMORY_PARTS = Object.keys(TITLES);

/** The card after a read. A failed part keeps its earlier value, marked `old`, or is null without one. */
export function mergeMemory(previous, fresh) {
  return Object.fromEntries(MEMORY_PARTS.map(name => {
    const before = previous?.[name];
    return [name, fresh[name] ? { value: fresh[name], old: false } : before ? { ...before, old: true } : null];
  }));
}
/** failed: nothing to show. partial: a part is missing or old. inexact: every part answered, but not in
 * full. empty: everything was read in full and there is nothing to count. */
export function memoryState(card) {
  const parts = MEMORY_PARTS.map(name => card?.[name] ?? null);
  if (parts.every(part => !part)) return 'failed';
  if (parts.some(part => !part || part.old)) return 'partial';
  if (parts.some(part => part.value.partial)) return 'inexact';
  return parts.every(part => !part.value.total) ? 'empty' : 'ready';
}
export function memoryStatus(card) {
  const state = memoryState(card);
  if (state !== 'partial') return MEMORY_TEXT[state];
  const named = match => MEMORY_PARTS.filter(name => match(card[name])).map(name => TITLES[name]).join(', ');
  const old = named(part => part?.old); const missing = named(part => !part);
  return [old && `Could not be read again: ${old}. What is shown for this was read earlier and may be out of date.`,
    missing && `Could not be read: ${missing}. Refresh to retry.`].filter(Boolean).join(' ');
}

function memoryRow(found) {
  const kinds = [...Object.entries(found.kinds).map(([kind, count]) => `${KINDS[kind]} ${count}`), ...(found.unnamed ? [`other ${found.unnamed}`] : [])];
  return { value: `${found.active} active`, details: [
    found.max !== null && `A project can hold at most ${found.max} active records.`,
    kinds.length > 0 && `Active by kind: ${kinds.join(', ')}.`,
    `Archived or expired: ${found.archived}. Superseded or refuted: ${found.closed}. Pinned by the owner: ${found.pinned}.`,
    found.latest ? `Latest change to a record: ${found.latest}.` : found.total > 0 && 'The time of the latest change was not reported.',
    found.near && MEMORY_TEXT.near, found.changed && MEMORY_TEXT.changed, MEMORY_TEXT.memory] };
}
function contextsRow(found) {
  const count = name => countText(found[name], found.more || found.malformed > 0);
  return { value: `${count('total')} shared`, details: [
    `Texts: ${count('texts')}. Files: ${count('files')}.`, `Classified public: ${count('public')}. Classified project: ${count('project')}.`,
    found.latest ? `Latest shared: ${found.latest}.` : found.total > 0 && !found.more && 'The time of the latest one is not known.',
    found.more && MEMORY_TEXT.more, found.malformed > 0 && `${found.malformed} context record(s) could not be recognized and are not counted.`, MEMORY_TEXT.contexts] };
}
const ROWS = { memory: memoryRow, contexts: contextsRow };

/** One row for each part, as plain text. `warning` marks a part that is old or missing. An empty or
 * failed card has no rows, because the status line says it all. */
export function memoryRows(card) {
  if (['failed', 'empty'].includes(memoryState(card))) return [];
  return MEMORY_PARTS.map(name => {
    const part = card[name];
    if (!part) return { name, title: TITLES[name], value: 'Not known', details: [], warning: MEMORY_TEXT.missing };
    const { value, details } = ROWS[name](part.value);
    return { name, title: TITLES[name], value, details: details.filter(Boolean), warning: part.old ? MEMORY_TEXT.old : null };
  });
}

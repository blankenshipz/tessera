/** Pure rules of the "Autonomy & guardrails" card, aligned with desktop/agent-autonomy-overview.mjs.
 * Replies may be malformed and hold text that an agent or an outside service wrote. Only counts and
 * the involvement level leave this module, as plain text, so no name, account, argument or secret in
 * a record is ever shown. */
import { ApiError, UserError } from '../../core/errors';
import { isRecord } from '../../core/format';
import { inboxPage, LEVELS, levelLine, levelText, type InboxPage, type Involvement } from '../inbox/model';
import { visibleText } from '../plans/model';
import { agentField, agentWaits, REPORT_STALE_MS, reportWarning } from './model';

/** Bounds on what one card reads. */
export const AUTONOMY_INBOX_PAGE = 200;
export const AUTONOMY_INBOX_PAGES = 5;
export const AUTONOMY_GRANTS = 200;
/** The control plane lists at most this many hosted agents, and does not say when it left some out. */
export const AUTONOMY_AGENTS = 200;

export const AUTONOMY_TITLE = 'Autonomy & guardrails';
export const AUTONOMY_INTRO = 'Read-only. It sums up what may go on without you and what holds it back, and changes nothing.';
export const AUTONOMY_TEXT = {
  reading: 'Reading autonomy and guardrails…',
  refreshing: 'Reading again. What is shown was read earlier.',
  refused: 'The control plane refused a read for this card, so nothing is shown.',
  failed: 'Autonomy and guardrails could not be read. Refresh to retry.',
  empty: 'This project has no hosted agents, no open escalations and no active external MCP grants that you can see.',
  ready: 'Everything on this card was read.',
  atLeast: 'Every part answered, but some counts may be too low.',
  old: 'This was read earlier and may be out of date.',
  missing: 'Could not be read. Refresh to retry.',
  overlap: 'One agent can count in several of these lines, so they do not add up to the total.',
  scope: 'This is the level of the project. A campaign or an agent can have a level of its own.',
  escalations: 'New and seen inbox items that nobody has settled. Snoozed items are left out, as in the inbox count.',
  grants: 'Grants that are neither revoked nor expired. A grant can be used only while its connection is active. An enrolled person sees only the grants they gave.',
} as const;

export interface LevelSummary { configured: string | null; effective: string; downgrades: string[] }
export interface PostureSummary {
  total: number; running: number; paused: number; stopped: number; killed: number; waiting: number; mayWait: number; stale: number;
  malformed: number; capped: boolean; partial: boolean;
}
export interface InboxPages { pages: InboxPage[]; more: boolean }
export interface EscalationSummary { open: number; overdue: number; malformed: number; foreign: number; unavailable: boolean; more: boolean; partial: boolean }
export interface GrantSummary { active: number; expired: number; malformed: number; more: boolean; partial: boolean }
export interface AutonomySummaries { level: LevelSummary; agents: PostureSummary; escalations: EscalationSummary; grants: GrantSummary }
export type AutonomyPart = keyof AutonomySummaries;
/** Each part as last read; `old` when it could not be read again, null when it never was. */
export type AutonomyCard = { [P in AutonomyPart]: { value: AutonomySummaries[P]; old: boolean } | null };
/** What one finished read found: a summary for each part, or null where its read failed. */
export type AutonomyAnswers = { [P in AutonomyPart]: AutonomySummaries[P] | null };
export interface AutonomyRow { name: AutonomyPart; title: string; value: string; details: string[]; warning: string | null }
/** The state of an overview card. `revisit`: the card was closed, so what it shows was not confirmed since
 * it was opened again. */
export interface OverviewState<Card> { card: Card | null; refused: boolean; revisit: boolean }
export type AutonomyState = OverviewState<AutonomyCard>;

const isText = (value: unknown): value is string => typeof value === 'string' && value !== '';
const words = (value: unknown) => visibleText(value).slice(0, 400);
/** A count that says when more may exist. */
export const countText = (count: number, partial: boolean) => (partial ? `at least ${count}` : String(count));

/** This identity may not see the data, so nothing read earlier may stay. */
export const autonomyRefusal = (error: unknown): boolean => error instanceof ApiError && error.status !== null && [401, 403, 404].includes(error.status);

/** The involvement level of exactly this project. Any other reply is a failed read. */
export function summarizeLevel(view: unknown, projectId: string): LevelSummary {
  if (!isRecord(view) || view.project_id !== projectId || !isText(view.effective_level)) {
    throw new UserError('The control plane did not return this project’s involvement level.');
  }
  return { configured: isText(view.configured_level) ? view.configured_level : null, effective: view.effective_level,
    downgrades: Array.isArray(view.downgrades) ? view.downgrades : [] };
}

const optional = (value: unknown, type: 'boolean' | 'string') => value === null || value === undefined || typeof value === type;
const usableAgent = (agent: unknown): agent is { agent: string } => isRecord(agent) && isText(agent.agent) && optional(agent.paused, 'boolean')
  && optional(agent.killed, 'boolean') && optional(agentField(agent, 'state'), 'string');
/** Agents by posture, as their hosts last reported them. The postures overlap: a pause does not stop
 * an open run, and a run can wait while the agent is paused.
 * - running: the reported state is `running`, whatever else holds the agent.
 * - killed: the project kill is active, or the reported state says that it ended the last run.
 * - paused: paused and not killed, because the kill takes precedence as in the agent list.
 * - stopped: the last run was stopped by a person or a safety limit, and the agent is not killed.
 * - waiting: a run waits for an unknown outcome. mayWait: a run may, but the host did not say why. */
export function summarizePostures(reply: unknown, now: number): PostureSummary {
  if (!isRecord(reply) || !Array.isArray(reply.agents)) throw new UserError('The control plane did not return hosted agents.');
  const found = { total: 0, running: 0, paused: 0, stopped: 0, killed: 0, waiting: 0, mayWait: 0, stale: 0, malformed: 0 };
  for (const agent of reply.agents as unknown[]) {
    if (!usableAgent(agent)) { found.malformed += 1; continue; }
    const state = agentField(agent, 'state'); const waits = new Set(agentWaits(agent).map(wait => wait.key));
    found.total += 1;
    if (state === 'running') found.running += 1;
    if (waits.has('killed')) found.killed += 1;
    else {
      if (waits.has('paused')) found.paused += 1;
      if (state === 'stopped') found.stopped += 1;
    }
    if (waits.has('waiting_outcome')) found.waiting += 1;
    else if (waits.has('parked_unknown') || waits.has('parked_unreported')) found.mayWait += 1;
    if (reportWarning(agent, now)) found.stale += 1;
  }
  const capped = reply.agents.length >= AUTONOMY_AGENTS;
  return { ...found, capped, partial: found.malformed > 0 || capped };
}

/** Read the inbox of one project, a bounded number of pages. `more`: items remain unread. */
export async function readInboxPages(fetchPage: (cursor: string | null) => Promise<InboxPage>, pages = AUTONOMY_INBOX_PAGES): Promise<InboxPages> {
  const found: InboxPage[] = []; let cursor: string | null = null;
  for (let page = 0; page < pages; page++) {
    const response: InboxPage = inboxPage(await fetchPage(cursor));
    found.push(response); cursor = response.next_cursor;
    if (cursor === null) return { pages: found, more: false };
  }
  return { pages: found, more: true };
}
/** The undecided items of the project: `open` and `acknowledged`, each once. An item that moved
 * between two pages while they were read is not counted twice. */
export function summarizeEscalations({ pages, more }: InboxPages, projectId: string): EscalationSummary {
  const found = { open: 0, overdue: 0, malformed: 0, foreign: 0, unavailable: false }; const seen = new Set<string>();
  for (const page of pages) {
    if (page.sources_unavailable.length) found.unavailable = true;
    for (const item of page.items as unknown[]) {
      if (!isRecord(item) || !isText(item.item_id) || !isText(item.state) || !['open', 'acknowledged', 'snoozed', 'closed'].includes(item.state)) { found.malformed += 1; continue; }
      if (seen.has(item.item_id)) continue;
      seen.add(item.item_id);
      if (item.project_id !== undefined && item.project_id !== projectId) { found.foreign += 1; continue; }
      if (!['open', 'acknowledged'].includes(item.state)) continue;
      found.open += 1; if (item.overdue === true) found.overdue += 1;
    }
  }
  return { ...found, more, partial: more || found.unavailable || found.malformed > 0 };
}

/** Active grants, with those past their expiry counted apart: they allow nothing. */
export function summarizeProjectGrants(reply: unknown, now: number): GrantSummary {
  if (!isRecord(reply) || !Array.isArray(reply.grants)) throw new UserError('The control plane did not return MCP grants.');
  const found = { active: 0, expired: 0, malformed: 0 };
  for (const grant of reply.grants as unknown[]) {
    if (!isRecord(grant) || !isText(grant.connection_id) || (grant.status !== undefined && grant.status !== 'active')) found.malformed += 1;
    else if (grant.expired === true || Date.parse(String(grant.expires_at)) <= now) found.expired += 1;
    else found.active += 1;
  }
  // A full page can be the last one. Only a reply that does not say so leaves that open.
  const more = reply.next_offset === undefined ? reply.grants.length >= AUTONOMY_GRANTS : reply.next_offset !== null;
  return { ...found, more, partial: more || found.malformed > 0 };
}

const TITLES: Record<AutonomyPart, string> = { level: 'Involvement level', agents: 'Hosted agents', escalations: 'Open escalations', grants: 'Active external MCP grants' };
export const AUTONOMY_PARTS = Object.keys(TITLES) as AutonomyPart[];

/** The card after a read. A failed part keeps its earlier value, marked `old`, or is null when there
 * is none. A cancelled read is never merged. */
export function mergeAutonomy(previous: AutonomyCard | null, answers: AutonomyAnswers): AutonomyCard {
  const part = <P extends AutonomyPart>(name: P): AutonomyCard[P] => {
    const before: { value: AutonomySummaries[P]; old: boolean } | null = previous?.[name] ?? null; const answer: AutonomySummaries[P] | null = answers[name];
    return (answer ? { value: answer, old: false } : before && { ...before, old: true }) as AutonomyCard[P];
  };
  return { level: part('level'), agents: part('agents'), escalations: part('escalations'), grants: part('grants') };
}
/** failed: nothing to show. partial: a part is missing or old. atLeast: every part answered, but a
 * count may be too low. empty: everything was read in full and there is nothing to count. */
export function autonomyState(card: AutonomyCard): 'failed' | 'partial' | 'atLeast' | 'empty' | 'ready' {
  const { level, agents, escalations, grants } = card;
  if (!level && !agents && !escalations && !grants) return 'failed';
  if (!level || !agents || !escalations || !grants || level.old || agents.old || escalations.old || grants.old) return 'partial';
  if (agents.value.partial || escalations.value.partial || grants.value.partial) return 'atLeast';
  const nothing = !agents.value.total && !escalations.value.open && !escalations.value.foreign && !grants.value.active && !grants.value.expired;
  return nothing ? 'empty' : 'ready';
}
/** What the status line says once a read has ended. */
export function autonomyStatus(card: AutonomyCard): string {
  const state = autonomyState(card);
  if (state !== 'partial') return AUTONOMY_TEXT[state];
  const named = (match: (part: AutonomyCard[AutonomyPart]) => boolean) => AUTONOMY_PARTS.filter(name => match(card[name])).map(name => TITLES[name]).join(', ');
  const old = named(part => part?.old === true); const missing = named(part => !part);
  return [old && `Could not be read again: ${old}. What is shown for this was read earlier and may be out of date.`,
    missing && `Could not be read: ${missing}. Refresh to retry.`].filter(Boolean).join(' ');
}

interface RowText { value: string; details: (string | false)[] }
function levelRow({ configured, effective, downgrades }: LevelSummary): RowText {
  const view: Involvement = { project_id: '', configured_level: configured, effective_level: effective, downgrades, scopes: [] };
  const rank = (level: string | null) => (LEVELS as readonly (string | null)[]).indexOf(level);
  const lowered = rank(effective) >= 0 && rank(configured) > rank(effective);
  return { value: words(levelLine(view)), details: [words(levelText(effective)),
    !configured && !downgrades.length && 'No level is set for this project.',
    lowered && !downgrades.length && `The project is set to a higher level. ${words(levelText(configured))} Why it was lowered was not reported.`,
    AUTONOMY_TEXT.scope] };
}
function agentsRow(found: PostureSummary): RowText {
  const { total, malformed, partial, capped } = found;
  const count = (name: 'running' | 'paused' | 'stopped' | 'killed' | 'waiting' | 'mayWait') => countText(found[name], partial);
  if (!total && !partial) return { value: 'None', details: ['No hosted agent has reported or been addressed in this project.'] };
  return { value: `${countText(total, partial)} in this project`, details: [
    `Running: ${count('running')}. The host last reported a run at work; a pause does not stop it.`,
    `Paused: ${count('paused')}. No new run starts.`,
    `Stopped: ${count('stopped')}. A person or a safety limit stopped the last run; a new one may start.`,
    `Killed: ${count('killed')}. The project kill is active or ended the last run. These are not counted as paused or stopped.`,
    `Waiting on an unknown outcome: ${count('waiting')}. A sent request may or may not have taken effect.`,
    found.mayWait > 0 && `May be waiting on an unknown outcome: ${count('mayWait')} more. The host did not report why a run waits.`,
    AUTONOMY_TEXT.overlap,
    found.stale > 0 && `${found.stale} agent(s) have not reported for more than ${REPORT_STALE_MS / 60000} minutes, or never did, so what they do now may differ.`,
    malformed > 0 && `${malformed} agent record(s) could not be recognized and are not counted.`,
    capped && `The control plane lists at most ${AUTONOMY_AGENTS} agents, so there may be more.`] };
}
function escalationsRow({ open, overdue, malformed, foreign, unavailable, more, partial }: EscalationSummary): RowText {
  return { value: `${countText(open, partial)} waiting for you`, details: [
    overdue > 0 && `Overdue: ${countText(overdue, partial)}.`, AUTONOMY_TEXT.escalations,
    more && 'There are more items than were read here. Open the inbox to see them.',
    unavailable && 'Some sources of the inbox could not be read, so items may be missing.',
    malformed > 0 && `${malformed} item(s) could not be recognized and are not counted.`,
    foreign > 0 && `${foreign} item(s) do not belong to this project and are not counted.`] };
}
function grantsRow({ active, expired, malformed, more, partial }: GrantSummary): RowText {
  return { value: countText(active, partial), details: [
    expired > 0 && `Expired but still listed: ${countText(expired, partial)}. They allow nothing.`, AUTONOMY_TEXT.grants,
    more && 'There are more grants than were read here.',
    malformed > 0 && `${malformed} grant record(s) could not be recognized and are not counted.`] };
}
function rowText(card: AutonomyCard, name: AutonomyPart): RowText | null {
  switch (name) {
    case 'level': return card.level && levelRow(card.level.value);
    case 'agents': return card.agents && agentsRow(card.agents.value);
    case 'escalations': return card.escalations && escalationsRow(card.escalations.value);
    case 'grants': return card.grants && grantsRow(card.grants.value);
  }
}

/** One row for each part, as plain text. `warning` marks a part that is old or missing. An empty
 * project shows only its level and its grants, because the status line says the rest and the grants
 * row says whose grants are counted; a failed card has no rows. */
export function autonomyRows(card: AutonomyCard): AutonomyRow[] {
  const state = autonomyState(card);
  if (state === 'failed') return [];
  return (state === 'empty' ? ['level', 'grants'] as const : AUTONOMY_PARTS).map(name => {
    const text = rowText(card, name);
    if (!text) return { name, title: TITLES[name], value: 'Not known', details: [], warning: AUTONOMY_TEXT.missing };
    return { name, title: TITLES[name], value: text.value, details: text.details.filter(line => line !== false), warning: card[name]?.old ? AUTONOMY_TEXT.old : null };
  });
}
/** Everything the card shows, as text. */
export function autonomyView({ card, refused, revisit }: AutonomyState): { status: string; rows: AutonomyRow[] } {
  if (refused) return { status: AUTONOMY_TEXT.refused, rows: [] };
  if (!card) return { status: AUTONOMY_TEXT.reading, rows: [] };
  const rows = autonomyRows(card);
  return { status: !revisit ? autonomyStatus(card) : rows.length ? AUTONOMY_TEXT.refreshing : AUTONOMY_TEXT.reading, rows };
}

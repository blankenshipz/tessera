/** Pure rules of the "MCP Connector Hub" card and its "Needs attention" filter, aligned with
 * desktop/mcp-hub-health.mjs. Records come from third parties and may be malformed. Only counts and
 * the four named fields of an expired grant leave this module, so no secret, token or argument in a
 * record is ever kept for display. */
import { ApiError, UserError } from '../../core/errors';
import { isRecord } from '../../core/format';
import { agentField, agentWaits, reportWarning } from '../agents/model';
import { upstream } from './model';

/** The control plane lists at most this many hosted agents, and does not say when it left some out. */
export const HUB_AGENTS = 200;
/** Newest calls with an unknown outcome that one overview reads. */
export const HUB_CALLS = 200;
/** Expired grants listed by name; the count covers all that were read. */
export const HUB_LISTED = 20;

export const HUB_TITLE = 'MCP Connector Hub: health and status';
export const HUB_INTRO = 'Read-only. It counts what you may see, and changes nothing.';
export const HUB_TEXT = {
  reading: 'Reading the overview…',
  refreshing: 'Reading again. What is shown was read earlier.',
  refused: 'The control plane refused a read for this overview, so nothing is shown.',
  failed: 'The overview could not be read. Refresh to retry.',
  empty: 'No connectors or connections yet.',
  emptyPerson: 'No connections that you can see.',
  ready: 'Everything on this overview was read.',
  atLeast: 'Every part answered, but some counts may be too low or some records were not recognized.',
  partial: 'Some parts could not be read or refreshed. Refresh to retry.',
  old: 'This was read earlier and may be out of date.',
  missing: 'Could not be read. This does not mean that there are none.',
  changed: 'Something was changed in this app, or may have been, since the last full read. Refresh to count it.',
  ownerOnly: 'Connectors and the call audit are shown only to the instance owner.',
  noProject: 'Select a project to count its grants, waiting runs and calls.',
  health: 'Agents cannot use a connector that is a draft or quarantined. A degraded one allows reads only.',
  pending: 'A connection that is not finished or not yet confirmed gives no access.',
  usable: 'A grant can be used only while its connection is active.',
  expired: 'A grant past its expiry allows nothing. It stays listed until it is revoked.',
  waiting: 'A run sent a request that can change something, and no definite answer came back. Check the outside service or the campaign list before you ask for the same work again. There is nothing to approve here.',
  unknown: 'An external tool call was sent, but no definite answer was recorded. It may have taken effect. Check the outside service, and do not repeat the call before you have.',
} as const;

export interface ConnectorCounts { total: number; active: number; draft: number; degraded: number; quarantined: number; revoked: number; other: number; malformed: number; failedTest: number; attention: number }
export interface ConnectionCounts { total: number; active: number; pending: number; reauth: number; revoked: number; malformed: number; toConfirm: number; stopped: number; partial: boolean; attention: number }
export interface ExpiredGrant { grantId: string | null; agent: string | null; connectorId: string | null; expiresAt: string | null }
export interface GrantCounts { active: number; expired: number; malformed: number; partial: boolean; items: ExpiredGrant[] }
export interface RunCounts { agents: number; waitingAgents: number; waitingRuns: number; unclear: number; stale: number; malformed: number; partial: boolean }
export interface CallCounts { count: number; malformed: number; partial: boolean }
export interface HubSummaries { connectors: ConnectorCounts; connections: ConnectionCounts; grants: GrantCounts; runs: RunCounts; calls: CallCounts }
export type HubPart = keyof HubSummaries;
/** What one finished read found: a summary for each part, or null where its read failed. */
export type HubAnswers = { [P in HubPart]: HubSummaries[P] | null };
/** What this read was able to ask for. The connectors and the call audit are owner routes. */
export interface HubReach { owner: boolean; project: boolean }
/** Each part as last read; `old` when it could not be read again, null when it never was. */
export type HubParts = { [P in HubPart]: { value: HubSummaries[P]; old: boolean } | null };
export interface HubCard { reach: HubReach; parts: HubParts }
/** `revisit`: the screen was closed, so the card was not confirmed since it was opened again.
 * `changed`: a command was sent from this app after the last full read began. */
export interface HubState { card: HubCard | null; refused: boolean; revisit: boolean; changed: boolean; attentionOnly: boolean }
export const HUB_START: HubState = { card: null, refused: false, revisit: false, changed: false, attentionOnly: false };

const id = (value: unknown): string | null => (typeof value === 'string' && value ? value : null);
export const countText = (count: number, partial: boolean) => (partial ? `at least ${count}` : String(count));

/** This identity may not see the data, so nothing read earlier may stay. */
export const hubRefusal = (error: unknown): boolean => error instanceof ApiError && error.status !== null && [401, 403, 404].includes(error.status);

const CONNECTOR_STATES = { draft: 'draft', pending_admission: 'draft', active: 'active', degraded: 'degraded', quarantined: 'quarantined' } as const;
/** What is wrong with a connector, in fixed words, or null. A draft is unfinished, not unhealthy. */
export function connectorNeed(record: unknown): string | null {
  if (!isRecord(record) || !id(record.connector_id) || !id(record.state) || record.state === 'revoked') return null;
  const handshake = record.last_handshake;
  return [record.state === 'quarantined' && 'quarantined, so agents cannot use it', record.state === 'degraded' && 'degraded, so agents can only read',
    isRecord(handshake) && handshake.ok === false && 'the last test failed'].filter(Boolean).join('; ') || null;
}
export function summarizeConnectors(records: readonly unknown[]): ConnectorCounts {
  const found = { total: 0, active: 0, draft: 0, degraded: 0, quarantined: 0, revoked: 0, other: 0, malformed: 0, failedTest: 0, attention: 0 };
  for (const record of records) {
    found.total += 1;
    const state = isRecord(record) && id(record.connector_id) ? id(record.state) : null;
    if (!isRecord(record) || !state) { found.malformed += 1; continue; }
    if (state === 'revoked') { found.revoked += 1; continue; }
    found[Object.hasOwn(CONNECTOR_STATES, state) ? CONNECTOR_STATES[state as keyof typeof CONNECTOR_STATES] : 'other'] += 1;
    if (isRecord(record.last_handshake) && record.last_handshake.ok === false) found.failedTest += 1;
    if (connectorNeed(record)) found.attention += 1;
  }
  return found;
}

const CONNECTION_STATES = { active: 'active', pending: 'pending', reauth_required: 'reauth', revoked: 'revoked' } as const;
type ConnectionStatus = (typeof CONNECTION_STATES)[keyof typeof CONNECTION_STATES] | 'malformed';
export function connectionStatus(record: unknown): ConnectionStatus {
  if (!isRecord(record) || !id(record.connection_id) || !id(record.connector_id) || typeof record.state !== 'string' || !Object.hasOwn(CONNECTION_STATES, record.state)) return 'malformed';
  return CONNECTION_STATES[record.state as keyof typeof CONNECTION_STATES];
}
/** Whether a finished sign-in waits for this person's confirmation. */
const confirming = (record: unknown) => isRecord(record) && record.state !== 'revoked' && isRecord(record.pending_flow);
/** What a connection needs from a person, in fixed words, or null. A record that cannot be judged is
 * null here and counted as unrecognized. */
export function connectionNeed(record: unknown): string | null {
  const status = connectionStatus(record); const waits = confirming(record);
  if (status === 'malformed' || status === 'revoked' || (status === 'active' && !waits)) return null;
  const text = { active: 'active', pending: 'not finished or not yet confirmed', reauth: 'needs sign-in again' }[status];
  if (!waits) return text;
  return status === 'reauth' ? `${text}; access has stopped until you confirm the account` : `${text}; a finished sign-in waits for your confirmation`;
}
export function summarizeConnections(records: readonly unknown[], partial: boolean): ConnectionCounts {
  const found = { total: 0, active: 0, pending: 0, reauth: 0, revoked: 0, malformed: 0, toConfirm: 0, stopped: 0, partial, attention: 0 };
  for (const record of records) {
    const status = connectionStatus(record); found.total += 1; found[status] += 1;
    if (connectionNeed(record)) found.attention += 1;
    if (status === 'malformed' || !confirming(record)) continue;
    found.toConfirm += 1; if (status === 'reauth') found.stopped += 1;
  }
  return found;
}

/** Grants that are not revoked, with those past their expiry counted apart. A grant that two pages
 * both hold, because one was added between them, counts once. */
export function summarizeGrants(records: readonly unknown[], partial: boolean, now: number): GrantCounts {
  const found: GrantCounts = { active: 0, expired: 0, malformed: 0, partial, items: [] }; const seen = new Set<string>();
  for (const grant of records) {
    if (!isRecord(grant) || !id(grant.connection_id) || (grant.status !== undefined && grant.status !== 'active')) { found.malformed += 1; continue; }
    const grantId = id(grant.grant_id);
    if (grantId) { if (seen.has(grantId)) continue; seen.add(grantId); }
    if (grant.expired !== true && !(Date.parse(String(grant.expires_at)) <= now)) { found.active += 1; continue; }
    found.expired += 1;
    if (found.items.length < HUB_LISTED) found.items.push({ grantId, agent: id(grant.agent_principal_id), connectorId: id(grant.connector_id), expiresAt: id(grant.expires_at) });
  }
  return found;
}

/** Agents with a run that waits for an unknown outcome, or that may. */
export function summarizeRuns(reply: unknown, now: number): RunCounts {
  if (!isRecord(reply) || !Array.isArray(reply.agents)) throw new UserError('The control plane did not return hosted agents.');
  const found = { agents: 0, waitingAgents: 0, waitingRuns: 0, unclear: 0, stale: 0, malformed: 0, partial: reply.agents.length >= HUB_AGENTS };
  for (const agent of reply.agents as unknown[]) {
    if (!isRecord(agent) || !id(agent.agent)) { found.malformed += 1; continue; }
    found.agents += 1;
    const waits = agentWaits(agent); const wait = waits.find(item => item.key === 'waiting_outcome');
    if (wait) { found.waitingAgents += 1; found.waitingRuns += wait.runs; }
    if (waits.some(item => ['parked_unknown', 'parked_unreported'].includes(item.key))) found.unclear += 1;
    if (reportWarning(agent, now)) found.stale += 1;
  }
  return found;
}

/** Calls with an unknown outcome among the audit rows read. */
export function summarizeCalls(reply: unknown): CallCounts {
  if (!isRecord(reply) || !Array.isArray(reply.calls)) throw new UserError('The control plane did not return MCP calls.');
  const found = { count: 0, malformed: 0 };
  for (const call of reply.calls as unknown[]) {
    if (!isRecord(call) || !id(call.outcome)) found.malformed += 1; else if (call.outcome === 'outcome_unknown') found.count += 1;
  }
  // A full page can be the last one. Only a reply that does not say so leaves that open.
  return { ...found, partial: reply.next_offset === undefined ? reply.calls.length >= HUB_CALLS : reply.next_offset !== null };
}

const NAMES: Record<HubPart, string> = { connectors: 'connectors', connections: 'connections', grants: 'grants', runs: 'hosted agents', calls: 'call audit' };
const TITLES: Record<HubPart, string> = { connectors: 'Connectors', connections: 'Connections', grants: 'Grants in this project', runs: 'Runs waiting for an unknown outcome', calls: 'Calls with an unknown outcome' };
const PARTS = Object.keys(NAMES) as HubPart[];
/** The parts that this identity can read here. */
export function hubParts({ owner, project }: HubReach): HubPart[] {
  return PARTS.filter(name => (name === 'connections' || (name === 'connectors' ? owner : name === 'calls' ? owner && project : project)));
}

/** The card after a read. A failed part keeps its earlier value, marked `old`, or is null when there
 * is none. A cancelled read is never merged. */
export function mergeHub(previous: HubCard | null, answers: HubAnswers, reach: HubReach): HubCard {
  const part = <P extends HubPart>(name: P): HubParts[P] => {
    const before: { value: HubSummaries[P]; old: boolean } | null = previous?.parts[name] ?? null; const answer: HubSummaries[P] | null = answers[name];
    return (answer ? { value: answer, old: false } : before && { ...before, old: true }) as HubParts[P];
  };
  return { reach, parts: { connectors: part('connectors'), connections: part('connections'), grants: part('grants'), runs: part('runs'), calls: part('calls') } };
}
/** Whether every part that can be read here was read by the last read. */
export const hubCurrent = ({ reach, parts }: HubCard): boolean => hubParts(reach).every(name => parts[name]?.old === false);

/** Why more may exist, or need a person, than one part shows. */
function partGaps(parts: HubParts, name: HubPart): string[] {
  const { connectors, connections, grants, runs, calls } = parts;
  const lines: (string | false)[] = []; const odd = (count: number, what: string) => count > 0 && `${count} ${what} record(s) could not be recognized, so they were not checked.`;
  if (name === 'connectors' && connectors) lines.push(odd(connectors.value.malformed + connectors.value.other, 'connector'));
  if (name === 'connections' && connections) lines.push(connections.value.partial && 'There are more connections than were read.', odd(connections.value.malformed, 'connection'));
  if (name === 'grants' && grants) lines.push(grants.value.partial && 'There are more grants than were read.', odd(grants.value.malformed, 'grant'));
  if (name === 'runs' && runs) {
    lines.push(runs.value.partial && `Only the first ${HUB_AGENTS} hosted agents can be read.`, odd(runs.value.malformed, 'agent'),
      runs.value.unclear > 0 && `${runs.value.unclear} agent(s) have a wait that was not explained.`,
      runs.value.stale > 0 && `${runs.value.stale} agent(s) have not reported lately, or never did.`);
  }
  if (name === 'calls' && calls) lines.push(calls.value.partial && 'Only the newest records of the call audit were read.', odd(calls.value.malformed, 'audit'));
  return lines.filter(line => line !== false);
}
const reachGaps = ({ owner, project }: HubReach): string[] => [...(owner ? [] : [HUB_TEXT.ownerOnly]), ...(project ? [] : [HUB_TEXT.noProject])];

export interface HubAttention { counts: Record<HubPart, number>; count: number; known: boolean; gaps: string[] }
/** Everything that needs a person, with `gaps`: why more may need one than was found. Only without a
 * gap does a count of zero mean that nothing does. */
export function hubAttention({ card, changed, revisit }: Pick<HubState, 'card' | 'changed' | 'revisit'>): HubAttention {
  const parts = card?.parts; const names = card ? hubParts(card.reach) : [];
  const counts = { connectors: parts?.connectors?.value.attention ?? 0, connections: parts?.connections?.value.attention ?? 0, grants: parts?.grants?.value.expired ?? 0,
    runs: parts?.runs?.value.waitingRuns ?? 0, calls: parts?.calls?.value.count ?? 0 };
  const gaps = card ? [...names.flatMap(name => {
    const part = card.parts[name];
    return part ? [...(part.old ? [`The ${NAMES[name]} could not be refreshed and may be out of date.`] : []), ...partGaps(card.parts, name)] : [`The ${NAMES[name]} could not be read.`];
  }), ...reachGaps(card.reach)] : [];
  if (card && changed) gaps.push(HUB_TEXT.changed);
  if (card && revisit) gaps.push(HUB_TEXT.old);
  return { counts, count: Object.values(counts).reduce((sum, value) => sum + value, 0), known: names.some(name => card!.parts[name]), gaps };
}
/** The label of the filter button. A count that may leave something out says so. */
export function attentionLabel({ count, known, gaps }: HubAttention): string {
  return `Needs attention (${!known ? 'not known' : gaps.length ? `${count} found, incomplete` : count})`;
}
export function attentionText({ counts, count, known, gaps }: HubAttention): string {
  const found = !known ? 'What needs attention is not known.'
    : count ? `Needs attention: ${counts.connectors} connector(s), ${counts.connections} connection(s), ${counts.grants} expired grant(s), ${counts.runs} waiting run(s) and ${counts.calls} call(s) with an unknown outcome.`
      : gaps.length ? 'Nothing was found in what was read, but something may still need attention.' : 'Nothing needs attention.';
  return [found, ...gaps].join(' ');
}

export interface HubRow { name: HubPart; title: string; value: string; details: string[]; warning: string | null }
type Line = string | false;
function rowText(parts: HubParts, name: HubPart): { value: string; details: Line[] } | null {
  const { connectors, connections, grants, runs, calls } = parts;
  switch (name) {
    case 'connectors': { if (!connectors) return null; const found = connectors.value; return { value: `${found.total} registered`, details: [
      `Active: ${found.active}`, `Degraded: ${found.degraded}`, `Quarantined: ${found.quarantined}`, `In draft: ${found.draft}`, `Revoked: ${found.revoked}`, `Last test failed: ${found.failedTest}`,
      found.draft + found.degraded + found.quarantined + found.failedTest > 0 && HUB_TEXT.health] }; }
    case 'connections': { if (!connections) return null; const found = connections.value; return { value: `${countText(found.total, found.partial)} registered`, details: [
      ...([['Confirmed and active', found.active], ['Not finished or not yet confirmed', found.pending], ['Needs sign-in again', found.reauth], ['Revoked', found.revoked]] as const).map(([label, count]) => `${label}: ${countText(count, found.partial)}`),
      found.pending > 0 && HUB_TEXT.pending,
      found.toConfirm > 0 && `${countText(found.toConfirm, found.partial)} with a finished sign-in waiting for your confirmation.`,
      found.stopped > 0 && `Access has stopped for ${countText(found.stopped, found.partial)} of these until you confirm the account.`] }; }
    case 'grants': { if (!grants) return null; const found = grants.value; return { value: `${countText(found.active, found.partial)} active`, details: [
      `Past their expiry, not revoked: ${countText(found.expired, found.partial)}`, found.active > 0 && HUB_TEXT.usable, found.expired > 0 && HUB_TEXT.expired] }; }
    case 'runs': return runs && { value: countText(runs.value.waitingRuns, runs.value.partial), details: [runs.value.waitingAgents > 0 && `Agents with such a run: ${countText(runs.value.waitingAgents, runs.value.partial)}.`, runs.value.waitingAgents > 0 && HUB_TEXT.waiting] };
    case 'calls': return calls && { value: countText(calls.value.count, calls.value.partial), details: [calls.value.count > 0 && HUB_TEXT.unknown] };
  }
}
/** One row for each part that can be read here. With the filter on, only parts where something needs
 * a person, or that could not be read or refreshed. */
export function hubRows({ reach, parts }: HubCard, counts: Record<HubPart, number>, attentionOnly: boolean): HubRow[] {
  const names = hubParts(reach);
  if (!names.some(name => parts[name])) return [];
  return names.filter(name => !attentionOnly || counts[name] > 0 || parts[name]?.old !== false).map(name => {
    const text = rowText(parts, name); const title = TITLES[name];
    if (!text) return { name, title, value: 'Not known', details: [], warning: HUB_TEXT.missing };
    return { name, title, value: text.value, details: [...text.details.filter(line => line !== false), ...partGaps(parts, name)], warning: parts[name]?.old ? HUB_TEXT.old : null };
  });
}
/** What the status line says once a read has ended. */
export function hubStatus(card: HubCard): string {
  const { reach, parts } = card; const names = hubParts(reach);
  if (!names.some(name => parts[name])) return HUB_TEXT.failed;
  if (!hubCurrent(card)) return HUB_TEXT.partial;
  if (names.some(name => name !== 'runs' && partGaps(parts, name).length) || parts.runs?.value.partial || parts.runs?.value.malformed) return HUB_TEXT.atLeast;
  if (!parts.connections?.value.total && !parts.connectors?.value.total) return reach.owner ? HUB_TEXT.empty : HUB_TEXT.emptyPerson;
  return HUB_TEXT.ready;
}
export interface HubView { status: string; notes: string[]; label: string; attention: string | null; rows: HubRow[]; expired: string[]; unlisted: number }
/** Everything the card shows, as plain text. */
export function hubView({ card, refused, revisit, changed, attentionOnly }: HubState): HubView {
  const nothing = { notes: [], attention: null, rows: [], expired: [], unlisted: 0 };
  if (refused) return { ...nothing, status: HUB_TEXT.refused, label: 'Needs attention (not known)' };
  if (!card) return { ...nothing, status: HUB_TEXT.reading, label: 'Needs attention' };
  const found = hubAttention({ card, changed, revisit }); const grants = card.parts.grants?.value; const rows = hubRows(card, found.counts, attentionOnly);
  return { status: revisit ? (rows.length || found.known ? HUB_TEXT.refreshing : HUB_TEXT.reading) : hubStatus(card), notes: [...(changed ? [HUB_TEXT.changed] : []), ...reachGaps(card.reach)],
    label: attentionLabel(found), attention: attentionText(found), rows,
    expired: attentionOnly ? (grants?.items ?? []).map(item => `Agent ${upstream(item.agent)} · connector ${upstream(item.connectorId)} · expired ${upstream(item.expiresAt)} · grant ${upstream(item.grantId)}`) : [],
    unlisted: attentionOnly && grants ? grants.expired - grants.items.length : 0 };
}

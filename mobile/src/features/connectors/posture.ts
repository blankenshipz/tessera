/** Pure rules of the "Scope posture & recent activity" card, aligned with desktop/mcp-hub-posture.mjs.
 * Records may be malformed and hold text from third parties. Only counts, connector IDs and timestamps
 * leave this module, so an account label, a name, an argument, a result or a secret is never passed on. */
import { UserError } from '../../core/errors';
import { isRecord } from '../../core/format';
import { connectionStatus, countText, HUB_TEXT } from './hub';

/** Bounds on what one read of this card counts: the newest records only. */
export const POSTURE_GRANTS = 200;
export const POSTURE_APPROVALS = 200;
export const POSTURE_CALLS = 200;
/** An active grant whose expiry is at most this many days away expires soon. */
export const EXPIRING_DAYS = 7;

export const POSTURE_TITLE = 'Scope posture & recent activity';
export const POSTURE_INTRO = 'Read-only counts for the selected project: what active grants allow, tool calls that wait for approval, and how recent external calls ended. An enrolled person sees only their own grants and approvals.';
export const POSTURE_TEXT = {
  reading: 'Reading grants, approvals and recent calls…',
  refreshing: 'Refreshing. What is shown was read earlier.',
  refused: 'The control plane refused a read for this section, so nothing is shown.',
  noProject: 'Select a project to count its grants, pending approvals and calls. Nothing was requested for this section.',
  old: 'Some parts could not be refreshed. They show what was read earlier and may be out of date. Choose Refresh overview to try again.',
  missing: 'Some parts could not be read. Choose Refresh overview to try again.',
  changed: HUB_TEXT.changed,
  ceiling: 'Each grant is counted by the most it may do. Tool approvals and stricter project, agent or connector limits still apply.',
  unusable: 'An active grant whose connection is not active allows nothing until that connection is active again.',
  expired: 'A grant past its expiry allows nothing. It stays listed until it is revoked.',
  approvals: 'Each request covers one exact call. Decide them in Agents, under Pending tool approvals.',
  ownerOnly: 'The call audit covers everyone in the project, so only the root owner sees it here. It was not requested.',
  unknown: 'A call with an unknown outcome, or one that started with no result recorded, may have taken effect. Check the outside service before you ask for the same work again.',
} as const;

export interface ScopeCounts {
  active: number; readOnly: number; canWrite: number; destructive: number; unattended: number;
  /** Null when the connections were never read. */
  unusable: number | null; unlisted: number; expiringSoon: number; expired: number; malformed: number; partial: boolean;
  connectors: { connectorId: string | null; active: number }[];
}
export interface ApprovalCounts { pending: number; malformed: number; partial: boolean }
export interface ActivityCounts { total: number; succeeded: number; refused: number; failed: number; unknown: number; started: number; malformed: number; partial: boolean; latest: string | null }
export interface PostureSummaries { scope: ScopeCounts; approvals: ApprovalCounts; activity: ActivityCounts }
/** What one finished read found; a part that failed or was not requested is absent. */
export type PostureAnswers = Partial<PostureSummaries>;
export interface PosturePart<T> { value: T; readAt: string; old: boolean }
/** When the connections behind the scope were read, and whether that was an earlier read. */
export interface LinksRead { readAt: string; old: boolean }
export interface PostureCard {
  scope: PosturePart<ScopeCounts> | null; approvals: PosturePart<ApprovalCounts> | null; activity: PosturePart<ActivityCounts> | null;
  links: LinksRead | null; ownerOnly: boolean; noProject: boolean; readAt: string; old: boolean; missing: boolean;
}
/** The flags mean the same as those of the overview. */
export interface PostureState { card: PostureCard | null; refused: boolean; revisit: boolean; changed: boolean }
export const POSTURE_START: PostureState = { card: null, refused: false, revisit: false, changed: false };

const id = (value: unknown): string | null => (typeof value === 'string' && value ? value : null);
/** Anything that does not look like an identifier is left out, since it could be any text. */
const connectorId = (value: unknown): string | null => (typeof value === 'string' && /^[A-Za-z0-9_-]{1,200}$/.test(value) ? value : null);
/** The time of a recorded timestamp, or null. Other text is refused: `Date.parse` guesses at it. */
const timeOf = (value: unknown): number | null => {
  const time = typeof value === 'string' && /^\d{4}-\d{2}-\d{2}T/.test(value) ? Date.parse(value) : NaN;
  return Number.isFinite(time) ? time : null;
};
/** The records of a reply, and whether more exist than were read. An older control plane does not send
 * `next_offset`; a full page may then be the last one, or not. */
function listIn(reply: unknown, name: string, what: string, limit: number): { records: unknown[]; partial: boolean } {
  const records = isRecord(reply) ? reply[name] : null;
  if (!isRecord(reply) || !Array.isArray(records)) throw new UserError(`The control plane did not return ${what}.`);
  return { records, partial: reply.next_offset === undefined ? records.length >= limit : reply.next_offset !== null };
}

const EFFECTS: readonly unknown[] = ['read_only', 'write_idempotent', 'write_external', 'destructive_or_financial'];
/** The grants of one project that are not revoked, by the most they may do. `links`: the connections,
 * or null when they were never read. A grant that cannot be judged is only counted as malformed, so
 * `active` is always `readOnly` plus `canWrite`. */
export function summarizeScope(reply: unknown, links: readonly unknown[] | null, now: number): ScopeCounts {
  const { records, partial } = listIn(reply, 'grants', 'MCP grants', POSTURE_GRANTS);
  const known = links && new Map<unknown, Record<string, unknown>>();
  for (const link of links ?? []) if (isRecord(link) && connectionStatus(link) !== 'malformed') known!.set(link.connection_id, link);
  const found: ScopeCounts = { active: 0, readOnly: 0, canWrite: 0, destructive: 0, unattended: 0, unusable: known ? 0 : null, unlisted: 0,
    expiringSoon: 0, expired: 0, malformed: 0, partial, connectors: [] };
  const byConnector = new Map<string | null, number>();
  for (const grant of records) {
    if (!isRecord(grant)) { found.malformed += 1; continue; }
    if (grant.status === 'revoked' || id(grant.revoked_at)) continue;
    const expires = timeOf(grant.expires_at);
    if (!id(grant.connection_id) || (grant.status !== undefined && grant.status !== 'active')
      || !EFFECTS.includes(grant.max_effect_class) || (expires === null && grant.expired !== true)) { found.malformed += 1; continue; }
    if (grant.expired === true || expires === null || expires <= now) { found.expired += 1; continue; }
    found.active += 1; found[grant.max_effect_class === 'read_only' ? 'readOnly' : 'canWrite'] += 1;
    if (grant.max_effect_class === 'destructive_or_financial') found.destructive += 1;
    if (grant.allow_unattended === true) found.unattended += 1;
    if (expires <= now + EXPIRING_DAYS * 86400000) found.expiringSoon += 1;
    const link = known?.get(grant.connection_id);
    if (known && !link) found.unlisted += 1;
    else if (link && link.state !== 'active') found.unusable = (found.unusable ?? 0) + 1;
    const connector = connectorId(grant.connector_id ?? link?.connector_id);
    byConnector.set(connector, (byConnector.get(connector) ?? 0) + 1);
  }
  found.connectors = [...byConnector].map(([name, active]) => ({ connectorId: name, active }))
    .sort((left, right) => right.active - left.active || String(left.connectorId).localeCompare(String(right.connectorId)));
  return found;
}

/** The tool calls that wait for a decision. Nothing of a request but its presence is kept. */
export function summarizeApprovals(reply: unknown): ApprovalCounts {
  const { records, partial } = listIn(reply, 'approvals', 'tool approvals', POSTURE_APPROVALS);
  const found = { pending: 0, malformed: 0, partial };
  for (const approval of records) {
    const usable = isRecord(approval) && id(approval.approval_id) && (approval.status === undefined || approval.status === 'pending');
    found[usable ? 'pending' : 'malformed'] += 1;
  }
  return found;
}

const OUTCOMES = { succeeded: 'succeeded', refused: 'refused', failed_definite: 'failed', outcome_unknown: 'unknown', intent: 'started' } as const;
/** The newest calls of one project by outcome. `latest`: the newest start or end among them. */
export function summarizeActivity(reply: unknown): ActivityCounts {
  const { records, partial } = listIn(reply, 'calls', 'MCP calls', POSTURE_CALLS); let latest: number | null = null;
  const found = { total: 0, succeeded: 0, refused: 0, failed: 0, unknown: 0, started: 0, malformed: 0, partial };
  for (const call of records) {
    if (!isRecord(call) || typeof call.outcome !== 'string' || !Object.hasOwn(OUTCOMES, call.outcome)) { found.malformed += 1; continue; }
    found.total += 1; found[OUTCOMES[call.outcome as keyof typeof OUTCOMES]] += 1;
    for (const time of [timeOf(call.started_at), timeOf(call.finished_at)]) if (time !== null && (latest === null || time > latest)) latest = time;
  }
  return { ...found, latest: latest === null ? null : new Date(latest).toISOString() };
}

/** The card after a read that ended. A part that could not be read keeps its earlier value, marked `old`,
 * or is null when there is none. `ownerOnly`: the calls were not requested. `noProject`: nothing was.
 * A cancelled read is never merged. */
export function mergePosture(previous: PostureCard | null, fresh: PostureAnswers, readAt: string,
  { links = null, ownerOnly = false, noProject = false }: { links?: LinksRead | null; ownerOnly?: boolean; noProject?: boolean } = {}): PostureCard {
  if (noProject) return { scope: null, approvals: null, activity: null, links: null, ownerOnly, noProject, readAt, old: false, missing: false };
  const part = <T>(value: T | undefined, before: PosturePart<T> | null | undefined): PosturePart<T> | null =>
    (value ? { value, readAt, old: false } : before ? { ...before, old: true } : null);
  const scope = part(fresh.scope, previous?.scope); const approvals = part(fresh.approvals, previous?.approvals);
  const activity = ownerOnly ? null : part(fresh.activity, previous?.activity);
  const wanted = [scope, approvals, ...(ownerOnly ? [] : [activity])];
  // An earlier scope was judged by the connections of its own time.
  const behind = scope && !scope.old ? links : null;
  return { scope, approvals, activity, links: behind, ownerOnly, noProject, readAt, old: wanted.some(item => item?.old) || behind?.old === true,
    missing: wanted.some(item => !item) || scope?.value.unusable === null };
}

/** What the status line says once a read has ended. */
export function postureStatus({ old, missing, readAt }: Pick<PostureCard, 'old' | 'missing' | 'readAt'>, changed = false): string {
  return [old && POSTURE_TEXT.old, missing && POSTURE_TEXT.missing, changed && POSTURE_TEXT.changed].filter(Boolean).join(' ') || `Read at ${readAt}.`;
}

type Line = string | false;
export interface PostureLines { rows: [string, string][]; notes: string[] }
const odd = (count: number, what: string): Line => count > 0 && `${count} ${what} record(s) could not be recognized and are not counted above.`;
const view = (rows: [string, string][], notes: Line[]): PostureLines => ({ rows, notes: notes.filter(line => line !== false) });
export function scopeView(found: ScopeCounts): PostureLines {
  const count = (value: number) => countText(value, found.partial);
  return view([['Active grants', count(found.active)], ['Read-only', count(found.readOnly)], ['Can write or do more', count(found.canWrite)],
    ['Of these, destructive or financial', count(found.destructive)], ['Allow unattended use', count(found.unattended)],
    ['Connection not active, so nothing is allowed now', found.unusable === null ? 'not known' : countText(found.unusable, found.partial || found.unlisted > 0)],
    [`Expire within ${EXPIRING_DAYS} days`, count(found.expiringSoon)], ['Past their expiry, not revoked', count(found.expired)]],
  [found.partial && `There are, or may be, more grants than the newest ${POSTURE_GRANTS} that were read.`,
    found.active > 0 && POSTURE_TEXT.ceiling, (found.unusable ?? 0) > 0 && POSTURE_TEXT.unusable, found.expired > 0 && POSTURE_TEXT.expired,
    found.unusable === null && 'The connections could not be read, so it is not known which grants can be used now.',
    found.unlisted > 0 && `${found.unlisted} active grant(s) use a connection that is not in the list read here, so its state is not known.`, odd(found.malformed, 'grant')]);
}
export function approvalsView(found: ApprovalCounts): PostureLines {
  return view([['Waiting for a decision', countText(found.pending, found.partial)]],
    [found.partial && `There are, or may be, more requests than the newest ${POSTURE_APPROVALS} that were read.`, found.pending > 0 && POSTURE_TEXT.approvals, odd(found.malformed, 'approval')]);
}
export function activityView(found: ActivityCounts): PostureLines {
  const count = (value: number) => countText(value, found.partial);
  return view([['Calls counted', count(found.total)], ['Allowed and completed', count(found.succeeded)], ['Refused', count(found.refused)], ['Failed', count(found.failed)],
    ['Outcome unknown', count(found.unknown)], ['Started, no result recorded', count(found.started)], ['Latest activity', found.latest ?? 'not recorded']],
  [found.partial && `Only the newest ${POSTURE_CALLS} records were read. There are, or may be, older ones.`,
    found.unknown + found.started > 0 && POSTURE_TEXT.unknown, odd(found.malformed, 'audit')]);
}

export interface PostureSection extends PostureLines { title: string; warnings: string[]; /** Active grants for each connector ID. */ connectors: [string, string][] }
export interface PostureView { status: string; sections: PostureSection[] }
function section<T>(title: string, part: PosturePart<T> | null, what: string, lines: (value: T) => PostureLines): PostureSection {
  if (!part) return { title, warnings: [`Could not read ${what}. This does not mean that there are none.`], rows: [], notes: [], connectors: [] };
  return { title, warnings: part.old ? [`Could not be refreshed. Read at ${part.readAt}; it may be out of date.`] : [], ...lines(part.value), connectors: [] };
}
/** Everything the card shows, as plain text. */
export function postureView({ card, refused, revisit, changed }: PostureState): PostureView {
  if (refused) return { status: POSTURE_TEXT.refused, sections: [] };
  if (!card) return { status: POSTURE_TEXT.reading, sections: [] };
  if (card.noProject) return { status: POSTURE_TEXT.noProject, sections: [] };
  const scope = section('Scope of active grants', card.scope, 'the grants', scopeView); const found = card.scope?.value;
  if (card.links?.old) scope.warnings.push(`The connection states were read at ${card.links.readAt} and may be out of date.`);
  if (found) scope.connectors = found.connectors.map(row => [row.connectorId ?? 'not recorded', countText(row.active, found.partial)]);
  const calls = 'Recent external tool calls';
  return { status: revisit ? POSTURE_TEXT.refreshing : postureStatus(card, changed), sections: [scope,
    section('Pending tool approvals', card.approvals, 'the pending tool approvals', approvalsView),
    card.ownerOnly ? { title: calls, warnings: [], rows: [], notes: [POSTURE_TEXT.ownerOnly], connectors: [] } : section(calls, card.activity, 'the call audit', activityView)] };
}

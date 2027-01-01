/** Counts and plain-language text for "Scope posture & recent activity" in the MCP Connector Hub.
 * Pure: no DOM, no bridge. Records may be malformed and hold text from third parties. Only counts,
 * connector IDs and timestamps leave this module, so an account label, a name, an argument, a result
 * or a secret in a record is never passed on.
 */
import { connectionStatus, countText, HUB_TEXT } from './mcp-hub-health.mjs';

/** Bounds on what one read of this section asks for. */
export const POSTURE_GRANTS = 200;
export const POSTURE_APPROVALS = 200;
export const POSTURE_CALLS = 200;
/** An active grant whose expiry is at most this many days away expires soon. */
export const EXPIRING_DAYS = 7;

export const POSTURE_TEXT = {
  reading: 'Reading grants, approvals and recent calls…',
  refreshing: 'Refreshing. What is shown was read earlier.',
  refused: 'The control plane refused a read for this section, so nothing is shown.',
  empty: 'No connectors or connections yet, so grants, approvals and calls were not read.',
  old: 'Some parts could not be refreshed. They show what was read earlier and may be out of date. Choose Refresh overview to try again.',
  missing: 'Some parts could not be read. Choose Refresh overview to try again.',
  changed: 'Something was changed on this page, or may have been, while this section was read or after it. Choose Refresh overview to count it.',
  ceiling: 'Each grant is counted by the most it may do. Tool approvals and stricter project, agent or connector limits still apply.',
  unusable: 'An active grant whose connection is not active allows nothing until that connection is active again.',
  expired: 'A grant past its expiry allows nothing. It stays listed until it is revoked.',
  approvals: 'Each request covers one exact call. Decide them in Hosted agents, under Pending MCP tool approvals.',
  ownerOnly: HUB_TEXT.ownerOnly,
  unknown: 'A call with an unknown outcome, or one that started with no result recorded, may have taken effect. Check the outside service before you ask for the same work again.',
};

const isRecord = value => Boolean(value) && typeof value === 'object' && !Array.isArray(value);
const id = value => (typeof value === 'string' && value ? value : null);
/** Anything that does not look like an identifier is left out, since it could be any text. */
const connectorId = value => (typeof value === 'string' && /^[A-Za-z0-9_-]{1,200}$/.test(value) ? value : null);
/** The time of a recorded timestamp, or null. Other text is refused: `Date.parse` guesses at it. */
const timeOf = value => {
  const time = typeof value === 'string' && /^\d{4}-\d{2}-\d{2}T/.test(value) ? Date.parse(value) : NaN;
  return Number.isFinite(time) ? time : null;
};
function listIn(reply, name, what) {
  if (!Array.isArray(reply?.[name])) throw new Error(`The control plane did not return ${what}.`);
  return reply[name];
}
/** Whether more exist than were read. An older control plane does not send `next_offset`; a full page
 * may then be the last one, or not. */
const hasMore = (reply, count, limit) => (reply.next_offset === undefined ? count >= limit : reply.next_offset !== null);

const EFFECTS = ['read_only', 'write_idempotent', 'write_external', 'destructive_or_financial'];

/** The grants of one project that are not revoked, by the most they may do. `links`: the connections
 * as `{ list, more }`, or null when they were never read. A grant that cannot be judged is only
 * counted as malformed, so `active` is always `readOnly` plus `canWrite`. */
export function summarizeScope(reply, links = null, now = Date.now()) {
  const grants = listIn(reply, 'grants', 'MCP grants');
  const known = Array.isArray(links?.list) ? new Map() : null;
  for (const link of known ? links.list : []) if (connectionStatus(link) !== 'malformed') known.set(link.connection_id, link);
  const found = { active: 0, readOnly: 0, canWrite: 0, destructive: 0, unattended: 0, unusable: known ? 0 : null, unlisted: 0,
    expiringSoon: 0, expired: 0, malformed: 0, partial: hasMore(reply, grants.length, POSTURE_GRANTS), connectors: [] };
  const byConnector = new Map();
  for (const grant of grants) {
    if (isRecord(grant) && (grant.status === 'revoked' || id(grant.revoked_at))) continue;
    const expires = timeOf(grant?.expires_at);
    if (!isRecord(grant) || !id(grant.connection_id) || (grant.status !== undefined && grant.status !== 'active')
      || !EFFECTS.includes(grant.max_effect_class) || (expires === null && grant.expired !== true)) { found.malformed += 1; continue; }
    if (grant.expired === true || expires <= now) { found.expired += 1; continue; }
    found.active += 1; found[grant.max_effect_class === 'read_only' ? 'readOnly' : 'canWrite'] += 1;
    if (grant.max_effect_class === 'destructive_or_financial') found.destructive += 1;
    if (grant.allow_unattended === true) found.unattended += 1;
    if (expires <= now + EXPIRING_DAYS * 86400000) found.expiringSoon += 1;
    const link = known?.get(grant.connection_id);
    if (known && !link) found.unlisted += 1;
    else if (link && link.state !== 'active') found.unusable += 1;
    const connector = connectorId(grant.connector_id ?? link?.connector_id);
    byConnector.set(connector, (byConnector.get(connector) ?? 0) + 1);
  }
  found.connectors = [...byConnector].map(([name, active]) => ({ connectorId: name, active }))
    .sort((left, right) => right.active - left.active || String(left.connectorId).localeCompare(String(right.connectorId)));
  return found;
}

/** The tool calls that wait for a decision. Nothing of a request but its presence is kept. */
export function summarizeApprovals(reply) {
  const approvals = listIn(reply, 'approvals', 'tool approvals');
  const found = { pending: 0, malformed: 0, partial: hasMore(reply, approvals.length, POSTURE_APPROVALS) };
  for (const approval of approvals) {
    const usable = isRecord(approval) && id(approval.approval_id) && (approval.status === undefined || approval.status === 'pending');
    found[usable ? 'pending' : 'malformed'] += 1;
  }
  return found;
}

const OUTCOMES = { succeeded: 'succeeded', refused: 'refused', failed_definite: 'failed', outcome_unknown: 'unknown', intent: 'started' };
/** The newest calls of one project by outcome. `latest`: the newest start or end among them. */
export function summarizeActivity(reply) {
  const calls = listIn(reply, 'calls', 'MCP calls'); let latest = null;
  const found = { total: 0, succeeded: 0, refused: 0, failed: 0, unknown: 0, started: 0, malformed: 0, partial: hasMore(reply, calls.length, POSTURE_CALLS) };
  for (const call of calls) {
    if (!isRecord(call) || typeof call.outcome !== 'string' || !Object.hasOwn(OUTCOMES, call.outcome)) { found.malformed += 1; continue; }
    found.total += 1; found[OUTCOMES[call.outcome]] += 1;
    for (const time of [timeOf(call.started_at), timeOf(call.finished_at)]) if (time !== null && (latest === null || time > latest)) latest = time;
  }
  return { ...found, latest: latest === null ? null : new Date(latest).toISOString() };
}

const PARTS = ['scope', 'approvals', 'activity'];
/** The section after a read that ended. A part that could not be read keeps its earlier value, marked
 * `old`, or is null when there is none. `fresh` maps a part to its summary. `links`: when the connections
 * behind the scope were read, as `{ readAt, old }`, or null. `ownerOnly`: the calls were not requested.
 * `empty`: nothing is registered, so nothing was requested; `listsOld`: that was read earlier. */
export function mergePosture(previous, fresh, readAt, { links = null, ownerOnly = false, empty = false, listsOld = false } = {}) {
  if (empty) return { scope: null, approvals: null, activity: null, links: null, ownerOnly, empty, readAt, old: listsOld, missing: false };
  const next = {};
  for (const name of PARTS) {
    const before = previous?.[name];
    next[name] = name === 'activity' && ownerOnly ? null : fresh[name] ? { value: fresh[name], readAt, old: false } : before ? { ...before, old: true } : null;
  }
  const wanted = PARTS.filter(name => !(name === 'activity' && ownerOnly)).map(name => next[name]);
  // An earlier scope was judged by the connections of its own time.
  const behind = next.scope && !next.scope.old ? links : null;
  return { ...next, links: behind, ownerOnly, empty, readAt, old: wanted.some(part => part?.old) || behind?.old === true,
    missing: wanted.some(part => !part) || (Boolean(next.scope) && next.scope.value.unusable === null) };
}

/** What the status line says once a read has ended. */
export function postureStatus({ old, missing, readAt }, changed = false) {
  return [old && POSTURE_TEXT.old, missing && POSTURE_TEXT.missing, changed && POSTURE_TEXT.changed].filter(Boolean).join(' ') || `Read at ${readAt}.`;
}

const odd = (count, what) => count > 0 && `${count} ${what} record(s) could not be recognized and are not counted above.`;
const view = (rows, notes) => ({ rows, notes: notes.filter(Boolean) });
/** The lines of each card, as `{ rows: [label, text], notes }`. */
export function scopeView(found) {
  const count = value => countText(value, found.partial);
  return view([['Active grants', count(found.active)], ['Read-only', count(found.readOnly)], ['Can write or do more', count(found.canWrite)],
    ['Of these, destructive or financial', count(found.destructive)], ['Allow unattended use', count(found.unattended)],
    ['Connection not active, so nothing is allowed now', found.unusable === null ? 'not known' : countText(found.unusable, found.partial || found.unlisted > 0)],
    [`Expire within ${EXPIRING_DAYS} days`, count(found.expiringSoon)], ['Past their expiry, not revoked', count(found.expired)]],
  [found.partial && `There are, or may be, more grants than the newest ${POSTURE_GRANTS} that were read.`,
    found.active > 0 && POSTURE_TEXT.ceiling, found.unusable > 0 && POSTURE_TEXT.unusable, found.expired > 0 && POSTURE_TEXT.expired,
    found.unusable === null && 'The connections could not be read, so it is not known which grants can be used now.',
    found.unlisted > 0 && `${found.unlisted} active grant(s) use a connection that is not in the list read here, so its state is not known.`, odd(found.malformed, 'grant')]);
}
export function approvalsView(found) {
  return view([['Waiting for a decision', countText(found.pending, found.partial)]],
    [found.partial && `There are, or may be, more requests than the newest ${POSTURE_APPROVALS} that were read.`, found.pending > 0 && POSTURE_TEXT.approvals, odd(found.malformed, 'approval')]);
}
export function activityView(found) {
  const count = value => countText(value, found.partial);
  return view([['Calls counted', count(found.total)], ['Allowed and completed', count(found.succeeded)], ['Refused', count(found.refused)], ['Failed', count(found.failed)],
    ['Outcome unknown', count(found.unknown)], ['Started, no result recorded', count(found.started)], ['Latest activity', found.latest ?? 'not recorded']],
  [found.partial && `Only the newest ${POSTURE_CALLS} records were read. There are, or may be, older ones in the call audit below.`,
    found.unknown + found.started > 0 && POSTURE_TEXT.unknown, odd(found.malformed, 'audit')]);
}

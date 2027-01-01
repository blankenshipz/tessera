import { ApiError, isKind } from '../../core/errors';
import type { SessionManager } from '../../session/session';
import type { InboxData } from './controller';
import type { InboxPage, Involvement } from './model';

/** The refusal texts of desktop/inbox.mjs, word for word. */
const REFUSALS: Record<string, string> = {
  item_changed: 'This item changed since you read it. Review it again before you decide.',
  item_already_settled: 'This item is already settled.',
  action_not_allowed: 'This action is not allowed on this item now.',
  idempotency_conflict: 'This command identifier was already used for a different request.',
  store_busy: 'The control store is busy. Try again shortly.',
  module_disabled_on_server: 'This campaign needs a domain module that is not enabled on this server. The owner can enable it on the Modules page, then try again.',
};
const INVALID = 'The control plane refused the request as invalid. Check the fields, then try again.';
const STATUS_TEXT: Record<string, string> = {
  400: INVALID,
  401: 'The session expired or was revoked. Reconnect with a current credential.',
  403: 'Not permitted. Only the owner can use the inbox and set levels, the record’s own approval rules still apply, and nothing can change while a restored control plane is on hold.',
  404: 'The record was not found, or this identity cannot see it. Refresh the inbox.',
  409: 'This changed since you read it, or its current state does not allow this. Refresh and review it again.',
  422: INVALID,
  429: 'Too many requests. Wait before you try again.',
  503: 'The control plane is not ready. Check the service, then refresh.',
};
const UNKNOWN = 'Command outcome is unknown. Refresh and read the record before you try again.';
const SILENT = 'The control plane did not answer. Check the connection, then refresh.';
const own = (map: Record<string, string>, name: string | null) => (name !== null && Object.hasOwn(map, name) ? map[name] : undefined);

/** The same failure with a text about the inbox. Its kind, status and code stay, because they
 * decide what is retried and whether an outcome is known. */
export function inboxError(error: unknown, { command = false }: { command?: boolean } = {}): unknown {
  if (!(error instanceof ApiError) || error.kind === 'origin_rejected') return error;
  const { kind, status, code } = error;
  if (status === null) {
    if (command && kind === 'unknown_outcome') return new ApiError(kind, UNKNOWN);
    return !command && isKind(error, 'network', 'timeout') ? new ApiError(kind, SILENT) : error;
  }
  const text = command && status >= 500 ? UNKNOWN : own(REFUSALS, code) ?? own(STATUS_TEXT, String(status)) ?? 'The control plane refused the request.';
  return new ApiError(kind, `${text} (${status}${code ? `, ${code}` : ''})`, { status, code });
}

/** Everything the inbox reads and writes, over the current session. */
export function createInboxData(session: SessionManager): InboxData {
  const read = async <R>(work: () => Promise<R>): Promise<R> => { try { return await work(); } catch (error) { throw inboxError(error); } };
  const command = async <R>(work: () => Promise<R>): Promise<R> => { try { return await work(); } catch (error) { throw inboxError(error, { command: true }); } };
  return {
    loadInbox: (projectId, query, signal) => read(() => session.apiFor(signal).ownerInbox<InboxPage>(projectId, query)),
    decideItem: (itemId, body, key) => command(() => session.api.decideInboxItem(itemId, body, key)),
    acknowledgeItem: (itemId, key) => command(() => session.api.acknowledgeInboxItem(itemId, key)),
    snoozeItem: (itemId, body, key) => command(() => session.api.snoozeInboxItem(itemId, body, key)),
    loadInvolvement: (projectId, scope, signal) => read(() => session.apiFor(signal).involvement<Involvement>(projectId, scope)),
    setInvolvement: (projectId, body, key) => command(() => session.api.setInvolvement(projectId, body, key)),
  };
}

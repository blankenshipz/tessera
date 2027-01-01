import { describe, expect, it } from 'vitest';
import { ApiError, statusKind, UserError } from '../../src/core/errors';
import { inboxError } from '../../src/features/inbox/data';
import { inboxCount, isRefusal, waitingText } from '../../src/features/inbox/model';
import { desktop, hasDesktop } from '../desktop';

const failed = (status: number, code: string | null = null) => new ApiError(statusKind(status), 'raw', { status, code });
const CODES: [number, string | null][] = [[400, null], [401, null], [403, null], [404, null], [409, null], [409, 'item_changed'], [409, 'module_disabled_on_server'], [409, 'item_already_settled'], [409, 'action_not_allowed'], [409, 'idempotency_conflict'], [409, 'constructor'], [418, null], [422, null], [429, null], [500, null], [502, null], [503, null], [503, 'store_busy']];

describe('inbox errors', () => {
  it('keeps what decides a retry and whether the outcome is known', () => {
    const error = inboxError(failed(409, 'item_changed'), { command: true }); expect(error).toMatchObject({ kind: 'conflict', status: 409, code: 'item_changed', message: 'This item changed since you read it. Review it again before you decide. (409, item_changed)' }); expect(isRefusal(error)).toBe(true);
    expect(isRefusal(inboxError(failed(503), { command: true }))).toBe(false); expect(isRefusal(inboxError(new ApiError('unknown_outcome', 'x'), { command: true }))).toBe(false);
  });
  it('leaves an error alone that is not about the inbox', () => { for (const error of [new ApiError('stale', 'x'), new ApiError('invalid', 'x'), new ApiError('origin_rejected', 'x', { status: 403 }), new UserError('x'), new Error('x')]) expect(inboxError(error, { command: true })).toBe(error); });
  it('takes a request that failed validation as one that was never sent', () => { expect(isRefusal(new ApiError('invalid', 'Invalid agent name.'))).toBe(true); });
  it.skipIf(!hasDesktop)('says what desktop/inbox.mjs says', async () => {
    const original = await desktop('inbox.mjs'); const text = (error: unknown) => (error as Error).message;
    for (const command of [false, true]) {
      for (const [status, code] of CODES) expect(text(inboxError(failed(status, code), { command })), `${status} ${code}`).toBe(original.inboxError({ status, code }, { command }).message);
      expect(text(inboxError(new ApiError(command ? 'unknown_outcome' : 'network', 'x'), { command }))).toBe(original.inboxError({}, { command }).message);
    }
  });
});

describe('the count', () => {
  const page = (total: unknown, missing = false) => ({ items: [], next_cursor: null, counts: { total } as { total: number }, sources_unavailable: missing ? [{ source: 'gates' }] : [] });
  it.each([[3, false, '3 waiting'], [3, true, '3+ waiting'], [0, false, null], [0, true, null], [undefined, false, null]])('shows %j (incomplete: %j) as %j', (total, missing, text) => { expect(waitingText(inboxCount(page(total, missing)))).toBe(text); });
  it('shows nothing before it was read', () => { expect(waitingText(null)).toBeNull(); });
});

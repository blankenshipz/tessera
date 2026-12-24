import type { Open } from '../../api/types';
import { errorText, isKind, UserError } from '../../core/errors';
import type { Workspace } from '../../session/workspace';
import { createRecord } from '../../sync/resource';
import { detectTrading, tradingErrorText, type TradingStatus } from './detect';

/** Read-only, manual and never polled. */
export function createTradingController(ws: Workspace) {
  const status = createRecord<TradingStatus>(ws, 'Trading status', 'session');
  const view = createRecord<{ key: string; data: Open }>(ws, 'Trading record', 'session');
  const archive = createRecord<Open>(ws, 'vendor archive status', 'session');

  async function read(key: string, fetch: () => Promise<Open>) {
    if (view.state.get().value?.key !== key) view.clear();
    await view.load(async () => {
      try { return { key, data: await fetch() }; } catch (error) {
        if (isKind(error, 'invalid')) throw new UserError(errorText(error));
        if (isKind(error, 'not_found')) throw new UserError('The server has no such Trading record.');
        const text = tradingErrorText(error);
        throw text === null ? error : new UserError(text);
      }
    });
  }
  const { api } = ws;

  return { status: status.state, view: view.state, archive: archive.state,
    /** Once per session, then only when asked again. */
    async detect(again = false, signal?: AbortSignal) {
      if (!again && status.state.get().value) return;
      await status.load(() => detectTrading(ws.session.apiFor(signal)));
    },
    audit: () => read('audit', () => api.trading.audit()),
    review: () => read('review', () => api.trading.review()),
    policies: () => read('policies', () => api.trading.policies()),
    proposals: (kind: string | null) => read(`proposals:${kind ?? 'all'}`, () => api.trading.proposals(kind)),
    proposal: (id: string) => read(`proposal:${id}`, () => api.trading.proposal(id)),
    universe: (on: string) => read(`universe:${on}`, () => api.trading.universe(on)),
    resolve: (ticker: string, on: string) => read(`resolve:${ticker}:${on}`, () => api.trading.resolve(ticker, on)),
    security: (id: string) => read(`security:${id}`, () => api.trading.security(id)),
    finalReturn: (id: string, args: { policyRef?: string; planPinDigest?: string }) => read(`finalReturn:${id}`, () => api.trading.finalReturn(id, args)),
    /** Hashes the whole archive on the server; started only by a button. */
    async readArchive() {
      await archive.load(async () => {
        try { return await api.trading.archiveStatus(); } catch (error) {
          const text = tradingErrorText(error);
          throw text === null ? error : new UserError(text);
        }
      });
    } };
}

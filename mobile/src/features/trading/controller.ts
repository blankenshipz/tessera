import type { Open } from '../../api/types';
import { ApiError, isKind, UserError } from '../../core/errors';
import { isRecord } from '../../core/format';
import { createStore } from '../../core/store';
import type { Workspace } from '../../session/workspace';
import { createRecord, type RecordResource } from '../../sync/resource';
import { detectTrading, tradingErrorText, tradingOffered, type TradingStatus } from './detect';
import { DEFAULT_SCENARIO, PAGE } from './terms';

const SURFACES = ['summary', 'preview', 'diagnosticsPrereg', 'diagnosticsTimingIc', 'diagnosticsPersistence', 'evaluation', 'stress', 'parity', 'shiftbench',
  'tournamentSeasons', 'tournamentRankings'] as const;
export type TradingSurface = typeof SURFACES[number];
/** `of` is the scenario or season that was asked for, so an answer is never shown as another's. */
export interface SurfaceView { of: string; data: Open }
const PACKAGE_MISSING = 'The package that serves this view is not installed on this instance.';

/** The same failure with fixed Trading wording. It keeps its kind, which decides whether the
 * same read is worth offering again. */
function explained(error: unknown, text: string | null): unknown {
  if (text === null) return error;
  return error instanceof ApiError ? new ApiError(error.kind, text, { ...(error.status === null ? {} : { status: error.status }), code: error.code }) : new UserError(text);
}

/** Read-only, manual and never polled. */
export function createTradingController(ws: Workspace) {
  const status = createRecord<TradingStatus>(ws, 'Trading status', 'session');
  const view = createRecord<{ key: string; data: Open }>(ws, 'Trading record', 'session');
  const archive = createRecord<Open>(ws, 'vendor archive status', 'session');
  const asked = createStore<string | null>(null);
  const offered = createStore(false);
  ws.onClear(() => { asked.set(null); offered.set(false); }, 'session');
  // One record for each surface, so a refusal on one leaves every other as it was.
  const surfaces = Object.fromEntries(SURFACES.map(name => [name, createRecord<SurfaceView>(ws, `Trading ${name}`, 'session')])) as Record<TradingSurface, RecordResource<SurfaceView>>;

  async function read(key: string, fetch: () => Promise<Open>) {
    asked.set(key);
    if (view.state.get().value?.key !== key) view.clear();
    await view.load(async () => {
      try { return { key, data: await fetch() }; } catch (error) {
        throw explained(error, isKind(error, 'not_found') ? 'The server has no such Trading record.' : tradingErrorText(error));
      }
    });
  }
  async function inspect(name: TradingSurface, of: string, fetch: () => Promise<Open>) {
    const surface = surfaces[name];
    if (surface.state.get().value?.of !== of) surface.clear();
    await surface.load(async () => {
      try { return { of, data: await fetch() }; } catch (error) {
        const absent = isKind(error, 'not_found') && error.code === null && status.state.get().value?.state === 'available';
        throw explained(error, absent ? PACKAGE_MISSING : tradingErrorText(error));
      }
    }, value => isRecord(value.data));
  }
  const { api } = ws;
  const paged = (name: Exclude<TradingSurface, 'summary' | 'preview' | 'tournamentRankings'>) =>
    (limit = PAGE, offset = 0) => inspect(name, '', () => api.trading[name]({ limit, offset }));

  return { status: status.state, view: view.state, archive: archive.state,
    /** The key of the last shared record asked for, answered or not. */
    asked,
    surfaces: Object.fromEntries(SURFACES.map(name => [name, surfaces[name].state])) as { [name in TradingSurface]: RecordResource<SurfaceView>['state'] },
    /** Whether to list Trading at all. Without an answer it stays as it was, hidden at first. */
    offered,
    async checkOffered(signal?: AbortSignal) {
      const read = ws.sessionReads.begin('Trading offer');
      const answer = await tradingOffered(ws.session.apiFor(signal));
      if (answer !== null && read.live()) offered.set(answer);
    },
    /** Once per session, then only when asked again. */
    async detect(again = false, signal?: AbortSignal) {
      if (!again && status.state.get().value) return;
      const found = await status.load(() => detectTrading(ws.session.apiFor(signal)));
      if (found?.summary) surfaces.summary.set({ of: '', data: found.summary });
      else if (found) surfaces.summary.clear();
    },
    summary: () => inspect('summary', '', () => api.trading.summary()),
    preview: (scenario = DEFAULT_SCENARIO, limit = PAGE, offset = 0) => inspect('preview', scenario, () => api.trading.preview({ scenario, limit, offset })),
    diagnosticsPrereg: paged('diagnosticsPrereg'), diagnosticsTimingIc: paged('diagnosticsTimingIc'), diagnosticsPersistence: paged('diagnosticsPersistence'),
    evaluation: paged('evaluation'), stress: paged('stress'), parity: paged('parity'), shiftbench: paged('shiftbench'),
    tournamentSeasons: paged('tournamentSeasons'),
    tournamentRankings: (seasonId: string, limit = PAGE, offset = 0) => inspect('tournamentRankings', seasonId, () => api.trading.tournamentRankings(seasonId, { limit, offset })),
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
        try { return await api.trading.archiveStatus(); } catch (error) { throw explained(error, tradingErrorText(error)); }
      });
    } };
}

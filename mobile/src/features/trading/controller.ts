import type { Open } from '../../api/types';
import { isContestants, isExposure, isOrderHealth, isPaperActivity, isPerformance, isPolicyHistory, isPromotionReadiness, isRiskLimits, isRiskRegime } from '../../api/validators';
import { ApiError, isKind, UserError } from '../../core/errors';
import { isRecord } from '../../core/format';
import { createStore } from '../../core/store';
import type { Workspace } from '../../session/workspace';
import { createRecord, type RecordResource } from '../../sync/resource';
import { detectTrading, isTransient, TRADING_TEXT, tradingErrorText, tradingOffered, type TradingStatus } from './detect';
import { policyHistoryErrorText } from './policy_history';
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
  const riskRegime = createRecord<Open>(ws, 'risk and regime record', 'session');
  const promotion = createRecord<Open>(ws, 'promotion readiness record', 'session');
  const paperActivity = createRecord<Open>(ws, 'paper activity record', 'session');
  const riskLimits = createRecord<Open>(ws, 'risk limits record', 'session');
  const policyHistory = createRecord<Open>(ws, 'policy history record', 'session');
  const exposure = createRecord<Open>(ws, 'paper exposure record', 'session');
  const orderHealth = createRecord<Open>(ws, 'paper order health record', 'session');
  const performance = createRecord<Open>(ws, 'paper performance record', 'session');
  const contestants = createRecord<Open>(ws, 'paper contestants record', 'session');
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
  /** Once per session, then only when asked again. */
  async function detect(again = false, signal?: AbortSignal) {
    if (!again && status.state.get().value) return;
    const found = await status.load(() => detectTrading(ws.session.apiFor(signal)));
    if (found?.summary) surfaces.summary.set({ of: '', data: found.summary });
    else if (found) surfaces.summary.clear();
  }
  async function readRiskRegime(signal?: AbortSignal) {
    await riskRegime.load(async () => {
      try { return await ws.session.apiFor(signal).trading.riskRegime(); } catch (error) {
        const absent = isKind(error, 'not_found') && error.code === null; const text = tradingErrorText(error);
        throw explained(error, absent ? 'Risk and regime guardrails are unavailable: this server does not provide them.'
          : text === null ? null : `Risk and regime guardrails are unavailable. ${text}`);
      }
    }, isRiskRegime);
  }
  /** A diagnostic whose card outlives an outage. A failure that may pass keeps the last answer on the card, marked
   * as old. Any other drops it, also when the card's own button asked again. A cancelled read says nothing, so it
   * changes nothing. */
  function kept(record: RecordResource<Open>, title: string, fetch: (signal?: AbortSignal) => Promise<Open>, usable: (value: Open) => boolean,
    { plural = false, explain = tradingErrorText }: { plural?: boolean; explain?: (error: unknown) => string | null } = {}) {
    const unavailable = `${title} ${plural ? 'are' : 'is'} unavailable`;
    const read = async (signal?: AbortSignal): Promise<void> => {
      try {
        await record.load(async () => {
          try { return await fetch(signal); } catch (error) {
            const absent = isKind(error, 'not_found') && error.code === null; const text = explain(error);
            throw explained(error, absent ? `${unavailable}: this server does not provide ${plural ? 'them' : 'it'}.` : text === null ? null : `${unavailable}. ${text}`);
          }
        }, usable);
      } catch (error) {
        const passing = isTransient(error);
        if (!isKind(error, 'stale')) record.state.set(state => ({ ...state, value: passing ? state.value : null, retry: passing || state.retry ? () => read() : null }));
        throw error;
      }
    };
    /** No Trading route answered. Only a definite answer about the module takes the last record away. */
    const settle = (transient: boolean) => {
      if (!transient || !record.state.get().value) record.clear();
      else record.state.set(state => ({ ...state, error: `${unavailable}. ${TRADING_TEXT.unavailable}`, retry: () => overview(true) }));
    };
    return { record, read, settle };
  }
  const keptCards = [
    kept(promotion, 'Promotion readiness', signal => ws.session.apiFor(signal).trading.promotionReadiness(), isPromotionReadiness),
    kept(paperActivity, 'Recent paper activity', signal => ws.session.apiFor(signal).trading.paperActivity(), isPaperActivity),
    kept(riskLimits, 'Risk & guardrails', signal => ws.session.apiFor(signal).trading.riskLimits(), isRiskLimits, { plural: true }),
    kept(policyHistory, 'Policy & change history', signal => ws.session.apiFor(signal).trading.policyHistory(), isPolicyHistory, { explain: policyHistoryErrorText }),
    kept(exposure, 'Paper positions & exposure', signal => ws.session.apiFor(signal).trading.exposure(), isExposure, { plural: true, explain: policyHistoryErrorText }),
    kept(orderHealth, 'Paper order & execution health', signal => ws.session.apiFor(signal).trading.orderHealth(), isOrderHealth, { explain: policyHistoryErrorText }),
    kept(performance, 'Paper performance & drawdown', signal => ws.session.apiFor(signal).trading.performance(), isPerformance, { plural: true, explain: policyHistoryErrorText }),
    kept(contestants, 'Paper contestants & promotion readiness', signal => ws.session.apiFor(signal).trading.contestants(), isContestants, { plural: true, explain: policyHistoryErrorText }),
  ];
  /** Detection, then the guardrails, the promotion readiness, the paper activity, the active limits, the policy
   * history, the paper positions, the paper order health, the paper performance and the paper contestants when the module
   * answers. A failure of any is shown on its own card, so it is not a failure of the screen; a lost session still is. */
  async function overview(again = false, signal?: AbortSignal) {
    await detect(again, signal);
    const found = status.state.get().value;
    if (found?.state !== 'available') {
      riskRegime.clear();
      for (const { settle } of keptCards) settle(found?.transient === true);
      return;
    }
    const card = async (record: RecordResource<Open>, load: (signal?: AbortSignal) => Promise<void>) => {
      if (!again && record.state.get().value) return;
      try { await load(signal); } catch (error) { if (isKind(error, 'unauthorized')) throw error; }
    };
    await Promise.all([card(riskRegime, readRiskRegime), ...keptCards.map(({ record, read }) => card(record, read))]);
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
    detect,
    riskRegime: riskRegime.state, promotion: promotion.state, paperActivity: paperActivity.state, riskLimits: riskLimits.state, policyHistory: policyHistory.state, exposure: exposure.state, orderHealth: orderHealth.state, performance: performance.state, contestants: contestants.state,
    overview,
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

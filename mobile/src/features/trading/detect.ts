import type { Open, ResearchModule } from '../../api/types';
import type { Api } from '../../api/endpoints';
import { ApiError, isKind } from '../../core/errors';
import { isRecord } from '../../core/format';
import { tradingDataProblem, type DataProblem } from './setup';
import { TRADING_REFUSAL_CODES, tradingRefusalText } from './terms';

export type TradingState = 'unknown' | 'not_installed' | 'module_disabled' | 'not_configured' | 'available' | 'forbidden' | 'unavailable';
export interface TradingStatus {
  state: TradingState; code: string | null;
  /** The answers that arrived. When Trading is available, a missing one has its reason beside it. */
  summary: Open | null; summaryProblem: string | null;
  status: Open | null; statusProblem: string | null;
  /** Why every market data read would be refused, or null. */
  dataProblem: DataProblem | null;
  module: ResearchModule | null;
  /** Nothing certain is known about the module, and asking again could give another answer. */
  transient: boolean;
}

const CONFIG_CODES = ['data_not_configured', 'data_config_invalid', 'connector_not_configured'];
export const TRADING_TEXT: Record<TradingState, string> = {
  unknown: 'Trading has not been checked yet.',
  not_installed: 'The Trading module is not installed on this instance.',
  module_disabled: 'The Trading module is installed but not enabled on this instance.',
  not_configured: 'Trading is enabled, but its market data is not set up yet. The server’s owner sets it up on the server.',
  available: 'The Trading module is enabled and this account can read it.',
  forbidden: 'The signed-in account does not have permission to read Trading data.',
  unavailable: 'Trading could not be read. Refresh to try again.',
};
export const TRADING_LABEL: Record<TradingState, string> = {
  unknown: 'Not known', not_installed: 'Not installed', module_disabled: 'Not enabled', not_configured: 'Setup needed',
  // The module answers. Whether its setup is complete is for the setup to say.
  available: 'Available', forbidden: 'No permission', unavailable: 'Not available',
};
/** A failure that may pass, so what was shown before may stay, marked as old. */
export const isTransient = (error: unknown) => isKind(error, 'unavailable', 'network', 'timeout', 'rate_limited') || (error instanceof ApiError && error.status === 408);
type Refusal = { state: TradingState; code: string | null };

/** Classify a Trading refusal by status and bounded code. Returns null when the error is not
 * about Trading at all (an expired session or a superseded request). */
export function classifyTradingError(error: unknown): Refusal | null {
  if (!(error instanceof ApiError)) return { state: 'unavailable', code: null };
  if (error.kind === 'unauthorized' || error.kind === 'stale') return null;
  // Only a missing route answers 404 without a code. With one, a record is missing instead.
  if (error.kind === 'not_found' && error.code === null) return { state: 'not_installed', code: null };
  if (error.kind === 'forbidden') return { state: 'forbidden', code: null };
  if (error.kind === 'conflict' && error.code === 'trading_module_disabled') return { state: 'module_disabled', code: error.code };
  if (error.kind === 'conflict' && error.code && CONFIG_CODES.includes(error.code)) return { state: 'not_configured', code: error.code };
  return { state: 'unavailable', code: error.code };
}

/** When neither route answers with a record, the refusal that says most about the module wins. */
const CERTAINTY: TradingState[] = ['module_disabled', 'forbidden', 'not_configured', 'unavailable', 'not_installed'];

/** Two route probes decide whether the module answers, and either is enough. The module list is informational and may
 * itself be refused. */
export async function detectTrading(api: Api): Promise<TradingStatus> {
  const [summary, status, modules] = await Promise.allSettled([api.trading.summary(), api.trading.status(), api.listModules()]);
  const module = modules.status === 'fulfilled' && Array.isArray(modules.value?.modules)
    ? modules.value.modules.find(item => item?.module_id === 'tessera.trading') ?? null : null;
  const refusals: Refusal[] = [];
  const read = (probe: PromiseSettledResult<Open>, absent: string): { value: Open | null; problem: string | null } => {
    if (probe.status === 'fulfilled' && isRecord(probe.value)) return { value: probe.value, problem: null };
    const reason: unknown = probe.status === 'rejected' ? probe.reason : null;
    const refusal = classifyTradingError(reason);
    if (!refusal) throw reason;
    refusals.push(refusal);
    return { value: null, problem: refusal.state === 'not_installed' ? absent : tradingErrorText(reason) };
  };
  const overview = read(summary, 'This server does not provide a Trading summary.');
  const data = read(status, 'The security master package is not installed on this instance.');
  // A data status that answered proves that market data can be read, whatever the summary says.
  const refused = refusals.find(({ code }) => code === 'data_not_configured' || code === 'data_config_invalid')?.code as DataProblem | undefined;
  const dataProblem = data.value ? null : refused ?? tradingDataProblem(overview.value);
  if (overview.value || data.value) {
    return { state: 'available', code: null, dataProblem, summary: overview.value, summaryProblem: overview.problem, status: data.value, statusProblem: data.problem, module, transient: false };
  }
  const refusal = refusals.sort((left, right) => CERTAINTY.indexOf(left.state) - CERTAINTY.indexOf(right.state))[0]!;
  // Missing market data says nothing against the module, so a summary that only failed for now still counts.
  const transient = (refusal.state === 'unavailable' || refusal.state === 'not_configured')
    && [summary, status].some(result => result.status === 'rejected' && isTransient(result.reason));
  return { ...refusal, dataProblem, summary: null, summaryProblem: null, status: null, statusProblem: null, module, transient };
}

/** Whether the Trading module is installed and enabled; null when the server does not say. A
 * refused module list leaves the answer to the Trading summary. */
export async function tradingOffered(api: Api): Promise<boolean | null> {
  try {
    const { modules } = await api.listModules();
    if (Array.isArray(modules)) return modules.some(item => item?.module_id === 'tessera.trading' && item.installed === true && item.enabled === true);
  } catch (error) { if (!classifyTradingError(error)) throw error; }
  try { return isRecord(await api.trading.summary()) ? true : null; } catch (error) {
    const refusal = classifyTradingError(error);
    if (!refusal) throw error;
    return refusal.state === 'module_disabled' || refusal.state === 'not_installed' ? false : null;
  }
}

/** Fixed text for a failed Trading read; null when the failure is not about Trading. */
export function tradingErrorText(error: unknown): string | null {
  const refusal = classifyTradingError(error);
  if (!refusal) return null;
  if (refusal.code && (refusal.state === 'unavailable' || TRADING_REFUSAL_CODES.includes(refusal.code))) return tradingRefusalText(refusal.code);
  if (error instanceof ApiError) {
    // Refused by this app before anything was sent; the message names the field.
    if (error.kind === 'invalid' && error.status === null) return error.message;
    if (error.kind === 'timeout') return 'The control plane did not answer in time, so this could not be read. Try again.';
  }
  return TRADING_TEXT[refusal.state];
}

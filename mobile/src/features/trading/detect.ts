import type { Open, ResearchModule } from '../../api/types';
import type { Api } from '../../api/endpoints';
import { ApiError } from '../../core/errors';

export type TradingState = 'unknown' | 'not_installed' | 'module_disabled' | 'not_configured' | 'available' | 'forbidden' | 'unavailable';
export interface TradingStatus { state: TradingState; code: string | null; status: Open | null; module: ResearchModule | null }

const CONFIG_CODES = ['data_not_configured', 'data_config_invalid', 'connector_not_configured'];
export const TRADING_TEXT: Record<TradingState, string> = {
  unknown: 'Trading has not been checked yet.',
  not_installed: 'Trading is not enabled on this server.',
  module_disabled: 'Trading is installed but not enabled on this server.',
  not_configured: 'Trading is enabled, but the operator has not finished configuring its data.',
  available: 'Trading data is readable.',
  forbidden: 'This identity may not read Trading data.',
  unavailable: 'Trading status could not be read. Pull to refresh to try again.',
};

/** Classify a Trading refusal by status and bounded code. Returns null when the error is not
 * about Trading at all (an expired session or a superseded request). */
export function classifyTradingError(error: unknown): { state: TradingState; code: string | null } | null {
  if (!(error instanceof ApiError)) return { state: 'unavailable', code: null };
  if (error.kind === 'unauthorized' || error.kind === 'stale') return null;
  if (error.kind === 'not_found') return { state: 'not_installed', code: null };
  if (error.kind === 'forbidden') return { state: 'forbidden', code: null };
  if (error.kind === 'conflict' && error.code === 'trading_module_disabled') return { state: 'module_disabled', code: error.code };
  if (error.kind === 'conflict' && error.code && CONFIG_CODES.includes(error.code)) return { state: 'not_configured', code: error.code };
  return { state: 'unavailable', code: error.code };
}

/** The route probe decides. The module list is informational and may itself be refused. */
export async function detectTrading(api: Api): Promise<TradingStatus> {
  const [probe, modules] = await Promise.allSettled([api.trading.status(), api.listModules()]);
  const found = modules.status === 'fulfilled' && Array.isArray(modules.value?.modules)
    ? modules.value.modules.find(item => item?.module_id === 'tessera.trading') ?? null : null;
  if (probe.status === 'fulfilled') return { state: 'available', code: null, status: probe.value, module: found };
  const refusal = classifyTradingError(probe.reason);
  if (!refusal) throw probe.reason;
  return { ...refusal, status: null, module: found };
}

const ARCHIVE_TEXT: Record<string, string> = {
  archive_status_busy: 'Another archive status read is running on the server. Try again later.',
  archive_not_configured: 'The operator has not configured a vendor archive.',
  archive_missing: 'The configured vendor archive folder does not exist on the server.',
  archive_unreadable: 'The server cannot list the configured vendor archive.',
  manifest_missing: 'The vendor archive has no manifest to verify against.',
};
const READ_TEXT: Record<string, string> = {
  sealed_window_refused: 'That date is inside a sealed evaluation window, so the server refused the read.',
  plan_seal_unreadable: 'The server could not read its plan seals, so it refused a dated read.',
  policy_ref_required: 'A policy reference or a plan pin digest is required for this read.',
};
export function tradingErrorText(error: unknown): string | null {
  const refusal = classifyTradingError(error);
  if (!refusal) return null;
  if (refusal.code) {
    const known = ARCHIVE_TEXT[refusal.code] ?? READ_TEXT[refusal.code];
    if (known) return known;
  }
  // A missing record on an enabled server is not a missing plugin; callers check that first.
  return `${TRADING_TEXT[refusal.state]}${refusal.code ? ` (${refusal.code})` : ''}`;
}

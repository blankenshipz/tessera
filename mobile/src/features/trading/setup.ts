import type { Open } from '../../api/types';
import { isRecord } from '../../core/format';
import { fieldLabel } from './terms';

/** What of the Trading setup is done and what is missing, aligned with desktop/trading-terms.mjs.
 * Only what the summary says counts; nothing is assumed to be set up. */
interface Part { done: boolean; value: string; next: string }
export interface SetupItem { key: string; label: string; state: 'done' | 'missing' | 'unknown' | 'optional'; value: string; next: string }
export interface TradingSetup { ready: boolean; dataOnly: boolean; detail: string; items: SetupItem[] }
export type DataProblem = 'data_not_configured' | 'data_config_invalid';

const DATA_GUIDE = 'The steps are in the “Research data” guide of the Tessera documentation (docs/research-data.md).';
const PLAN_GUIDE = 'The steps are in the “Trading module” guide of the Tessera documentation (docs/trading-module-v1.md).';
const MARKET_DATA: Readonly<Record<string, Part>> = {
  configured: { done: true, value: 'Set up', next: '' },
  no_source: { done: false, value: 'No Trading source yet', next: `Market data sources are added on the server by its owner. ${DATA_GUIDE}` },
  not_configured: { done: false, value: 'Not set up yet', next: `Market data is set up on the server by its owner, not in this app. ${DATA_GUIDE}` },
  invalid: { done: false, value: 'Settings cannot be used', next: `The market data settings on the server are unsafe or invalid. The server’s owner corrects them there. ${DATA_GUIDE}` },
  unusable: { done: false, value: 'No usable source', next: `The server’s owner corrects this on the server. ${DATA_GUIDE}` },
  unknown: { done: false, value: 'Not known', next: 'The server did not say whether market data is set up. Refresh to ask again.' },
};
const PLAN: Readonly<Record<string, Part>> = {
  locked: { done: true, value: 'Locked', next: '' },
  none: { done: false, value: 'None (data-only mode)', next: `When a strategy is ready to test, lock an experiment plan with a Trading section. The owner then selects it in the Trading module’s settings. ${PLAN_GUIDE}` },
  no_trading_extension: { done: false, value: 'The selected plan has no Trading section', next: `The owner selects a locked plan that has a Trading section in the Trading module’s settings. ${PLAN_GUIDE}` },
  unreadable: { done: false, value: 'The selected plan cannot be read', next: 'It may have been replaced by a newer version. The owner selects the current locked plan in the Trading module’s settings.' },
  unknown: { done: false, value: 'Not known', next: 'The server did not say whether a plan is locked. Refresh to ask again.' },
};
const SWITCH: Readonly<Record<string, Omit<Part, 'done'>>> = {
  engaged: { value: 'Engaged', next: '' },
  disengaged: { value: 'Not engaged', next: '' },
  not_configured: { value: 'Not reported here', next: 'It only stops simulated paper actions. Whoever runs the server can check it there.' },
  unknown: { value: 'Not known', next: 'Its state could not be read. Whoever runs the server can check it there.' },
};
const record = (value: unknown): Open => (isRecord(value) ? value : {});
const own = <T,>(table: Readonly<Record<string, T>>, key: unknown): T | undefined => (typeof key === 'string' && Object.hasOwn(table, key) ? table[key] : undefined);

export const SETUP_LABEL = { ready: 'Ready', setup: 'Setup needed' } as const;

// An answer that does not say is not the same as a part that is missing.
const partState = (part: Part, unknown: Part | undefined): SetupItem['state'] => (part.done ? 'done' : part === unknown ? 'unknown' : 'missing');

/** Why none of the configured sources can be used, or an empty text when one can. A server that
 * does not report whether a source is available or has a problem says nothing against it. */
function sourceBlockers(sources: Open[]): string {
  if (sources.some(item => item.available !== false && item.problem == null)) return '';
  // The licence of a package that is not installed is unknown, so its custody problem says nothing.
  const reasons = sources.map(item => `${issueText(item.available === false ? 'connector_unavailable' : item.problem)}${typeof item.connector_id === 'string' && item.connector_id ? ` (${item.connector_id})` : ''}`);
  return [...new Set(reasons)].join('; ');
}

/** `ready` needs both market data and a locked plan. Without a plan the module can only load data,
 * which is its data-only mode. */
export function tradingSetup(summary: unknown): TradingSetup {
  const value = record(summary); const vendor = record(value.vendor_data); const { plan } = record(value.posture);
  const sources = Array.isArray(vendor.sources) ? vendor.sources.map(record).filter(item => item.configured === true) : [];
  const blockers = vendor.config === 'configured' ? sourceBlockers(sources) : '';
  const data = (vendor.config === 'configured' && !sources.length ? MARKET_DATA.no_source : blockers ? MARKET_DATA.unusable : own(MARKET_DATA, vendor.config)) ?? MARKET_DATA.unknown!;
  const chosen = own(PLAN, plan) ?? PLAN.unknown!; const stop = own(SWITCH, record(value.kill_switch).state) ?? SWITCH.unknown!;
  const dataOnly = plan === 'none'; const ready = data.done && chosen.done;
  const dataState = partState(data, MARKET_DATA.unknown); const planState = partState(chosen, PLAN.unknown);
  const named = (state: SetupItem['state']) => [...(dataState === state ? ['market data'] : []), ...(planState === state ? ['a locked Trading plan'] : [])].join(' and ');
  const missing = named('missing'); const unknown = named('unknown');
  return {
    ready, dataOnly,
    detail: ready ? 'Market data is set up and a Trading plan is locked.' :
      `${dataOnly ? 'Trading runs in data-only mode: data can be loaded, but nothing that needs a plan can run. ' : ''}${[missing && `Still needed: ${missing}.`, blockers && `${blockers}.`, unknown && `Not known: ${unknown}.`].filter(Boolean).join(' ')}`,
    items: [
      { key: 'module', label: 'Trading module', state: 'done', value: 'Enabled', next: '' },
      { key: 'data', label: 'Market data', state: dataState, next: data.next,
        value: data.done ? `${data.value} (${sources.length} ${sources.length === 1 ? 'source' : 'sources'})` : blockers ? `${data.value}. ${blockers}` : data.value },
      { key: 'plan', label: 'Trading plan', state: planState, value: chosen.value, next: chosen.next },
      { key: 'kill_switch', label: 'Kill switch', state: 'optional', value: stop.value, next: stop.next },
    ],
  };
}

/** The refusal that every market data read of this server would give, or null. */
export const DATA_SETUP: Readonly<Record<DataProblem, { title: string; detail: string; next: string }>> = {
  data_not_configured: { title: 'Market data is not set up yet', next: MARKET_DATA.not_configured!.next,
    detail: 'The security master, proposals, lookup and vendor archive all read market data, and this server has none yet.' },
  data_config_invalid: { title: 'Market data settings cannot be used', next: MARKET_DATA.invalid!.next,
    detail: 'The security master, proposals, lookup and vendor archive cannot be read until the settings are corrected.' },
};
export function tradingDataProblem(summary: unknown): DataProblem | null {
  const { config } = record(record(summary).vendor_data);
  return config === 'not_configured' ? 'data_not_configured' : config === 'invalid' ? 'data_config_invalid' : null;
}

const ISSUES: Readonly<Record<string, string>> = {
  data_not_configured: 'Market data is not set up yet', data_invalid: 'The market data settings cannot be used',
  plan_none: 'No Trading plan is selected, so the module runs in data-only mode',
  plan_no_trading_extension: 'The selected plan has no Trading section', plan_unreadable: 'The selected Trading plan cannot be read',
  kill_switch_not_configured: 'The kill switch state is not reported here', kill_switch_unknown: 'The kill switch state could not be read',
  kill_switch_engaged: 'The kill switch is engaged, so simulated paper actions are refused',
  plugin_failed: 'An extension failed to load', connector_unavailable: 'The package for a data source is not installed',
  custody_tier_mismatch: 'The data class set for a data source does not match its licence, so it cannot be used',
  archive_missing: 'The archive folder does not exist', archive_unreadable: 'The archive folder cannot be read',
  archive_manifest_missing: 'The archive has no manifest',
};
function issueText(code: unknown): string {
  return own(ISSUES, code) ?? (typeof code === 'string' && /^[a-z0-9_]{1,64}$/.test(code) ? fieldLabel(code) : 'Unrecognised issue');
}
/** The issues in plain words, with an honest count. Anything not marked as information is a warning. */
export function tradingIssues(summary: unknown): { label: string; lines: string[] } {
  const value = record(summary); const issues = Array.isArray(value.issues) ? value.issues.map(record) : [];
  const lines = issues.map(({ severity, code, subject }) => {
    const text = issueText(code);
    // The parts of the summary itself are already named by the sentence.
    const about = typeof subject === 'string' && subject && !['vendor_data', 'posture', 'kill_switch'].includes(subject) ? ` (${subject})` : '';
    return { warning: severity !== 'info', text: `${severity === 'info' ? 'Note' : 'Warning'}: ${text}${about}` };
  });
  const warnings = lines.filter(line => line.warning).length; const notes = lines.length - warnings;
  const count = (total: number, name: string) => (total ? [`${total} ${name}${total === 1 ? '' : 's'}`] : []);
  const label = [...count(warnings, 'warning'), ...count(notes, 'note')].join(', ');
  return { label: label || (value.health === 'ok' ? 'None' : 'Needs attention'), lines: lines.map(line => line.text) };
}

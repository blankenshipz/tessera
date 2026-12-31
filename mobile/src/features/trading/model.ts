import type { Open } from '../../api/types';
import { isRecord, shown } from '../../core/format';
import { fieldLabel, tradingRefusalText } from './terms';

export const records = (value: unknown): Open[] => (Array.isArray(value) ? value.filter(isRecord) : []);

export function fieldValue(value: unknown): string {
  if (typeof value === 'boolean') return value ? 'yes' : 'no';
  if (typeof value === 'number' && !Number.isInteger(value)) return String(Number(value.toPrecision(6)));
  if (Array.isArray(value) && !value.some(item => typeof item === 'object' && item !== null)) return value.map(fieldValue).join(', ') || 'none';
  return shown(value);
}
/** [label, text] pairs, with the names of nested levels joined. */
export function flatFields(record: Open, prefix = '', depth = 0): [string, string][] {
  return Object.entries(record).flatMap(([key, value]): [string, string][] => {
    const label = prefix ? `${prefix} · ${fieldLabel(key).toLowerCase()}` : fieldLabel(key);
    return isRecord(value) && Object.keys(value).length && depth < 2 ? flatFields(value, label, depth + 1) : [[label, fieldValue(value)]];
  });
}
/** Records as the columns and cells of one table. */
export function tableOf(rows: Open[]): { headers: string[]; rows: string[][] } {
  const flat = rows.map(row => new Map(flatFields(row)));
  const headers = [...new Set(flat.flatMap(row => [...row.keys()]))];
  return { headers, rows: flat.map(row => headers.map(head => row.get(head) ?? 'not recorded')) };
}

export interface PageView { text: string; previous: number | null; next: number | null }
/** Where a server page lies in the whole; null when the page record is unusable. */
export function pageView(page: unknown): PageView | null {
  if (!isRecord(page)) return null;
  const { total, limit, offset, next_offset: next } = page;
  const whole = (value: unknown): value is number => Number.isSafeInteger(value) && (value as number) >= 0;
  if (!whole(total) || !whole(limit) || !whole(offset)) return null;
  return { text: offset < total ? `Showing ${offset + 1}–${Math.min(offset + limit, total)} of ${total}` : total ? `No rows here; ${total} in all` : 'No rows',
    previous: offset > 0 ? Math.max(0, offset - limit) : null, next: whole(next) ? next : null };
}

/** Why an answered study has no result, or null when it has one. */
export function studyProblem(value: Open): string | null {
  switch (value.state) {
    case 'ok': return null;
    case 'not_installed': return `The package ${shown(value.missing_package ?? value.package)} is not installed on this instance.`;
    case 'not_configured': return tradingRefusalText('data_not_configured');
    case 'config_invalid': return tradingRefusalText('data_config_invalid');
    case 'season_not_found': return 'That season is not recorded on this instance.';
    case 'refused': return `The paper record was refused${value.problem ? ` (${shown(value.problem)})` : ''}. It is not shown.`;
    default: return 'This view reported an unrecognised state.';
  }
}

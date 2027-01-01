/** Port of the pure helpers in desktop/view-tools.mjs. */
export function shown(value: unknown): string {
  if (value === null || value === undefined || value === '') return 'not recorded';
  return typeof value === 'object' ? JSON.stringify(value) : String(value);
}
/** A code this app has no words for, as readable text. Anything that is not a plain code is shown as it is. */
export function plainCode(value: unknown): string {
  return typeof value === 'string' && /^[a-z][a-z0-9]*(_[a-z0-9]+)+$/.test(value) ? value.replace(/_/g, ' ') : shown(value);
}
export function cents(value: unknown): string {
  return typeof value === 'number' && Number.isFinite(value) ? `${value} cents` : 'not recorded';
}
export function isDigest(value: unknown): value is string {
  return typeof value === 'string' && /^[0-9a-f]{64}$/.test(value);
}
export function isRevision(value: unknown): value is number {
  return Number.isSafeInteger(value) && (value as number) >= 1;
}
export function isIdentifier(value: unknown): value is string {
  return typeof value === 'string' && /^[A-Za-z0-9_-]{1,128}$/.test(value);
}
export function isText(value: unknown): value is string {
  return typeof value === 'string' && value.trim().length > 0;
}
export function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === 'object' && value !== null && !Array.isArray(value);
}
export function pretty(value: unknown): string { return JSON.stringify(value ?? null, null, 2); }
export function list(value: unknown): string {
  return Array.isArray(value) && value.length ? value.map(shown).join(', ') : 'none';
}
export function clock(ms: number): string {
  const date = new Date(ms);
  return `${String(date.getHours()).padStart(2, '0')}:${String(date.getMinutes()).padStart(2, '0')}`;
}
/** A server record as it is shown. The server marks a module config it reduced for this reader
 * (`config_withheld`), at any depth, so it is named as withheld and not shown as an empty one. */
export function withheldShown(value: unknown): unknown {
  if (Array.isArray(value)) return value.map(withheldShown);
  if (!isRecord(value)) return value;
  const { config_withheld: withheld, ...rest } = value;
  if (withheld !== true) return Object.fromEntries(Object.entries(value).map(([key, item]) => [key, withheldShown(item)]));
  const config = isRecord(value.config) ? value.config : {};
  return { ...rest, config: Object.keys(config).length ? { ...config, 'other settings': 'visible to the owner only' } : 'visible to the owner only' };
}

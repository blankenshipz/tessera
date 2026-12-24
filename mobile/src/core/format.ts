/** Port of the pure helpers in desktop/view-tools.mjs. */
export function shown(value: unknown): string {
  if (value === null || value === undefined || value === '') return 'not recorded';
  return typeof value === 'object' ? JSON.stringify(value) : String(value);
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

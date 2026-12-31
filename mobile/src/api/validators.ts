import { ApiError } from '../core/errors';
import type { PageArg } from './types';

/** Identifier and bound checks with the desktop's patterns. All throw before any request. */
export function invalid(message: string): never { throw new ApiError('invalid', message); }

function matching(pattern: RegExp, message: string) {
  return (value: unknown): string => {
    if (typeof value !== 'string' || !pattern.test(value)) invalid(message);
    return encodeURIComponent(value);
  };
}

export const resourceId = matching(/^[a-zA-Z0-9_-]{1,128}$/, 'Invalid resource identifier.');
export const operationId = matching(/^[0-9a-f]{32}$/, 'Invalid operation identifier.');
export const planDigest = matching(/^[0-9a-f]{64}$/, 'Invalid plan digest.');
export const agentName = matching(/^[a-z][a-z0-9_-]{0,63}$/, 'Invalid agent name.');
export const waveLabel = matching(/^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$/, 'Invalid wave label.');
export const experimentDefinitionId = matching(/^rexp_[0-9a-f]{32}$/, 'Invalid experiment identifier.');
export const securityId = matching(/^sm_[0-9a-f]{16}$/, 'Invalid security identifier.');
export const secProposalId = matching(/^smp_[0-9a-f]{32}$/, 'Invalid proposal identifier.');
export const seasonId = matching(/^[a-z0-9][a-z0-9_-]{0,63}$/, 'Invalid season identifier.');
export const scenario = matching(/^[a-z0-9_]{1,64}$/, 'Invalid preview scenario.');
export const ticker = matching(/^[A-Za-z0-9][A-Za-z0-9.-]{0,31}$/, 'Enter a ticker of at most 32 letters, digits, dots or hyphens.');
export const policyRef = matching(/^[a-z][a-z0-9_-]{0,63}@[a-f0-9]{64}$/, 'Invalid policy reference.');
export const pinDigest = matching(/^[a-f0-9]{64}$/, 'Invalid plan pin digest.');
const dayText = matching(/^[0-9]{4}-[0-9]{2}-[0-9]{2}$/, 'Enter a date as YYYY-MM-DD.');
const instantText = matching(/^[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}Z$/, 'Enter a time as YYYY-MM-DDTHH:MM:SSZ.');

export function day(value: unknown): string {
  const text = dayText(value);
  if (new Date(`${text}T00:00:00Z`).toJSON()?.slice(0, 10) !== text) invalid('Enter a date as YYYY-MM-DD.');
  return text;
}
export function instant(value: unknown): string {
  const text = instantText(value);
  if (!Number.isFinite(Date.parse(String(value)))) invalid('Enter a time as YYYY-MM-DDTHH:MM:SSZ.');
  return text;
}
/** Run and question identifiers may contain dots, but a bare dot segment would be
 * normalized out of the URL and address a different route. */
export function agentRunId(value: unknown): string {
  if (typeof value !== 'string' || !/^[A-Za-z0-9_.:-]{1,128}$/.test(value) || value === '.' || value === '..') {
    invalid('Invalid agent run or question identifier.');
  }
  return encodeURIComponent(value);
}
export function moduleId(value: unknown): string {
  if (typeof value !== 'string' || value.length > 200 || !/^[a-z][a-z0-9_]*(\.[a-z][a-z0-9_]*)+$/.test(value)) {
    invalid('Invalid module identifier.');
  }
  return encodeURIComponent(value);
}
export function validCommandKey(value: unknown): value is string {
  return typeof value === 'string' && /^[a-zA-Z0-9_-]{1,128}$/.test(value);
}
export function boundedInteger(value: unknown, min: number, max: number, message: string): number {
  if (!Number.isSafeInteger(value) || (value as number) < min || (value as number) > max) invalid(message);
  return value as number;
}
export function pageQuery({ offset = 0, limit = 100 }: PageArg = {}): string {
  boundedInteger(offset, 0, Number.MAX_SAFE_INTEGER, 'Invalid page bounds.');
  boundedInteger(limit, 1, 200, 'Invalid page bounds.');
  return `offset=${offset}&limit=${limit}`;
}
/** Trading pages are bounded at 100 items by the server. */
export function tradingPageQuery({ offset = 0, limit = 50 }: PageArg = {}): string {
  boundedInteger(limit, 1, 100, 'Invalid page bounds.');
  return pageQuery({ offset, limit });
}
export function interactionPageQuery(page: PageArg = {}): string {
  const query = pageQuery(page);
  if ((page.offset ?? 0) > 100000 || (page.limit ?? 100) > 100) invalid('Invalid page bounds.');
  return query;
}
export function oneOf<T extends string>(value: unknown, choices: readonly T[], message: string): T {
  if (!choices.includes(value as T)) invalid(message);
  return value as T;
}

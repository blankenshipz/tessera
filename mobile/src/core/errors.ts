import { redact } from './redact';

export type ApiErrorKind =
  | 'unauthorized' | 'forbidden' | 'not_found' | 'conflict' | 'invalid' | 'rate_limited'
  | 'unavailable' | 'network' | 'timeout' | 'unknown_outcome' | 'too_large' | 'stale'
  | 'protocol' | 'origin_rejected';

/** Carries a closed message only. Response text, request headers and the underlying
 * exception are never stored on it. */
export class ApiError extends Error {
  readonly kind: ApiErrorKind;
  readonly status: number | null;
  readonly code: string | null;

  constructor(kind: ApiErrorKind, message: string, extra: { status?: number; code?: string | null; token?: string } = {}) {
    super(redact(message, extra.token));
    this.name = 'ApiError';
    this.kind = kind;
    this.status = extra.status ?? null;
    this.code = extra.code ?? null;
  }

  toJSON() {
    return { name: this.name, kind: this.kind, status: this.status, code: this.code, message: this.message };
  }
}

export const MESSAGES = {
  stale: 'Connection changed.',
  cancelled: 'The request was cancelled.',
  noConnection: 'Select an authenticated connection first.',
  unavailable: 'Control plane unavailable.',
  timeout: 'Control plane did not answer in time.',
  unknownOutcome: 'Command outcome is unknown. Reconnect to this connection and inspect its history before retrying.',
  tooLarge: 'Control response is too large.',
  artifactTooLarge: 'Artifact retrieval is too large.',
  protocol: 'The control plane returned an unreadable response.',
  redirected: 'The server redirected this request. Redirects are refused so the credential stays with the endpoint it was entered for.',
  originRejected: 'The control plane refused this request because it carried a browser Origin header. This build is not sending native requests.',
  commandKey: 'An explicit command identifier is required.',
  held: 'Restored or unverified control state is read-only.',
  offline: 'Control plane is offline; displayed context may be stale. Reconnect or Refresh before a new command.',
  changed: 'Connection or project changed.',
} as const;

const ACTIONS: Record<number, string> = {
  401: 'Reconnect with a current control-plane credential; the session may have expired or been revoked.',
  403: 'Reconnect with an authorized identity and check project/action scope. No approval was inferred.',
  404: 'Refresh the selected project; the record may be unavailable to this identity.',
  409: 'Refresh and inspect the current revision and history before retrying. No stale approval was applied.',
  422: 'Check the form fields and required execution specification, then submit again.',
  429: 'Wait before retrying; inspect command history first if a command was submitted.',
};

export function statusMessage(status: number): string {
  if (status === 503) {
    return 'Control plane is unavailable or not ready (503). Check service readiness and schema compatibility, then reconnect.';
  }
  return `Control request failed (${status}). ${ACTIONS[status] ?? 'Inspect service status and command history before retrying.'}`;
}

/** Refusals whose code says more than their status, with the desktop's wording. */
const REFUSALS = new Map<string, string>([
  ['409 module_disabled_on_server', 'This campaign needs a domain module that is not enabled on this server. The owner can enable it on the Modules page, then try again.'],
  ['409 module_not_activated_on_project', 'This project does not use the domain module that the campaign names. The owner adds it under Domain modules in the project.'],
  ['400 module_not_installed', 'This module is not installed on the server. An operator installs its packages and restarts the control service.'],
]);
export function refusalMessage(status: number, code: string | null): string {
  return REFUSALS.get(`${status} ${code}`) ?? statusMessage(status);
}

export function statusKind(status: number): ApiErrorKind {
  if (status === 401) return 'unauthorized';
  if (status === 403) return 'forbidden';
  if (status === 404) return 'not_found';
  if (status === 409) return 'conflict';
  if (status === 429) return 'rate_limited';
  if (status >= 500) return 'unavailable';
  if (status >= 400) return 'invalid';
  return 'protocol';
}

/** Text that is safe to show. Unknown exceptions become a fixed sentence. */
export function errorText(error: unknown): string {
  if (error instanceof ApiError || error instanceof UserError) return error.message;
  return 'Something went wrong. Refresh and try again.';
}

/** A message written by this app for the person using it. */
export class UserError extends Error {
  constructor(message: string) {
    super(redact(message));
    this.name = 'UserError';
  }
}

/** What a proxy (502, 504) or the control plane itself (503) sends while there is no service. */
export const OUTAGE_STATUSES: readonly number[] = [502, 503, 504];

/** Whether a request failed because the control plane was out of reach or not ready. */
export function isOutage(error: unknown): boolean {
  return isKind(error, 'network', 'timeout') || (error instanceof ApiError && error.status !== null && OUTAGE_STATUSES.includes(error.status));
}

/** HTTP 408: the server gave up waiting for this request. Unlike other 4xx answers to a read, it can change
 * by asking again. Its kind stays `invalid`, so commands treat it as before. */
export const isRequestTimeout = (error: unknown): boolean => error instanceof ApiError && error.status === 408;

export function isKind(error: unknown, ...kinds: ApiErrorKind[]): error is ApiError {
  return error instanceof ApiError && kinds.includes(error.kind);
}

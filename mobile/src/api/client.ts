import { validControlToken } from '../core/credential';
import { ApiError, MESSAGES, OUTAGE_STATUSES, statusKind, refusalMessage, type ApiErrorKind } from '../core/errors';
import { normalizeEndpoint, originOf } from '../core/url';
import type { Identity } from './types';
import { validCommandKey } from './validators';

/** Recorded by the control plane on each decision. It is a label and grants nothing. */
export const OWNER_AUTOMATION_LABEL = 'mobile-owner';
export const JSON_LIMIT = 4 * 1024 * 1024;
export const ARTIFACT_LIMIT = 64 * 1024 * 1024;
const ERROR_BODY_LIMIT = 64 * 1024;
const ORIGIN_DETAIL = 'Browser origins are not accepted.';

export interface ResponseLike {
  ok: boolean; status: number; redirected?: boolean; url?: string;
  headers: { get(name: string): string | null };
  body?: { getReader?: () => { read(): Promise<{ done: boolean; value?: Uint8Array | undefined }>; cancel(): Promise<void> } } | null;
  arrayBuffer(): Promise<ArrayBuffer>;
}
export interface RequestLike {
  method: string; headers: Record<string, string>; body?: string; redirect: 'error'; signal: AbortSignal;
  credentials: 'omit';
}
export type FetchImpl = (url: string, init: RequestLike) => Promise<ResponseLike>;

export interface ClientDeps {
  fetchImpl: FetchImpl;
  newCommandId: () => string;
  setTimer: (fn: () => void, ms: number) => unknown;
  clearTimer: (handle: unknown) => void;
  timeoutMs?: number;
}

/** Holds the bearer token. It never leaves the session layer. */
export interface Connection {
  readonly profileId: string; readonly origin: string; readonly token: string; readonly generation: number;
  /** Null while the credential is only a candidate being probed. */
  identity: Identity | null;
}

export interface ClientHooks {
  isCurrent(connection: Connection): boolean;
  onUnauthorized(connection: Connection): void;
  onHealth(connection: Connection, health: 'online' | 'offline'): void;
}
export interface RequestOptions { signal?: AbortSignal | undefined; timeoutMs?: number | undefined }

interface Exchange<T> {
  connection: Connection; method: 'GET' | 'POST' | 'PUT' | 'DELETE'; path: string; headers: Record<string, string>;
  body?: string; options: RequestOptions; limit: number; tooLarge: string;
  read(bytes: Uint8Array, response: ResponseLike): T;
}

export class ControlClient {
  #pending = new Set<AbortController>();
  /** Requests settle out of order; only the newest one may change the displayed health. */
  #newest = 0;

  constructor(private readonly deps: ClientDeps, private readonly hooks: ClientHooks) {}

  get<T>(connection: Connection, path: string, options: RequestOptions = {}): Promise<T> {
    return this.#exchange<T>({ connection, method: 'GET', path, options, headers: { Accept: 'application/json' },
      limit: JSON_LIMIT, tooLarge: MESSAGES.tooLarge, read: parseJson });
  }

  async send<T>(connection: Connection, method: 'POST' | 'PUT' | 'DELETE', path: string, body: unknown, key?: string,
    options: RequestOptions = {}): Promise<T> {
    const command = key === undefined ? this.deps.newCommandId() : key;
    if (!validCommandKey(command)) throw new ApiError('invalid', MESSAGES.commandKey);
    return this.#exchange<T>({ connection, method, path, options, body: JSON.stringify(body),
      headers: { Accept: 'application/json', 'Content-Type': 'application/json', 'Idempotency-Key': command,
        // The control plane refuses bare root-owner decisions, so the owner credential is
        // labelled as owner-operated from a phone. Other identities never send a label.
        ...(connection.identity?.kind === 'local_owner' ? { 'X-Tessera-Automation': OWNER_AUTOMATION_LABEL } : {}) },
      limit: JSON_LIMIT, tooLarge: MESSAGES.tooLarge, read: parseJson });
  }

  bytes(connection: Connection, path: string, maxBytes: number, options: RequestOptions = {}): Promise<{ content: Uint8Array; sha256: string | null }> {
    return this.#exchange({ connection, method: 'GET', path, headers: {}, options: { timeoutMs: 120000, ...options },
      limit: maxBytes, tooLarge: MESSAGES.artifactTooLarge,
      read: (content, response) => ({ content, sha256: response.headers.get('x-tessera-artifact-sha256') }) });
  }

  /** Public liveness route. Sends no credential, so it can be used to diagnose an endpoint. */
  async live(origin: string): Promise<{ reachable: boolean; status: number | null }> {
    checkOrigin(origin);
    const controller = new AbortController();
    this.#pending.add(controller);
    const timer = this.deps.setTimer(() => controller.abort(), this.deps.timeoutMs ?? 15000);
    try {
      const response = await this.deps.fetchImpl(`${origin}/health/live`, { method: 'GET', headers: { Accept: 'application/json' },
        redirect: 'error', credentials: 'omit', signal: controller.signal });
      return { reachable: true, status: response.status };
    } catch { return { reachable: false, status: null }; } finally {
      this.deps.clearTimer(timer); this.#pending.delete(controller);
    }
  }

  abortAll(): void {
    for (const controller of [...this.#pending]) controller.abort();
    this.#pending.clear();
  }

  async #exchange<T>(request: Exchange<T>): Promise<T> {
    const { connection, method, path, options } = request;
    checkOrigin(connection.origin);
    if (!validControlToken(connection.token)) throw new ApiError('invalid', 'Invalid connection credentials.');
    if (!/^\/[^\s\\#]*$/.test(path) || path.includes('//') || path.split('?')[0]!.split('/').some(part => part === '..' || part === '.')) {
      throw new ApiError('invalid', 'Invalid request path.');
    }
    const command = method !== 'GET';
    const fail = (kind: ApiErrorKind, message: string, extra: { status?: number; code?: string | null } = {}) =>
      new ApiError(kind, message, { ...extra, token: connection.token });
    // A candidate probe must not affect the health of the active connection.
    const freshness = connection.identity === null ? null : ++this.#newest;
    const health = (value: 'online' | 'offline') => {
      if (freshness !== null && freshness === this.#newest && this.hooks.isCurrent(connection)) this.hooks.onHealth(connection, value);
    };
    const requireCurrent = () => { if (!this.hooks.isCurrent(connection)) throw fail('stale', MESSAGES.stale); };

    const controller = new AbortController();
    let timedOut = false;
    const cancel = () => controller.abort();
    if (options.signal?.aborted) throw fail('stale', MESSAGES.cancelled);
    options.signal?.addEventListener('abort', cancel);
    this.#pending.add(controller);
    const timer = this.deps.setTimer(() => { timedOut = true; controller.abort(); }, options.timeoutMs ?? this.deps.timeoutMs ?? 15000);
    try {
      const response = await this.deps.fetchImpl(connection.origin + path, {
        method, redirect: 'error', credentials: 'omit', signal: controller.signal,
        headers: { Authorization: `Bearer ${connection.token}`, ...request.headers },
        ...(request.body === undefined ? {} : { body: request.body }),
      });
      requireCurrent();
      // `redirect: 'error'` is not honoured by every native network stack.
      if (response.redirected === true || (response.url && originOf(response.url) !== connection.origin)) {
        throw fail('protocol', MESSAGES.redirected);
      }
      if (!response.ok) {
        const { code, detail } = await readRefusal(response);
        requireCurrent();
        if (response.status === 401) this.hooks.onUnauthorized(connection);
        // 502 and 504 come from a proxy in front of a control plane that is not answering.
        if (OUTAGE_STATUSES.includes(response.status)) health('offline');
        if (response.status === 403 && detail === ORIGIN_DETAIL) throw fail('origin_rejected', MESSAGES.originRejected, { status: 403 });
        throw fail(statusKind(response.status), refusalMessage(response.status, code), { status: response.status, code });
      }
      const bytes = await readBounded(response, request.limit, () => fail('too_large', request.tooLarge));
      requireCurrent();
      const result = request.read(bytes, response);
      health('online');
      return result;
    } catch (error) {
      if (error instanceof ApiError) throw error;
      // A cancelled read says nothing about the server.
      const cancelled = controller.signal.aborted && !timedOut;
      // An unreadable body still came from a server that answered.
      if (!cancelled && !(error instanceof UnreadableBody)) health('offline');
      if (command) throw fail('unknown_outcome', MESSAGES.unknownOutcome);
      if (cancelled) throw fail('stale', this.hooks.isCurrent(connection) ? MESSAGES.cancelled : MESSAGES.stale);
      if (timedOut) throw fail('timeout', MESSAGES.timeout);
      if (error instanceof UnreadableBody) throw fail('protocol', MESSAGES.protocol);
      throw fail('network', MESSAGES.unavailable);
    } finally {
      this.deps.clearTimer(timer);
      options.signal?.removeEventListener('abort', cancel);
      this.#pending.delete(controller);
    }
  }
}

class UnreadableBody extends Error {}

function parseJson<T>(bytes: Uint8Array): T {
  try { return JSON.parse(new TextDecoder().decode(bytes)) as T; } catch { throw new UnreadableBody(); }
}

function checkOrigin(origin: string): void {
  let normalized: string | null = null;
  try { normalized = normalizeEndpoint(origin, { allowInsecureHttp: true }); } catch { /* reported below */ }
  if (normalized !== origin) throw new ApiError('invalid', 'Invalid control-plane URL.');
}

async function readBounded(response: ResponseLike, limit: number, tooLarge: () => Error): Promise<Uint8Array> {
  if (Number(response.headers.get('content-length') ?? 0) > limit) throw tooLarge();
  const reader = response.body?.getReader?.();
  if (!reader) {
    const whole = new Uint8Array(await response.arrayBuffer());
    if (whole.byteLength > limit) throw tooLarge();
    return whole;
  }
  const chunks: Uint8Array[] = []; let size = 0;
  try {
    for (;;) {
      const part = await reader.read();
      if (part.done || !part.value) break;
      size += part.value.byteLength;
      if (size > limit) throw tooLarge();
      chunks.push(part.value);
    }
  } finally { await reader.cancel().catch(() => {}); }
  const result = new Uint8Array(size); let at = 0;
  for (const chunk of chunks) { result.set(chunk, at); at += chunk.byteLength; }
  return result;
}

/** Only a bounded machine code and the one known middleware sentence are ever looked at. */
async function readRefusal(response: ResponseLike): Promise<{ code: string | null; detail: string | null }> {
  try {
    const body: unknown = parseJson(await readBounded(response, ERROR_BODY_LIMIT, () => new UnreadableBody()));
    const { code, detail } = (body ?? {}) as { code?: unknown; detail?: unknown };
    return { code: typeof code === 'string' && /^[a-z0-9_]{1,64}$/.test(code) ? code : null,
      detail: detail === ORIGIN_DETAIL ? ORIGIN_DETAIL : null };
  } catch { return { code: null, detail: null }; }
}

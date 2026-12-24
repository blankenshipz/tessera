import { createHash } from 'node:crypto';
import { createApp } from '../src/app';
import type { FetchImpl, RequestLike, ResponseLike } from '../src/api/client';
import { hasTokenRun } from '../src/core/redact';
import type { AppPhase, Platform } from '../src/platform/types';

/** Built at run time: no token-shaped literal exists in the repository. */
export const makeToken = (letter = 'A') => letter.repeat(43);
export const digest = (letter = 'a') => letter.repeat(64);
export const ORIGIN = 'https://control.example.test';
export const tick = async (times = 12) => { for (let index = 0; index < times; index++) await Promise.resolve(); };

export interface Call { url: string; path: string; method: string; headers: Record<string, string>; body: unknown; signal: AbortSignal }
export interface Reply { status?: number; json?: unknown; bytes?: Uint8Array; headers?: Record<string, string>; redirected?: boolean; url?: string; stream?: boolean }
export type Handler = (call: Call) => Reply | Promise<Reply>;

export function response({ status = 200, json, bytes, headers = {}, redirected = false, url = '', stream = false }: Reply): ResponseLike {
  const content = bytes ?? new TextEncoder().encode(JSON.stringify(json === undefined ? {} : json));
  const lower = Object.fromEntries(Object.entries(headers).map(([name, value]) => [name.toLowerCase(), value]));
  let sent = false;
  return { ok: status >= 200 && status < 300, status, redirected, url, headers: { get: name => lower[name.toLowerCase()] ?? null },
    body: stream ? { getReader: () => ({ read: async () => { if (sent) return { done: true }; sent = true; return { done: false, value: content }; }, cancel: async () => {} }) } : null,
    arrayBuffer: async () => new Uint8Array(content).buffer };
}

/** Routes are "METHOD /path" (query ignored) or a function; the last match wins, so a test can
 * add a more specific answer later. An unknown route is a 404. */
export function fakeFetch(routes: Record<string, Reply | Handler> = {}) {
  const calls: Call[] = [];
  const fetchImpl: FetchImpl = async (url: string, init: RequestLike) => {
    const path = url.replace(/^https?:\/\/[^/]+/, '');
    const call: Call = { url, path, method: init.method, headers: init.headers, body: init.body === undefined ? undefined : JSON.parse(init.body), signal: init.signal };
    calls.push(call);
    const route = routes[`${init.method} ${path}`] ?? routes[`${init.method} ${path.split('?')[0]}`];
    const aborted = new Promise<never>((_resolve, reject) => {
      if (init.signal.aborted) reject(new Error('aborted'));
      init.signal.addEventListener('abort', () => reject(new Error('aborted')));
    });
    aborted.catch(() => {});
    return response(await Promise.race([Promise.resolve(typeof route === 'function' ? route(call) : route ?? { status: 404 }), aborted]));
  };
  return { fetchImpl, calls, routes, sent: (key: string) => calls.filter(call => `${call.method} ${call.path.split('?')[0]}` === key) };
}

export function fakeClock(start = Date.UTC(2030, 0, 1)) {
  let now = start; let id = 0;
  const timers = new Map<number, { at: number; fn: () => void }>();
  return {
    now: () => now, pending: () => timers.size,
    setTimer: (fn: () => void, ms: number) => { timers.set(++id, { at: now + ms, fn }); return id; },
    clearTimer: (handle: unknown) => { timers.delete(handle as number); },
    /** Runs due timers in order and lets promises settle between them. */
    async advance(ms: number) {
      const until = now + ms;
      for (;;) {
        const due = [...timers].filter(([, timer]) => timer.at <= until).sort((left, right) => left[1].at - right[1].at)[0];
        if (!due) break;
        timers.delete(due[0]); now = due[1].at; due[1].fn();
        await tick();
      }
      now = until;
      await tick();
    },
  };
}

export function fakeSecureStore() {
  const items = new Map<string, string>(); const log: string[] = []; const guarded = new Set<string>(); const state = { canAuthenticate: false, locked: false };
  return { items, log, guarded, state,
    get: async (key: string) => { if (state.locked) throw new Error('locked'); return items.get(key) ?? null; },
    set: async (key: string, value: string, { requireAuthentication }: { requireAuthentication: boolean }) => { items.set(key, value); log.push(`set ${key}`); if (requireAuthentication) guarded.add(key); },
    remove: async (key: string) => { items.delete(key); log.push(`remove ${key}`); }, canAuthenticate: () => state.canAuthenticate };
}
export function fakeKv() {
  const items = new Map<string, string>(); const log: string[] = [];
  return { items, log, get: async (key: string) => items.get(key) ?? null, remove: async (key: string) => { items.delete(key); },
    // The same guard as src/platform/kv.ts.
    set: async (key: string, value: string) => { if (hasTokenRun(value)) throw new Error('Refusing to store a value that looks like a credential.'); items.set(key, value); log.push(`set ${key}`); } };
}

export const HUMAN = { principal_id: 'person1', org_id: 'org1', role: 'human', kind: 'human_session' };
export const OWNER = { principal_id: 'owner1', org_id: 'org1', role: 'human', kind: 'local_owner' };
export const AGENT = { principal_id: 'agent1', org_id: 'org1', role: 'agent', kind: 'agent_session' };

export function harness({ identity = HUMAN as Record<string, unknown>, routes = {} as Record<string, Reply | Handler>, cleartextBuild = false } = {}) {
  const net = fakeFetch({ 'GET /me': { json: identity }, 'GET /recovery': { json: { recovery_hold: false, state: 'active' } }, ...routes });
  const clock = fakeClock(); const secure = fakeSecureStore(); const kv = fakeKv();
  const phases = new Set<(phase: AppPhase) => void>(); const shared: { name: string; content: Uint8Array }[] = []; const copied: string[] = [];
  const picked = { text: null as string | null };
  let ids = 0;
  const platform: Platform = {
    fetchImpl: net.fetchImpl, secure, kv, clock, random: () => 0.5, randomUUID: () => `00000000-0000-4000-8000-${String(++ids).padStart(12, '0')}`,
    sha256: async bytes => createHash('sha256').update(bytes).digest('hex'),
    shareFile: async (name, content, _type, wanted) => { if (!wanted()) return false; shared.push({ name, content }); return true; },
    pickTextFile: async () => picked.text, copyText: async text => { copied.push(text); },
    onAppPhase: listener => { phases.add(listener); return () => { phases.delete(listener); }; },
    build: { cleartextBuild, isExpoGo: false },
  };
  const app = createApp(platform);
  return { app, platform, net, clock, secure, kv, shared, copied, picked, phase: (phase: AppPhase) => { for (const listener of [...phases]) listener(phase); },
    connect: (token = makeToken()) => app.session.connect({ name: 'Lab', url: ORIGIN, allowInsecureHttp: false, token }) };
}
export const PROJECT = { id: 'proj1', name: 'Optics' };
/** A signed-in app with a selected project. */
export async function signedIn(options: Parameters<typeof harness>[0] = {}) {
  const made = harness(options);
  await made.connect();
  made.app.workspace.select(PROJECT);
  return made;
}

import { ControlClient, type Connection } from '../api/client';
import { createApi, type Api } from '../api/endpoints';
import type { Identity, Recovery } from '../api/types';
import { validControlToken } from '../core/credential';
import { ApiError, MESSAGES, UserError } from '../core/errors';
import { hasTokenRun } from '../core/redact';
import { createStore } from '../core/store';
import { normalizeEndpoint } from '../core/url';
import type { Platform } from '../platform/types';
import { validName, type Profile, type ProfileStore } from './profiles';

/** What screens may know about the session. There is no token on it. */
export interface SessionStatus {
  profileId: string; name: string; endpoint: string; principalId: string; organizationId: string;
  role: string | null; kind: string | null; projectId: string | null; expiresAt: string | null; health: 'online' | 'offline';
}
export interface SessionState { status: SessionStatus | null; held: boolean; endedReason: string | null; lastOnlineAt: number | null }
export interface ConnectInput {
  profileId?: string | undefined; name: string; url: string; allowInsecureHttp: boolean; token: string; requireAuthentication?: boolean;
}

export const EXPIRED = 'Reconnect with a current control-plane credential; the session may have expired or been revoked.';
export const HELD_BANNER = 'Restored history — read-only. Changes and execution are blocked. The original control plane and its jobs may still be active; activity after the backup is unknown.';

export function recoveryHeld(value: Recovery): boolean {
  if (!value || typeof value.recovery_hold !== 'boolean' || value.state !== (value.recovery_hold ? 'held_restore' : 'active')) {
    throw new UserError('The control plane did not return a supported recovery state.');
  }
  return value.recovery_hold;
}

export class SessionManager {
  readonly state = createStore<SessionState>({ status: null, held: false, endedReason: null, lastOnlineAt: null });
  readonly client: ControlClient;
  readonly api: Api;
  #active: Connection | null = null;
  #generation = 0;
  #endListeners = new Set<() => void>();

  constructor(private readonly platform: Platform, private readonly profiles: ProfileStore, timeoutMs?: number) {
    this.client = new ControlClient({ fetchImpl: platform.fetchImpl, newCommandId: platform.randomUUID,
      setTimer: platform.clock.setTimer, clearTimer: platform.clock.clearTimer, ...(timeoutMs ? { timeoutMs } : {}) }, {
      isCurrent: connection => connection.generation === this.#generation,
      onUnauthorized: connection => { if (this.#active === connection) this.#end(EXPIRED); },
      onHealth: (connection, health) => { if (this.#active === connection) this.#setHealth(health); },
    });
    this.api = this.apiFor();
  }

  /** The same API with reads bound to a cancellation signal (used by polling). */
  apiFor(signal?: AbortSignal): Api { return createApi(this.client, () => this.#active, { signal }); }

  generation(): number { return this.#generation; }
  status(): SessionStatus | null { return this.state.get().status; }
  online(): boolean { return this.status()?.health === 'online'; }
  held(): boolean { return this.state.get().held; }
  canMutate(): boolean { return this.online() && !this.held(); }
  /** Runs whenever a session ends: lock, sign-out, switch or expiry. */
  onEnd(listener: () => void): () => void { this.#endListeners.add(listener); return () => { this.#endListeners.delete(listener); }; }

  /** Validate, probe `/me`, and only then store the credential. */
  async connect(input: ConnectInput): Promise<SessionStatus> {
    const name = validName(input.name);
    const origin = normalizeEndpoint(input.url.trim(), { allowInsecureHttp: input.allowInsecureHttp });
    // The profile listing could not be stored; see `validName`.
    if (hasTokenRun(origin)) throw new UserError('This address contains 43 or more letters, digits or hyphens in a row, which looks like a credential. Use a shorter host name.');
    if (!validControlToken(input.token)) throw new UserError('Invalid connection credentials.');
    if (origin.startsWith('http:') && !this.platform.build.cleartextBuild) {
      throw new UserError('This build does not permit unencrypted HTTP. Use HTTPS or a cleartext-enabled build.');
    }
    const existing = input.profileId ? this.profiles.get(input.profileId) : null;
    const profile: Profile = { id: existing?.id ?? this.platform.randomUUID().replace(/-/g, '').toLowerCase(), name, origin,
      allowInsecureHttp: input.allowInsecureHttp, createdAt: existing?.createdAt || new Date(this.platform.clock.now()).toISOString() };
    return this.#open(profile, input.token, () => this.profiles.save(profile, input.token, input.requireAuthentication === true));
  }

  /** Re-read the stored token and probe again. */
  async unlock(profileId: string): Promise<SessionStatus> {
    const profile = this.profiles.get(profileId);
    if (!profile) throw new UserError('This connection profile no longer exists.');
    let token: string | null;
    try { token = await this.profiles.token(profileId); } catch { throw new UserError('The stored credential could not be unlocked on this device.'); }
    if (token === null) throw new UserError('Credential needed. Enter it again for this profile.');
    return this.#open(profile, token, async () => {});
  }

  async #open(profile: Profile, token: string, persist: () => Promise<void>): Promise<SessionStatus> {
    this.#end(null);
    const generation = this.#generation;
    const requireCurrent = () => { if (generation !== this.#generation) throw new ApiError('stale', MESSAGES.stale); };
    const candidate: Connection = { profileId: profile.id, origin: profile.origin, token, generation, identity: null };
    let identity: Identity;
    try { identity = await this.client.get<Identity>(candidate, '/me'); } catch (error) {
      if (error instanceof ApiError && error.status === 400) {
        throw new UserError(`${error.message} The server may not list this hostname in --trusted-host.`);
      }
      throw error;
    }
    requireCurrent();
    if (typeof identity?.principal_id !== 'string' || typeof identity.org_id !== 'string') {
      throw new UserError('The endpoint did not return an authenticated identity.');
    }
    await persist();
    requireCurrent();
    // Writes stay fenced until the recovery state is known.
    const held = recoveryHeld(await this.client.get<Recovery>(candidate, '/recovery'));
    requireCurrent();
    this.#active = { ...candidate, identity };
    const status: SessionStatus = { profileId: profile.id, name: profile.name, endpoint: profile.origin, principalId: identity.principal_id,
      organizationId: identity.org_id, role: identity.role ?? null, kind: identity.kind ?? null, projectId: identity.project_id ?? null,
      expiresAt: identity.expires_at ?? null, health: 'online' };
    this.state.set({ status, held, endedReason: null, lastOnlineAt: this.platform.clock.now() });
    return status;
  }

  /** A hold can be placed or lifted while the app is open. An unreadable answer fails closed. */
  async refreshRecovery(signal?: AbortSignal): Promise<void> {
    const generation = this.#generation;
    const value = await (signal ? this.apiFor(signal) : this.api).recovery();
    if (generation !== this.#generation) return;
    try { const held = recoveryHeld(value); this.state.set(state => ({ ...state, held })); } catch (error) {
      this.state.set(state => ({ ...state, held: true }));
      throw error;
    }
  }

  lock(reason: string | null = null): void { this.#end(reason); }

  async signOut(): Promise<void> {
    const id = this.status()?.profileId;
    this.#end(null);
    if (id) await this.profiles.forgetToken(id);
  }

  diagnose(url: string, allowInsecureHttp: boolean) { return this.client.live(normalizeEndpoint(url.trim(), { allowInsecureHttp })); }

  #setHealth(health: 'online' | 'offline') {
    this.state.set(state => (state.status ? { ...state, status: state.status.health === health ? state.status : { ...state.status, health },
      lastOnlineAt: health === 'online' ? this.platform.clock.now() : state.lastOnlineAt } : state));
  }

  #end(reason: string | null) {
    this.#generation++;
    this.#active = null;
    this.client.abortAll();
    this.state.set({ status: null, held: false, endedReason: reason, lastOnlineAt: null });
    for (const listener of this.#endListeners) listener();
  }
}

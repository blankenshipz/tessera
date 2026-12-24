import { UserError } from '../core/errors';
import { isRecord } from '../core/format';
import { hasTokenRun } from '../core/redact';
import { createStore } from '../core/store';
import { normalizeEndpoint } from '../core/url';
import type { KeyValue, SecureStorage } from '../platform/types';

export const PROFILES_KEY = 'tessera.profiles.v1';
export const tokenKey = (profileId: string) => `tessera.token.${profileId}`;

/** Non-secret metadata. The token lives in secure storage under `tokenKey(id)`. */
export interface Profile { id: string; name: string; origin: string; allowInsecureHttp: boolean; createdAt: string;
  /** The stored token needs device authentication to read. */ deviceAuth?: boolean }
export interface ProfileEntry extends Profile { needsCredential: boolean }

function parseProfiles(raw: string | null): Profile[] {
  let value: unknown;
  try { value = JSON.parse(raw ?? '[]'); } catch { return []; }
  if (!Array.isArray(value)) return [];
  const seen = new Set<string>();
  return value.flatMap((item): Profile[] => {
    if (!isRecord(item) || typeof item.id !== 'string' || !/^[0-9a-f]{32}$/.test(item.id) || seen.has(item.id) ||
        typeof item.name !== 'string' || !item.name.trim() || item.name.length > 200 || typeof item.origin !== 'string') return [];
    const allowInsecureHttp = item.allowInsecureHttp === true;
    try { if (normalizeEndpoint(item.origin, { allowInsecureHttp }) !== item.origin) return []; } catch { return []; }
    seen.add(item.id);
    return [{ id: item.id, name: item.name, origin: item.origin, allowInsecureHttp, createdAt: typeof item.createdAt === 'string' ? item.createdAt : '',
      deviceAuth: item.deviceAuth === true }];
  });
}

export function validName(name: string): string {
  const text = name.trim();
  if (!text || text.length > 200) throw new UserError('Enter a connection name of at most 200 characters.');
  // Preferences storage refuses anything token-shaped, so say why before anything is sent or stored.
  if (hasTokenRun(JSON.stringify(text))) {
    throw new UserError('Use a shorter connection name, or add spaces. It contains 43 or more letters, digits, hyphens or underscores in a row, which looks like a credential.');
  }
  return text;
}

export class ProfileStore {
  readonly list = createStore<ProfileEntry[]>([]);
  /** The stored list could not be read, so writing a new one could strand the tokens it names. */
  #unread = false;
  constructor(private readonly kv: KeyValue, private readonly secure: SecureStorage) {}

  async load(): Promise<void> {
    this.#unread = true;
    const profiles = parseProfiles(await this.kv.get(PROFILES_KEY));
    this.#unread = false;
    this.list.set(await Promise.all(profiles.map(async profile => ({ ...profile, needsCredential: await this.#missing(profile) }))));
  }

  /** Reading an item protected by device authentication would prompt, so an unreadable item
   * counts as present and is resolved when the person unlocks. */
  async #missing(profile: Profile): Promise<boolean> {
    if (profile.deviceAuth) return false;
    try { return await this.secure.get(tokenKey(profile.id)) === null; } catch { return false; }
  }

  get(id: string): ProfileEntry | null { return this.list.get().find(profile => profile.id === id) ?? null; }
  token(id: string): Promise<string | null> { return this.secure.get(tokenKey(id)); }

  /** Called only after the control plane accepted the token at this profile's origin.
   *
   * The old token goes first and the new one is stored last, once the listing names its origin.
   * A failure at any step therefore leaves a listed profile without a token or nothing at all,
   * never a token paired with another origin or one that no screen can delete. */
  async save(profile: Profile, token: string, requireAuthentication: boolean): Promise<void> {
    if (this.#unread) {
      try { await this.load(); } catch { throw new UserError('The saved connections on this device could not be read, so nothing was stored. Try again.'); }
    }
    const guarded = requireAuthentication && this.secure.canAuthenticate();
    const existing = this.get(profile.id) !== null;
    await this.secure.remove(tokenKey(profile.id));
    this.#mark(profile.id, true);
    await this.#write([...this.#without(profile.id), { ...profile, deviceAuth: guarded, needsCredential: true }]);
    try { await this.secure.set(tokenKey(profile.id), token, { requireAuthentication: guarded }); } catch (error) {
      // If this fails too, the profile stays listed, so it can still be deleted by hand.
      await (existing ? this.forgetToken(profile.id) : this.remove(profile.id)).catch(() => {});
      throw error;
    }
    this.#mark(profile.id, false);
  }

  async rename(id: string, name: string): Promise<void> {
    const text = validName(name);
    await this.#write(this.list.get().map(item => (item.id === id ? { ...item, name: text } : item)));
  }

  async forgetToken(id: string): Promise<void> {
    await this.secure.remove(tokenKey(id));
    await this.#write(this.list.get().map(item => (item.id === id ? { ...item, deviceAuth: false, needsCredential: true } : item)));
  }

  /** The secret goes first, so an interrupted delete never leaves an unlisted token behind. */
  async remove(id: string): Promise<void> {
    await this.secure.remove(tokenKey(id));
    await this.#write(this.#without(id));
  }

  #without(id: string): ProfileEntry[] { return this.list.get().filter(item => item.id !== id); }
  #mark(id: string, needsCredential: boolean) {
    this.list.set(this.list.get().map(item => (item.id === id ? { ...item, needsCredential } : item)));
  }

  async #write(items: ProfileEntry[]): Promise<void> {
    await this.kv.set(PROFILES_KEY, JSON.stringify(items.map(({ needsCredential: _omitted, ...profile }) => profile)));
    this.list.set(items);
  }
}

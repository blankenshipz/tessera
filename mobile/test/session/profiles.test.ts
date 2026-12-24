import { describe, expect, it } from 'vitest';
import { ProfileStore, PROFILES_KEY, tokenKey, type Profile } from '../../src/session/profiles';
import { fakeKv, fakeSecureStore, harness, makeToken, ORIGIN } from '../fakes';

const id = (letter: string) => letter.repeat(32); const token = makeToken();
const profile = (letter = 'a', change: Partial<Profile> = {}): Profile => ({ id: id(letter), name: 'Lab', origin: ORIGIN, allowInsecureHttp: false, createdAt: '2030-01-01T00:00:00.000Z', ...change });
function setup() { const kv = fakeKv(); const secure = fakeSecureStore(); return { kv, secure, store: new ProfileStore(kv, secure), clean: () => { for (const value of kv.items.values()) expect(value).not.toContain('A'.repeat(20)); } }; }

describe('profile storage', () => {
  it('keeps the token in secure storage only, through every operation', async () => {
    const { kv, secure, store, clean } = setup();
    await store.save(profile(), token, false); clean();
    expect([...secure.items]).toEqual([[`tessera.token.${id('a')}`, token]]);
    await store.rename(id('a'), ' New name '); clean(); expect(store.get(id('a'))!.name).toBe('New name');
    await store.save(profile('b', { name: 'Second' }), makeToken('B'), false); clean();
    expect(store.list.get().map(item => item.name)).toEqual(['New name', 'Second']); expect(await store.token(id('b'))).toBe(makeToken('B'));
    await store.forgetToken(id('a')); clean(); expect(store.get(id('a'))!.needsCredential).toBe(true); expect(secure.items.has(tokenKey(id('a')))).toBe(false);
    await store.remove(id('b')); clean(); expect(secure.items.size).toBe(0); expect(JSON.parse(kv.items.get(PROFILES_KEY)!)).toHaveLength(1);
    expect(kv.items.get(PROFILES_KEY)).not.toContain('needsCredential');
  });
  it('deletes the secret before the listing', async () => {
    const { kv, secure, store } = setup(); await store.save(profile(), token, false);
    const order: string[] = []; const remove = secure.remove; const set = kv.set;
    secure.remove = async key => { order.push('secret'); await remove(key); }; kv.set = async (key, value) => { order.push('listing'); await set(key, value); };
    await store.remove(id('a')); expect(order).toEqual(['secret', 'listing']);
    secure.remove = async () => { throw new Error('keychain'); }; await store.save(profile(), token, false).catch(() => {});
    await expect(store.remove(id('a'))).rejects.toThrow('keychain');
  });
  it('restores a list and flags a missing token', async () => {
    const { kv, secure, store } = setup(); await store.save(profile('a'), token, false); await store.save(profile('b'), token, false); secure.items.delete(tokenKey(id('b')));
    const again = new ProfileStore(kv, secure); await again.load();
    expect(again.list.get().map(item => item.needsCredential)).toEqual([false, true]);
  });
  it('loads damaged data as nothing and drops unusable entries', async () => {
    const { kv, store } = setup();
    for (const raw of ['{', '{}', 'null', '7']) { kv.items.set(PROFILES_KEY, raw); await store.load(); expect(store.list.get()).toEqual([]); }
    kv.items.set(PROFILES_KEY, JSON.stringify([null, profile('a', { id: '../x' }), profile('b', { origin: 'http://control.example.test' }), profile('c', { name: ' ' }), profile('d', { origin: 'http://127.0.0.1:1' }), profile('e'), profile('e', { name: 'copy' })]));
    await store.load(); expect(store.list.get().map(item => [item.id, item.name])).toEqual([[id('e'), 'Lab']]);
  });
  it('asks for device authentication only where it works, and does not prompt while listing', async () => {
    const { kv, secure, store } = setup();
    await store.save(profile(), token, true); expect(secure.guarded.size).toBe(0); expect(store.get(id('a'))!.deviceAuth).toBe(false);
    secure.state.canAuthenticate = true; await store.save(profile(), token, true); expect(secure.guarded).toEqual(new Set([tokenKey(id('a'))]));
    let reads = 0; const get = secure.get; secure.get = async key => { reads++; return get(key); };
    const again = new ProfileStore(kv, secure); await again.load(); expect(reads).toBe(0); expect(again.get(id('a'))).toMatchObject({ deviceAuth: true, needsCredential: false });
  });
});

describe('a save that fails part way', () => {
  const MOVED = 'https://other.example.test'; const next = makeToken('B');
  // 43 characters, built at run time so that nothing token-shaped is in the repository.
  const longName = ['tessera', 'production', 'control', 'plane', 'tailnet', '01'].join('-');
  const input = (change: Record<string, unknown> = {}) => ({ name: 'Lab', url: ORIGIN, allowInsecureHttp: false, token: next, ...change });

  it.each([['name', { name: longName }], ['name that only escapes to a run', { name: `a\n${'b'.repeat(42)}` }], ['host', { url: `https://${'h'.repeat(43)}.example.test` }]])(
    'refuses a token-like %s before sending or storing anything', async (_label, change) => {
      expect(longName).toHaveLength(43);
      const { app, net, secure, kv } = harness();
      await expect(app.session.connect(input(change))).rejects.toThrow('looks like a credential');
      expect(net.calls).toEqual([]); expect(secure.log).toEqual([]); expect(secure.items.size).toBe(0); expect(kv.items.size).toBe(0); expect(app.profiles.list.get()).toEqual([]);
      await app.session.connect(input({ name: longName.slice(1) })); expect(secure.items.size).toBe(1);
    });
  it('refuses a token-like name while the address changes, and keeps the old pair and session', async () => {
    const { app, connect, net, secure, kv } = harness(); const { profileId } = await connect(); const listed = kv.items.get(PROFILES_KEY); const calls = net.calls.length;
    await expect(app.session.connect(input({ profileId, name: longName, url: MOVED }))).rejects.toThrow('looks like a credential');
    expect(net.calls).toHaveLength(calls); expect([...secure.items]).toEqual([[tokenKey(profileId), token]]); expect(kv.items.get(PROFILES_KEY)).toBe(listed); expect(app.session.status()).not.toBeNull();
    await expect(app.profiles.rename(profileId, longName)).rejects.toThrow('looks like a credential'); expect(app.profiles.get(profileId)!.name).toBe('Lab');
  });
  it('has the storage guard behind that check: a new profile leaves no token', async () => {
    const { kv, secure, store } = setup();
    await expect(store.save(profile('a', { name: longName }), token, false)).rejects.toThrow('Refusing to store');
    expect(secure.items.size).toBe(0); expect(kv.items.size).toBe(0); expect(store.list.get()).toEqual([]);
  });
  it('never pairs a new token with the old address when the listing cannot be written', async () => {
    const { app, connect, net, secure, kv } = harness(); const { profileId } = await connect(); const write = kv.set;
    kv.set = async () => { throw new Error('disk full'); };
    await expect(app.session.connect(input({ profileId, url: MOVED }))).rejects.toThrow('disk full');
    expect(secure.items.size).toBe(0); expect(app.session.status()).toBeNull(); expect(app.profiles.get(profileId)).toMatchObject({ origin: ORIGIN, needsCredential: true });
    const calls = net.calls.length; await expect(app.session.unlock(profileId)).rejects.toThrow('Credential needed'); expect(net.calls).toHaveLength(calls);
    const again = new ProfileStore(kv, secure); await again.load(); expect(again.get(profileId)).toMatchObject({ origin: ORIGIN, needsCredential: true });
    kv.set = write; await app.session.connect(input({ profileId, url: MOVED })); expect(app.profiles.get(profileId)).toMatchObject({ origin: MOVED, needsCredential: false }); expect([...secure.items]).toEqual([[tokenKey(profileId), next]]);
  });
  it('unlists a new profile, and keeps an edited one, when the token cannot be stored', async () => {
    const { kv, secure, store } = setup(); await store.save(profile('a'), token, false); secure.state.canAuthenticate = true;
    // The worst case: the item was written before the call failed.
    const write = secure.set; secure.set = async (...args) => { await write(...args); throw new Error('keychain'); };
    await expect(store.save(profile('b'), next, true)).rejects.toThrow('keychain'); expect(store.get(id('b'))).toBeNull(); expect([...secure.items]).toEqual([[tokenKey(id('a')), token]]);
    await expect(store.save(profile('a', { origin: MOVED }), next, true)).rejects.toThrow('keychain'); expect(secure.items.size).toBe(0);
    const again = new ProfileStore(kv, secure); await again.load();
    for (const list of [store.list.get(), again.list.get()]) { expect(list).toHaveLength(1); expect(list[0]).toMatchObject({ id: id('a'), origin: MOVED, needsCredential: true, deviceAuth: false }); }
  });
  it('keeps a new profile listed, so it can be deleted, when its token cannot be cleaned up', async () => {
    const { secure, store } = setup(); const write = secure.set; const remove = secure.remove;
    secure.set = async (...args) => { await write(...args); secure.remove = async () => { throw new Error('keychain'); }; throw new Error('keychain'); };
    await expect(store.save(profile(), token, false)).rejects.toThrow('keychain'); expect(store.get(id('a'))).not.toBeNull();
    secure.remove = remove; await store.remove(id('a')); expect(secure.items.size).toBe(0); expect(store.list.get()).toEqual([]);
  });
  it('does not overwrite a listing it could not read', async () => {
    const { kv, secure, store } = setup(); await store.save(profile('a'), token, false); const read = kv.get;
    const again = new ProfileStore(kv, secure); kv.get = async () => { throw new Error('disk'); }; await expect(again.load()).rejects.toThrow('disk');
    await expect(again.save(profile('b'), next, false)).rejects.toThrow('could not be read'); expect([...secure.items.keys()]).toEqual([tokenKey(id('a'))]);
    kv.get = read; await again.save(profile('b'), next, false); expect(again.list.get().map(item => item.id)).toEqual([id('a'), id('b')]); expect(secure.items.size).toBe(2);
  });
});

describe('editing a connection', () => {
  const form = (change: Record<string, unknown> = {}) => ({ name: 'Renamed', url: ORIGIN, allowInsecureHttp: false, mode: 'token' as const, credential: '', requireAuthentication: false, ...change });
  it('requires the credential again when the address changes', async () => {
    const { app, connect, net } = harness(); const { profileId } = await connect(); const before = net.calls.length;
    await expect(app.connection.saveWithoutCredential(form({ profileId, url: 'https://other.example.test' }))).rejects.toThrow('The address changed');
    expect(app.profiles.get(profileId)).toMatchObject({ name: 'Lab', origin: ORIGIN });
    await app.connection.saveWithoutCredential(form({ profileId, url: `${ORIGIN}/` })); expect(app.profiles.get(profileId)!.name).toBe('Renamed');
    expect(net.calls).toHaveLength(before);
    await expect(app.connection.saveWithoutCredential(form())).rejects.toThrow('Enter a credential');
  });
  it('replaces the token of the same profile', async () => {
    const { app, connect, secure } = harness(); const { profileId } = await connect();
    await app.connection.connect(form({ profileId, credential: makeToken('B') }));
    expect(app.profiles.list.get()).toHaveLength(1); expect([...secure.items]).toEqual([[tokenKey(profileId), makeToken('B')]]);
    expect(app.settings.settings.get().lastProfileId).toBe(profileId);
  });
});

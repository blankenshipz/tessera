import { beforeEach, describe, expect, it, vi } from 'vitest';
import { platform } from '../../src/platform';
import * as asyncStorage from '../stubs/async-storage';
import * as fileSystem from '../stubs/expo-file-system';
import * as picker from '../stubs/expo-document-picker';
import * as secureStore from '../stubs/expo-secure-store';
import * as sharing from '../stubs/expo-sharing';
import { AppState } from '../stubs/react-native';
import { makeToken } from '../fakes';

const bytes = new TextEncoder().encode('abc');
beforeEach(() => { fileSystem.files.clear(); fileSystem.log.length = 0; sharing.shared.length = 0; sharing.control.available = true; sharing.control.fail = false; asyncStorage.values.clear(); secureStore.items.clear(); picker.next.result = { canceled: true, assets: null }; });

describe('sharing a file', () => {
  it('writes, shares and deletes, in that order', async () => {
    expect(await platform.shareFile('a.json', bytes, 'application/json', () => true)).toBe(true);
    expect(fileSystem.log).toEqual(['create', 'write', 'share', 'delete']); expect(sharing.shared).toEqual([{ uri: 'file:///cache/a.json', bytes }]); expect(fileSystem.files.size).toBe(0);
  });
  it('leaves no file when sharing fails or is no longer wanted', async () => {
    sharing.control.fail = true; await expect(platform.shareFile('a', bytes, 'x/y', () => true)).rejects.toThrow('share failed'); expect(fileSystem.files.size).toBe(0);
    expect(await platform.shareFile('a', bytes, 'x/y', () => false)).toBe(false); expect(sharing.shared).toEqual([]); expect(fileSystem.files.size).toBe(0);
  });
  it('writes nothing when it cannot share or the name is unsafe', async () => {
    sharing.control.available = false; await expect(platform.shareFile('a', bytes, 'x/y', () => true)).rejects.toThrow('not available');
    await expect(platform.shareFile('../a', bytes, 'x/y', () => true)).rejects.toThrow('Invalid export'); expect(fileSystem.log).toEqual([]);
  });
});
describe('picking a credential file', () => {
  const pick = (size: number) => { fileSystem.files.set('file:///picked', new Uint8Array(size).fill(65)); picker.next.result = { canceled: false, assets: [{ uri: 'file:///picked' }] }; return platform.pickTextFile(4120); };
  it('reads up to the bound and deletes the copy', async () => { expect(await pick(4120)).toBe('A'.repeat(4120)); expect(fileSystem.files.size).toBe(0); });
  it('refuses a larger file and still deletes the copy', async () => { await expect(pick(4121)).rejects.toThrow('too large'); expect(fileSystem.files.size).toBe(0); });
  it('returns null when cancelled', async () => { expect(await platform.pickTextFile(10)).toBeNull(); });
});
describe('storage', () => {
  it('refuses to put anything token-shaped in plain storage', async () => { await expect(platform.kv.set('k', JSON.stringify({ a: makeToken() }))).rejects.toThrow('looks like a credential'); expect(asyncStorage.values.size).toBe(0); await platform.kv.set('k', 'plain'); expect(await platform.kv.get('k')).toBe('plain'); });
  it('keeps secrets on this device, with a prompt only when asked', async () => {
    await platform.secure.set('a', 's', { requireAuthentication: false }); await platform.secure.set('b', 's', { requireAuthentication: true });
    expect(secureStore.items.get('a')!.options).toEqual({ keychainAccessible: secureStore.WHEN_UNLOCKED_THIS_DEVICE_ONLY }); expect(secureStore.items.get('b')!.options).toMatchObject({ requireAuthentication: true, keychainAccessible: secureStore.WHEN_UNLOCKED_THIS_DEVICE_ONLY });
    await platform.secure.remove('a'); expect(await platform.secure.get('a')).toBeNull();
  });
});
it('hashes with SHA-256 and makes valid command keys', async () => { expect(await platform.sha256(bytes)).toMatch(/^ba7816bf[0-9a-f]{56}$/); expect(platform.randomUUID()).toMatch(/^[0-9a-f-]{36}$/); });
it('reports app phases until unsubscribed', () => { const seen = vi.fn(); const stop = platform.onAppPhase(seen); for (const state of ['active', 'inactive', 'background', 'unknown']) AppState.emit(state); stop(); AppState.emit('active'); expect(seen.mock.calls.flat()).toEqual(['active', 'inactive', 'background', 'inactive']); });
it('is HTTPS-only by default', () => { expect(platform.build).toEqual({ cleartextBuild: false, isExpoGo: false }); });

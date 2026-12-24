import { readFileSync } from 'node:fs';
import { expect, it } from 'vitest';
import { APPEARANCE_KEY, cleanAppearance, cleanSettings, DEFAULT_APPEARANCE, DEFAULT_SETTINGS, MODES, PALETTES, SETTINGS_KEY, SettingsStore } from '../../src/session/settings';
import { hasDesktop } from '../desktop';
import { fakeKv } from '../fakes';

it('falls back to defaults for anything outside the choices', () => {
  expect(cleanSettings({ pollSeconds: 1, autoLockMinutes: '5', lastProfileId: 'x' })).toEqual(DEFAULT_SETTINGS);
  expect(cleanAppearance({ mode: 'blue', palette: 3 })).toEqual(DEFAULT_APPEARANCE);
  expect(cleanSettings({ pollSeconds: 0, autoLockMinutes: 0, lastProfileId: 'a'.repeat(32) })).toEqual({ pollSeconds: 0, autoLockMinutes: 0, lastProfileId: 'a'.repeat(32) });
});
it('saves, restores and survives damaged data', async () => {
  const kv = fakeKv(); const store = new SettingsStore(kv); await store.update({ pollSeconds: 60 }); await store.updateAppearance({ palette: 'lagoon', mode: 'dark' });
  const again = new SettingsStore(kv); await again.load(); expect(again.settings.get()).toEqual({ ...DEFAULT_SETTINGS, pollSeconds: 60 }); expect(again.appearance.get()).toEqual({ palette: 'lagoon', mode: 'dark' });
  for (const raw of ['{', '[]', 'null']) { kv.items.set(SETTINGS_KEY, raw); kv.items.set(APPEARANCE_KEY, raw); await again.load(); expect([again.settings.get(), again.appearance.get()]).toEqual([DEFAULT_SETTINGS, DEFAULT_APPEARANCE]); }
});
it.skipIf(!hasDesktop)('offers the desktop appearance choices', () => {
  const source = readFileSync(new URL('../../../desktop/appearance.js', import.meta.url), 'utf8');
  const choices = (name: string) => [...(new RegExp(`const ${name} = \\[([^\\]]*)\\]`).exec(source)?.[1] ?? '').matchAll(/'([a-z]+)'/g)].map(match => match[1]);
  expect(choices('modes')).toEqual([...MODES]); expect(choices('palettes')).toEqual([...PALETTES]);
});

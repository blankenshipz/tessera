import { isRecord } from '../core/format';
import { createStore } from '../core/store';
import type { KeyValue } from '../platform/types';

export const SETTINGS_KEY = 'tessera.settings.v1';
export const APPEARANCE_KEY = 'tessera.appearance.v1';
export const POLL_CHOICES = [5, 15, 30, 60, 0] as const;       // 0 is off
export const AUTO_LOCK_CHOICES = [1, 5, 15, 0] as const;       // 0 is never
export const MODES = ['system', 'light', 'dark'] as const;     // same enums as desktop/appearance.js
export const PALETTES = ['plum', 'lagoon', 'graphite'] as const;

export interface Settings { pollSeconds: number; autoLockMinutes: number; lastProfileId: string | null }
export interface Appearance { mode: (typeof MODES)[number]; palette: (typeof PALETTES)[number] }
export const DEFAULT_SETTINGS: Settings = { pollSeconds: 15, autoLockMinutes: 5, lastProfileId: null };
export const DEFAULT_APPEARANCE: Appearance = { mode: 'system', palette: 'plum' };

const choice = <T>(value: unknown, choices: readonly T[], fallback: T): T => (choices.includes(value as T) ? value as T : fallback);

function parse(raw: string | null): Record<string, unknown> {
  try { const value: unknown = JSON.parse(raw ?? '{}'); return isRecord(value) ? value : {}; } catch { return {}; }
}
export function cleanSettings(value: Record<string, unknown>): Settings {
  return { pollSeconds: choice<number>(value.pollSeconds, POLL_CHOICES, DEFAULT_SETTINGS.pollSeconds),
    autoLockMinutes: choice<number>(value.autoLockMinutes, AUTO_LOCK_CHOICES, DEFAULT_SETTINGS.autoLockMinutes),
    lastProfileId: typeof value.lastProfileId === 'string' && /^[0-9a-f]{32}$/.test(value.lastProfileId) ? value.lastProfileId : null };
}
export function cleanAppearance(value: Record<string, unknown>): Appearance {
  return { mode: choice(value.mode, MODES, DEFAULT_APPEARANCE.mode), palette: choice(value.palette, PALETTES, DEFAULT_APPEARANCE.palette) };
}

export class SettingsStore {
  readonly settings = createStore<Settings>(DEFAULT_SETTINGS);
  readonly appearance = createStore<Appearance>(DEFAULT_APPEARANCE);
  constructor(private readonly kv: KeyValue) {}

  async load(): Promise<void> {
    this.settings.set(cleanSettings(parse(await this.kv.get(SETTINGS_KEY))));
    this.appearance.set(cleanAppearance(parse(await this.kv.get(APPEARANCE_KEY))));
  }
  async update(patch: Partial<Settings>): Promise<void> {
    const next = cleanSettings({ ...this.settings.get(), ...patch });
    this.settings.set(next);
    await this.kv.set(SETTINGS_KEY, JSON.stringify(next));
  }
  async updateAppearance(patch: Partial<Appearance>): Promise<void> {
    const next = cleanAppearance({ ...this.appearance.get(), ...patch });
    this.appearance.set(next);
    await this.kv.set(APPEARANCE_KEY, JSON.stringify(next));
  }
}

/** Everything the rest of the app needs from the device. Implemented once in index.ts and
 * faked in tests. */
import type { FetchImpl } from '../api/client';

export type AppPhase = 'active' | 'inactive' | 'background';

export interface SecureStorage {
  get(key: string): Promise<string | null>;
  set(key: string, value: string, options: { requireAuthentication: boolean }): Promise<void>;
  remove(key: string): Promise<void>;
  canAuthenticate(): boolean;
}
export interface KeyValue {
  get(key: string): Promise<string | null>;
  set(key: string, value: string): Promise<void>;
  remove(key: string): Promise<void>;
}
export interface Clock {
  now(): number;
  setTimer(fn: () => void, ms: number): unknown;
  clearTimer(handle: unknown): void;
}
export interface Platform {
  fetchImpl: FetchImpl;
  secure: SecureStorage;
  kv: KeyValue;
  clock: Clock;
  random(): number;
  randomUUID(): string;
  sha256(bytes: Uint8Array): Promise<string>;
  shareFile(name: string, content: Uint8Array, mimeType: string, stillWanted: () => boolean): Promise<boolean>;
  /** Text of a picked file of at most `maxBytes`, or null when the person cancelled. */
  pickTextFile(maxBytes: number): Promise<string | null>;
  copyText(text: string): Promise<void>;
  onAppPhase(listener: (phase: AppPhase) => void): () => void;
  build: { cleartextBuild: boolean; isExpoGo: boolean };
}

import { onAppPhase } from './appState';
import { cleartextBuild, isExpoGo } from './build';
import { copyText } from './clipboard';
import { randomUUID, sha256 } from './crypto';
import { fetchImpl } from './fetch';
import { shareFile } from './files';
import { kv } from './kv';
import { pickTextFile } from './picker';
import { secure } from './secureStore';
import type { Platform } from './types';

export type { Platform } from './types';

export const platform: Platform = {
  fetchImpl, secure, kv, randomUUID, sha256, shareFile, pickTextFile, copyText, onAppPhase,
  random: Math.random,
  clock: { now: () => Date.now(), setTimer: (fn, ms) => setTimeout(fn, ms), clearTimer: handle => clearTimeout(handle as ReturnType<typeof setTimeout>) },
  build: { cleartextBuild, isExpoGo },
};

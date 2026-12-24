export const MAX_BACKOFF_MS = 5 * 60 * 1000;

/** `everyMs × 2^failures`, capped, with ±20% jitter. `random` is in [0, 1). */
export function nextDelay(everyMs: number, failures: number, random: () => number): number {
  if (failures === 0) return everyMs;
  const base = Math.min(everyMs * 2 ** Math.min(failures, 16), MAX_BACKOFF_MS);
  return Math.min(MAX_BACKOFF_MS, Math.round(base * (0.8 + 0.4 * random())));
}

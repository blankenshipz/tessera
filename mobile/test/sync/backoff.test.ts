import { expect, it } from 'vitest';
import { MAX_BACKOFF_MS, nextDelay } from '../../src/sync/backoff';
it('doubles per failure up to five minutes', () => {
  expect([0, 1, 2, 3, 4, 5, 50].map(failures => nextDelay(15000, failures, () => 0.5))).toEqual([15000, 30000, 60000, 120000, 240000, 300000, 300000]);
});
it('stays within 20% and never passes the cap', () => {
  expect(nextDelay(15000, 1, () => 0)).toBe(24000); expect(nextDelay(15000, 1, () => 0.999999)).toBe(36000); expect(nextDelay(15000, 9, () => 0.99)).toBe(MAX_BACKOFF_MS);
});

import { expect, it, vi } from 'vitest';
import { createFence, createReads } from '../../src/core/guards';
import { createStore } from '../../src/core/store';

it('keeps only the newest read of a name in the current scope', () => {
  let scope = 1; const reads = createReads({ scope: () => scope, current: started => started === scope });
  const first = reads.begin('a'); const other = reads.begin('b'); const second = reads.begin('a');
  expect([first.live(), second.live(), other.live()]).toEqual([false, true, true]);
  reads.cancel('a'); expect([second.live(), other.live()]).toEqual([false, true]);
  scope = 2; expect(other.live()).toBe(false);
});
it('runs one command of a name at a time', async () => {
  let usable = true; const fence = createFence(() => usable); let finish!: () => void;
  const running = fence.run('a', () => new Promise<void>(resolve => { finish = resolve; }));
  const second = vi.fn(async () => {}); await fence.run('a', second);
  expect(second).not.toHaveBeenCalled(); expect([fence.enabled('a'), fence.enabled('b')]).toEqual([false, true]);
  finish(); await running; expect(fence.enabled('a')).toBe(true);
  usable = false; expect(fence.enabled('a')).toBe(false);
});
it('notifies store listeners only on change', () => {
  const store = createStore(1); const seen = vi.fn(); const stop = store.subscribe(seen);
  store.set(1); store.set(value => value + 1); stop(); store.set(5);
  expect(seen).toHaveBeenCalledTimes(1); expect(store.get()).toBe(5);
});

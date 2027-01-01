import { isKind, isRequestTimeout } from '../core/errors';
import type { Clock } from '../platform/types';
import { nextDelay } from './backoff';

export interface PollTask {
  key: string;
  run(signal: AbortSignal): Promise<void>;
  /** Null (or a function returning null) disables automatic runs. */
  everyMs: number | null | (() => number | null);
  focused(): boolean;
  /** `refresh` does not report a failure of this task. A refused credential still ends the session. */
  quiet?: boolean;
}
interface Entry { task: PollTask; timer: unknown; pending: Promise<void> | null; controller: AbortController | null; failures: number; halted: boolean; lastAt: number | null }

/** Timed reads. Runs only while the app is active and unlocked and the owning screen is
 * focused. Commands are never routed through here, so backgrounding cannot abort one. */
export class PollingManager {
  #entries = new Map<string, Entry>();
  #active = true;

  constructor(private readonly deps: { clock: Clock; random: () => number; unlocked: () => boolean }) {}

  register(task: PollTask): () => void {
    this.#drop(this.#entries.get(task.key));
    const entry: Entry = { task, timer: null, pending: null, controller: null, failures: 0, halted: false, lastAt: null };
    this.#entries.set(task.key, entry);
    void this.#run(entry).catch(() => {});
    return () => { if (this.#entries.get(task.key) === entry) this.#entries.delete(task.key); this.#drop(entry); };
  }

  /** Pull-to-refresh and “Retry now”: run at once, clear any backoff, report the failure.
   * Without a key, all tasks run. */
  async refresh(...keys: string[]): Promise<void> {
    const entries = [...this.#entries.values()].filter(entry => !keys.length || keys.includes(entry.task.key));
    const results = await Promise.allSettled(entries.map(entry => { entry.failures = 0; entry.halted = false; return this.#run(entry).catch((error: unknown) => {
      if (!entry.task.quiet) throw error;
    }); }));
    const failed = results.find(result => result.status === 'rejected');
    if (failed) throw (failed as PromiseRejectedResult).reason;
  }

  setActive(active: boolean, { abortReads = false }: { abortReads?: boolean } = {}): void {
    this.#active = active;
    for (const entry of this.#entries.values()) {
      if (!active) {
        this.#clearTimer(entry);
        if (abortReads) entry.controller?.abort();
        continue;
      }
      if (entry.halted || entry.pending) continue;
      const every = this.#every(entry);
      // A first load that the background interrupted is repeated even without an interval.
      if (every === null && entry.lastAt !== null) continue;
      if (entry.lastAt === null || every === null || this.deps.clock.now() - entry.lastAt >= every) void this.#run(entry).catch(() => {});
      else this.#schedule(entry);
    }
  }

  /** Re-read intervals after a settings change. */
  reschedule(): void { for (const entry of this.#entries.values()) if (!entry.pending) this.#schedule(entry); }

  stopAll(): void {
    for (const entry of this.#entries.values()) this.#drop(entry);
    this.#entries.clear();
  }

  #every(entry: Entry): number | null { const { everyMs } = entry.task; return typeof everyMs === 'function' ? everyMs() : everyMs; }
  #clearTimer(entry: Entry) { if (entry.timer !== null) this.deps.clock.clearTimer(entry.timer); entry.timer = null; }
  #drop(entry: Entry | undefined) { if (entry) { this.#clearTimer(entry); entry.controller?.abort(); } }
  #registered(entry: Entry) { return this.#entries.get(entry.task.key) === entry; }

  #schedule(entry: Entry) {
    this.#clearTimer(entry);
    const every = this.#every(entry);
    if (every === null || !this.#active || entry.halted || !this.#registered(entry)) return;
    entry.timer = this.deps.clock.setTimer(() => {
      entry.timer = null;
      if (!entry.task.focused()) this.#schedule(entry); else void this.#run(entry).catch(() => {});
    }, nextDelay(every, entry.failures, this.deps.random));
  }

  #run(entry: Entry): Promise<void> {
    if (entry.pending) return entry.pending;
    if (!this.#active || !this.deps.unlocked() || !entry.task.focused()) return Promise.resolve();
    this.#clearTimer(entry);
    const controller = new AbortController();
    entry.controller = controller;
    const work = (async () => {
      try {
        await entry.task.run(controller.signal);
        if (!controller.signal.aborted) { entry.failures = 0; entry.halted = false; entry.lastAt = this.deps.clock.now(); }
      } catch (error) {
        if (controller.signal.aborted) return;
        if (isKind(error, 'network', 'timeout', 'unavailable', 'rate_limited', 'protocol') || isRequestTimeout(error)) entry.failures++;
        // Any other refusal will not change by asking again; wait for a manual refresh.
        else if (!isKind(error, 'stale')) entry.halted = true;
        throw error;
      } finally {
        entry.pending = null; entry.controller = null;
        if (this.#registered(entry)) this.#schedule(entry);
      }
    })();
    entry.pending = work;
    return work;
  }
}

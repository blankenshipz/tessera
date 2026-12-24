import type { Api } from '../api/endpoints';
import type { Project } from '../api/types';
import { errorText, isKind } from '../core/errors';
import { createFence, createReads, type Read } from '../core/guards';
import { createStore } from '../core/store';
import type { PollingManager } from '../sync/polling';
import type { FormSpec } from '../ui/form';
import type { CommandLedger } from './commands';
import type { SessionManager, SessionStatus } from './session';

export interface Scope { generation: number; epoch: number; project: Project | null }
export interface NoticeState { text: string; error: boolean }

/** The selected project and everything that must be dropped when it changes. */
export class Workspace {
  readonly project = createStore<Project | null>(null);
  readonly notice = createStore<NoticeState | null>(null);
  readonly sheet = createStore<FormSpec | null>(null);
  readonly reads = createReads<Scope>({ scope: () => this.scope(), current: scope => this.current(scope) });
  /** For state that outlives a project switch, such as the project list. */
  readonly sessionReads = createReads<Scope>({ scope: () => this.scope(), current: scope => this.sameSession(scope) });
  readonly fence = createFence(() => this.session.canMutate());
  #epoch = 0;
  #projectClears = new Set<() => void>();
  #sessionClears = new Set<() => void>();

  constructor(readonly session: SessionManager, readonly commands: CommandLedger, readonly polling: PollingManager) {
    session.onEnd(() => this.#reset());
  }

  get api(): Api { return this.session.api; }
  scope(): Scope { return { generation: this.session.generation(), epoch: this.#epoch, project: this.project.get() }; }
  current(scope: Scope): boolean { return scope.generation === this.session.generation() && scope.epoch === this.#epoch; }
  sameSession(scope: Scope): boolean { return scope.generation === this.session.generation(); }
  identity(): SessionStatus | null { return this.session.status(); }
  isHuman(): boolean { return this.identity()?.role === 'human'; }
  isRootOwner(): boolean { return this.identity()?.kind === 'local_owner'; }

  /** Register state that belongs to the selected project, or to the whole session. */
  onClear(clear: () => void, until: 'project' | 'session' = 'project'): void {
    (until === 'project' ? this.#projectClears : this.#sessionClears).add(clear);
  }

  select(project: Project | null): void {
    this.#epoch++;
    this.reads.cancel();
    this.sheet.set(null);
    this.notice.set(null);
    for (const clear of this.#projectClears) clear();
    this.project.set(project);
  }

  #reset() {
    this.select(null);
    for (const clear of this.#sessionClears) clear();
    this.commands.clear();
    this.polling.stopAll();
  }

  say(text: string): void { this.notice.set({ text, error: false }); }

  /** Run a person's action; a failure becomes a notice and never an unhandled rejection. */
  async guarded(work: () => Promise<unknown> | unknown): Promise<void> {
    const scope = this.scope();
    this.notice.set(null);
    try { await work(); } catch (error) {
      if (!this.current(scope) || isKind(error, 'stale')) return;
      this.notice.set({ text: errorText(error), error: true });
    }
  }

  /** Send a fenced command. Resolves to undefined if the context moved on meanwhile. */
  async command<T>(name: string, body: unknown, execute: (key: string) => Promise<T>, read?: Read<unknown>): Promise<{ result: T; live: boolean }> {
    const scope = this.scope();
    const live = () => this.current(scope) && (read?.live() ?? true);
    const result = await this.commands.run(name, body, execute, live);
    return { result, live: live() };
  }
}

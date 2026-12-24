import { MESSAGES, UserError } from '../core/errors';

/** Port of keyFor/command in desktop/renderer.mjs. The same scope and body reuse one
 * idempotency key until the command is known to have succeeded, so a retry after an unknown
 * outcome repeats the original command instead of issuing a second one. */
export interface LedgerGate { held(): boolean; online(): boolean; generation(): number }

export class CommandLedger {
  #keys = new Map<string, string>();
  constructor(private readonly gate: LedgerGate, private readonly newCommandId: () => string) {}

  async run<T>(scope: string, body: unknown, execute: (key: string) => Promise<T>, valid: () => boolean = () => true): Promise<T> {
    if (this.gate.held()) throw new UserError(MESSAGES.held);
    if (!this.gate.online()) throw new UserError(MESSAGES.offline);
    const generation = this.gate.generation();
    const fingerprint = JSON.stringify([scope, body]);
    const key = this.#keys.get(fingerprint) ?? this.newCommandId();
    this.#keys.set(fingerprint, key);
    const current = () => generation === this.gate.generation() && valid();
    if (!current()) throw new UserError(MESSAGES.changed);
    const result = await execute(key);
    if (current()) this.#keys.delete(fingerprint);
    return result;
  }

  clear(): void { this.#keys.clear(); }
}

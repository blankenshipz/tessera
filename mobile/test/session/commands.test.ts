import { describe, expect, it, vi } from 'vitest';
import { ApiError, MESSAGES } from '../../src/core/errors';
import { CommandLedger } from '../../src/session/commands';

function setup() {
  const gate = { held: false, online: true, generation: 1 }; let ids = 0; const keys: string[] = [];
  const ledger = new CommandLedger({ held: () => gate.held, online: () => gate.online, generation: () => gate.generation }, () => `k${++ids}`);
  const ok = async (key: string) => { keys.push(key); return 'done'; };
  const lost = async (key: string) => { keys.push(key); throw new ApiError('unknown_outcome', MESSAGES.unknownOutcome); };
  return { gate, ledger, keys, ok, lost };
}
describe('CommandLedger', () => {
  it('repeats the key of a failed command and forgets it on success', async () => {
    const { ledger, keys, ok, lost } = setup();
    await expect(ledger.run('a', { x: 1 }, lost)).rejects.toThrow(MESSAGES.unknownOutcome);
    await expect(ledger.run('a', { x: 1 }, lost)).rejects.toThrow(); expect(await ledger.run('a', { x: 1 }, ok)).toBe('done'); await ledger.run('a', { x: 1 }, ok);
    expect(keys).toEqual(['k1', 'k1', 'k1', 'k2']);
  });
  it('gives another body or scope its own key', async () => {
    const { ledger, keys, lost } = setup();
    for (const [scope, body] of [['a', { x: 1 }], ['a', { x: 2 }], ['b', { x: 1 }], ['a', { x: 1 }]] as const) await ledger.run(scope, body, lost).catch(() => {});
    expect(keys).toEqual(['k1', 'k2', 'k3', 'k1']);
  });
  it('refuses while held, offline or moved on, without running', async () => {
    const { ledger, gate } = setup(); const run = vi.fn();
    gate.held = true; await expect(ledger.run('a', {}, run)).rejects.toThrow(MESSAGES.held);
    gate.held = false; gate.online = false; await expect(ledger.run('a', {}, run)).rejects.toThrow(MESSAGES.offline);
    gate.online = true; await expect(ledger.run('a', {}, run, () => false)).rejects.toThrow(MESSAGES.changed); expect(run).not.toHaveBeenCalled();
  });
  it('keeps the key when the context changed before the answer, and drops all keys on clear', async () => {
    const { ledger, gate, keys, ok, lost } = setup();
    await ledger.run('a', {}, async key => { keys.push(key); gate.generation++; }); await ledger.run('a', {}, lost).catch(() => {}); expect(keys).toEqual(['k1', 'k1']);
    ledger.clear(); await ledger.run('a', {}, ok); expect(keys[2]).toBe('k2');
  });
});

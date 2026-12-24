import { describe, expect, it } from 'vitest';
import { agentField, agentRows, harnessText, lastRunText, logLine, moment, readTail, waitingCampaignRows } from '../../src/features/agents/model';
import { desktop, hasDesktop } from '../desktop';

const AGENTS = [null, {}, { agent: 'a', state: 'idle', paused: true, killed: true, status: { state: 'old', current_run: 'r1', model_cents_today: 5, waiting_questions: [1, 2] }, messages_not_yet_read: 3 },
  { agent: 'b', last_run_outcome: { run_id: 'r', state: 'failed', code: 'x', harness_code: 'harness_stuck' }, waiting_campaigns: [{ campaign_id: 'c', run_id: 'r', until: 'done', deadline_at: 1893456000 }, null, 'c2'] }, { agent: 'c', last_run_outcome: 'fine', harness_code: 'new_code' }, { agent: 'd', last_run_outcome: {} }];
const ENTRIES = [{ at: 1893456000, run_id: 'r', kind: 'tool', tool: 'sh', code: 'ok', harness_code: 'harness_budget', line: 'text' }, { at: 'T', line: '<b>x</b>' }, {}];
const pages = (list: { entries?: unknown[]; next_after?: unknown }[]) => { const cursors: number[] = []; return { cursors, fetch: async (after: number) => { cursors.push(after); return list.shift() as { entries?: []; next_after?: number }; } }; };
describe('agent model', () => {
  it('prefers the owner summary over the host report', () => { expect(agentField(AGENTS[2] as object, 'state')).toBe('idle'); expect(agentField(AGENTS[2] as object, 'current_run')).toBe('r1'); expect(agentField(null, 'state')).toBeNull(); });
  it('describes harness codes and last runs', () => { expect(harnessText('harness_stuck')).toBe('harness_stuck: the loop guard stopped a stuck run'); expect(harnessText(null)).toBe('none reported'); expect(harnessText('constructor2')).toBe('constructor2'); expect(AGENTS.map(agent => lastRunText(agent as object))).toEqual(['none reported', 'none reported', 'none reported', 'r · failed · x', 'fine', 'none reported']); });
  it('reads epoch seconds and keeps text', () => { expect([moment(1893456000), moment('T'), moment(null), moment(1e20)]).toEqual(['2030-01-01T00:00:00.000Z', 'T', 'not recorded', 'not recorded']); });
  it('reports unknown spend as unknown, not zero', () => { const rows = Object.fromEntries(agentRows(AGENTS[2] as object)); expect(rows).toMatchObject({ 'Model spend today': '5 cents', 'Compute spend today': 'unknown', Paused: 'yes', 'Project kill': 'active', 'Waiting questions': 2 }); });
  it('joins a log line from what is present', () => { expect(ENTRIES.map(logLine)).toEqual(['2030-01-01T00:00:00.000Z r tool sh [ok] [harness_budget] text', 'T <b>x</b>', 'not recorded']); });
  it('reads forward to the newest page and keeps the tail', async () => {
    const { cursors, fetch } = pages([{ entries: [{ line: '1' }, { line: '2' }], next_after: 2 }, { entries: [{ line: '3' }], next_after: 3 }, { entries: [], next_after: 3 }]);
    expect(await readTail(fetch, 0, { keep: 2 })).toEqual({ entries: [{ line: '2' }, { line: '3' }], cursor: 3, complete: true }); expect(cursors).toEqual([0, 2, 3]);
  });
  it('says when the page bound was reached first', async () => { let at = 0; expect(await readTail(async () => ({ entries: [], next_after: ++at }), 0, { pages: 3 })).toEqual({ entries: [], cursor: 3, complete: false }); });
  it.each([{ entries: [] }, { next_after: 1 }, { entries: [], next_after: 4 }, { entries: [], next_after: 5.5 }])('refuses the page %j', async page => { await expect(readTail(async () => page as { entries?: [] }, 5)).rejects.toThrow('usable agent log page'); });
  it('stops when the caller moved on', async () => { expect(await readTail(async () => null)).toBeNull(); });
  it.skipIf(!hasDesktop)('equals desktop/agents.mjs', async () => {
    const original = await desktop('agents.mjs');
    for (const agent of AGENTS) { expect(lastRunText(agent as object)).toEqual(original.lastRunText(agent)); expect(waitingCampaignRows(agent as object)).toEqual(original.waitingCampaignRows(agent)); if (agent) expect(agentRows(agent as object)).toEqual(original.agentRows(agent)); }
    for (const code of [null, '', 'harness_stuck', 'harness_budget', 'control_unreachable', 'other']) expect(harnessText(code)).toEqual(original.harnessText(code)); for (const value of [0, 1893456000, 'T', null, 1e20]) expect(moment(value)).toEqual(original.moment(value)); for (const entry of ENTRIES) expect(logLine(entry)).toEqual(original.logLine(entry));
    const list = () => [{ entries: [{ line: '1' }], next_after: 1 }, { entries: [], next_after: 1 }]; expect(await readTail(pages(list()).fetch)).toEqual(await original.readTail(pages(list()).fetch));
  });
});

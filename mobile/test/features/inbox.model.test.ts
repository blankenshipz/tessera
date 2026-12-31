import { describe, expect, it } from 'vitest';
import { ApiError, UserError } from '../../src/core/errors';
import * as model from '../../src/features/inbox/model';
import type { InboxItem, InboxPage, Involvement, LevelTarget } from '../../src/features/inbox/model';
import { digest } from '../fakes';
import { desktop, hasDesktop } from '../desktop';

const item = (changes: Partial<InboxItem> = {}): InboxItem => ({ item_id: 'campaign_approval:c1', kind: 'campaign_approval', project_id: 'proj1', subject: { kind: 'campaign', id: 'c1' }, subject_digest: digest('d'), revision: 3,
  title: 'Approve campaign', reasons: ['submitted'], risk: 'high', cost_cents: 500, state: 'open', overdue: false, allowed_actions: ['approve', 'cancel'], agent: null, agent_text: null, created_at: 'now', ...changes });
const page = (items: InboxItem[], changes: Partial<InboxPage> = {}): InboxPage => ({ items, next_cursor: null, sources_unavailable: [], ...changes });
const level = (changes: Partial<Involvement> = {}): Involvement => ({ project_id: 'proj1', configured_level: null, effective_level: 'hands_on', set_by_scope: null, downgrades: [], scopes: [], delegation: { usable: false }, ...changes });
const PROJECT: LevelTarget = { kind: 'project', id: '' }; const CHEM: LevelTarget = { kind: 'agent', id: 'chem' };
const ITEMS = [item(), item({ cost_cents: 0 }), item({ cost_cents: null, agent_text: { claimed_cost_cents: 9 } }), item({ kind: 'agent_question', cost_cents: null, allowed_actions: ['answer', 'steer', 'answer'], agent: 'chem' }),
  item({ kind: 'decision_request', overdue: true, deadline: 'soon', recommended_action: 'approve', recommended_by: 'chem', allowed_actions: ['approve', 'extend', 'toString'] }), item({ state: 'closed' }), item({ subject_digest: '' }), { ...item(), revision: undefined, allowed_actions: undefined } as unknown as InboxItem];
const LEVELS = [level(), level({ configured_level: 'autonomous', set_by_scope: { scope_kind: 'project', scope_id: 'proj1' }, downgrades: ['no_valid_delegation', 'new_code'], scopes: [{ scope_kind: 'project', scope_id: 'proj1', level: 'autonomous', revision: 4 }, { scope_kind: 'agent', scope_id: 'chem', level: 'hands_on', revision: 2 }] })];

describe('inbox model', () => {
  it('offers exactly the usable actions the server lists', () => { expect(ITEMS.map(model.itemActions)).toEqual([['approve', 'cancel'], ['approve', 'cancel'], ['approve', 'cancel'], ['answer', 'steer'], ['approve', 'extend', 'toString'], [], [], []]); });
  it('refuses an action that is not listed, whatever is recommended', () => { expect(() => model.decisionBody(item({ recommended_action: 'reject' }), 'reject', { confirmed: true })).toThrow('does not allow'); });
  it.each([[item(), 'approve', true], [item({ cost_cents: null }), 'approve', true], [item({ cost_cents: 0 }), 'reject', true], [ITEMS[3]!, 'answer', false], [{ ...ITEMS[3]!, cost_cents: 1 }, 'answer', true], [{ ...ITEMS[3]!, agent_text: { claimed_cost_cents: 9 } }, 'answer', true], [item(), 'steer', false]])(
    'asks for a confirmation when a decision settles or may spend (%#)', (entry, action, wanted) => { expect(model.needsConfirmation(entry, action)).toBe(wanted); });
  it('names the reviewed digest and revision', () => {
    expect(() => model.decisionBody(item(), 'approve')).toThrow('Confirm the displayed cost'); expect(model.decisionBody(item(), 'approve', { confirmed: true, message: ' ok ' })).toEqual({ action: 'approve', subject_digest: digest('d'), expected_revision: 3, message: 'ok' });
    expect(() => model.decisionBody(ITEMS[3]!, 'answer', { message: ' ' })).toThrow('Write a message'); const steer = item({ allowed_actions: ['steer'] }); expect(() => model.decisionBody(steer, 'steer', { message: 'x' })).toThrow('Name the agent'); expect(model.decisionBody(steer, 'steer', { message: 'x', agent: 'chem' }).agent).toBe('chem');
  });
  it('never shows a claimed cost as the known one', () => { expect(model.costText(ITEMS[2]!)).toBe('not known to the platform (the requester claims 9 cents)'); expect(model.costText(item())).toBe('500 cents'); });
  it('treats only a client-error answer as a refusal', () => { const failed = (status: number) => new ApiError('conflict', 'x', { status }); expect([failed(409), failed(422), failed(408), failed(503), new ApiError('unknown_outcome', 'x'), new ApiError('stale', 'x'), new UserError('x'), undefined].map(model.isRefusal)).toEqual([true, true, false, false, false, false, false, false]); });
  it('finds an item on a later page and proves an absence only from complete reads', async () => {
    const pages: Record<string, InboxPage> = { null: page([], { next_cursor: 'b' }), b: page([item()]) }; expect((await model.findItem(async cursor => pages[String(cursor)]!, item().item_id))!.revision).toBe(3); expect(await model.findItem(async () => page([]), 'x:1')).toBeNull();
    await expect(model.findItem(async () => page([], { sources_unavailable: [{ source: 'gates' }] }), 'x:1')).rejects.toThrow('may still wait'); await expect(model.findItem(async () => page([], { next_cursor: 'again' }), 'x:1')).rejects.toThrow('may still wait'); await expect(model.findItem(async () => ({ items: [] }) as unknown as InboxPage, 'x:1')).rejects.toThrow('usable inbox');
  });
  it('sets a level on the revision of its own scope and confirms a raise', () => {
    const view = LEVELS[1]!; expect(() => model.involvementBody(view, CHEM, { level: 'escalation', reason: 'x' })).toThrow('without you'); expect(model.involvementBody(view, CHEM, { level: 'escalation', reason: ' x ', confirmed: true })).toEqual({ level: 'escalation', reason: 'x', scope_kind: 'agent', scope_id: 'chem', expected_revision: 2 });
    expect(model.involvementBody(view, PROJECT, { level: 'hands_on', reason: 'x' })).toEqual({ level: 'hands_on', reason: 'x', scope_kind: 'project', expected_revision: 4 }); expect(model.involvementBody(level(), PROJECT, { level: 'hands_on', reason: 'x' }).expected_revision).toBe(0);
    expect(() => model.involvementBody(view, PROJECT, { level: 'other', reason: 'x' })).toThrow('Choose'); expect(() => model.involvementBody(view, PROJECT, { level: 'hands_on' })).toThrow('reason');
  });
  it.skipIf(!hasDesktop)('equals desktop/inbox.mjs', async () => {
    const original = await desktop('inbox.mjs'); expect([model.STALE_MS, model.OFFLINE, model.STALE, model.LEVELS]).toEqual([original.STALE_MS, original.OFFLINE, original.STALE, original.LEVELS]);
    for (const entry of ITEMS) {
      expect(model.itemActions(entry)).toEqual(original.itemActions(entry)); expect(model.itemRows(entry)).toEqual(original.itemRows(entry));
      for (const action of ['approve', 'reject', 'cancel', 'go', 'no_go', 'lock', 'answer', 'reviewed', 'close', 'steer', 'toString']) { expect(model.needsConfirmation(entry, action)).toBe(original.needsConfirmation(entry, action)); expect(model.actionLabel(action)).toBe(original.actionLabel(action)); expect(model.actionEffect(entry, action)).toBe(original.actionEffect(entry, action)); }
      for (const action of model.itemActions(entry)) { const input = { confirmed: true, message: 'm', agent: 'a' }; expect(model.decisionBody(entry, action, input)).toEqual(original.decisionBody(entry, action, input)); }
    }
    for (const view of LEVELS) for (const target of [PROJECT, CHEM]) { expect(model.involvementRows(view)).toEqual(original.involvementRows(view)); for (const name of model.LEVELS) { const input = { level: name, reason: 'x', confirmed: true }; expect(model.raisesLevel(model.scopeSetting(view, target), name)).toBe(original.raisesLevel(original.scopeSetting(view, target), name)); expect(model.involvementBody(view, target, input)).toEqual(original.involvementBody(view, target, input)); } }
  });
});

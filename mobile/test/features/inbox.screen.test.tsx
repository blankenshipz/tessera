import { describe, expect, it } from 'vitest';
import { ApiError, statusKind } from '../../src/core/errors';
import { createInboxController, type InboxData } from '../../src/features/inbox/controller';
import { InboxScreen } from '../../src/features/inbox/InboxScreen';
import { STALE_MS, type InboxItem } from '../../src/features/inbox/model';
import { digest, signedIn } from '../fakes';
import { render } from '../render';

const item: InboxItem = { item_id: 'campaign_approval:c1', kind: 'campaign_approval', project_id: 'proj1', subject_digest: digest('d'), revision: 3, title: 'Approve campaign', cost_cents: 500, state: 'open', allowed_actions: ['approve'], agent_text: { author_agent: 'chem', campaign_name: '<b>x</b>' } };
const CONFIRM = 'I reviewed the cost, digest and effect shown here.';
async function open(methods: Partial<InboxData> = {}) {
  const made = await signedIn(); const bodies: unknown[] = [];
  const inbox = createInboxController(made.app.workspace, { loadInbox: async () => ({ items: [item], next_cursor: null, sources_unavailable: [] }), decideItem: async (id, body) => { bodies.push(body); return { item_id: id, action: body.action, settled: true }; }, acknowledgeItem: async () => ({}), snoozeItem: async () => ({}),
    loadInvolvement: async () => ({ project_id: 'proj1', configured_level: 'autonomous', effective_level: 'hands_on', downgrades: ['no_valid_delegation'], scopes: [] }), setInvolvement: async () => ({}), ...methods }, made.clock.now);
  return { ...made, inbox, bodies, view: await render(<InboxScreen inbox={inbox} />, made.app) };
}
describe('InboxScreen', () => {
  it('names a withheld module config as visible to the owner only', async () => {
    const withheld: InboxItem = { ...item, agent_text: { author_agent: 'chem', config: {}, config_withheld: true } };
    const { view } = await open({ loadInbox: async () => ({ items: [withheld], next_cursor: null, sources_unavailable: [] }) });
    expect(view.text()).toContain('"config": "visible to the owner only"'); expect(view.text()).not.toContain('{}');
  });
  it('draws only allowed actions, and agent text as text', async () => { const { view } = await open(); expect(view.has('Approve')).toBe(true); for (const label of ['Reject', 'Cancel campaign', 'Steer', 'Lock']) expect(view.has(label)).toBe(false); expect(view.text()).toContain('<b>x</b>'); expect(view.text()).toContain('Not verified'); expect(view.text()).toContain('no delegation is usable'); expect(view.text()).not.toContain('no_valid_delegation'); expect(view.text()).toContain('not listed here'); });
  it('draws an unknown outcome with its note and no way to approve or repeat it', async () => {
    const unknown: InboxItem = { ...item, item_id: 'trading_data_decision:t1', kind: 'trading_data_decision', decision_state: 'outcome_unknown', reasons: ['outcome_unknown'], recommended_action: 'approve', allowed_actions: ['close'], agent_text: null };
    const { view, bodies } = await open({ loadInbox: async () => ({ items: [unknown], next_cursor: null, sources_unavailable: [] }) });
    expect(view.text()).toContain('cannot be approved or repeated here'); expect(view.has('Close')).toBe(true);
    for (const label of ['Approve', 'Reject', 'Go', 'Lock', 'Submit: Approve']) expect(view.has(label)).toBe(false); expect(bodies).toEqual([]);
  });
  it('sends a paid decision only after the confirmation', async () => { const { view, bodies } = await open(); await view.press('Approve'); expect(view.button('Submit: Approve').props.disabled).toBe(true); expect(bodies).toEqual([]); await view.flip(CONFIRM, true); await view.press('Submit: Approve'); expect(bodies).toEqual([{ action: 'approve', subject_digest: digest('d'), expected_revision: 3 }]); });
  it('disables the decision when the list becomes too old', async () => { const { view, clock, app } = await open(); await view.press('Approve'); await view.flip(CONFIRM, true); app.polling.stopAll(); await view.settle(() => clock.advance(STALE_MS)); expect(view.button('Submit: Approve').props.disabled).toBe(true); expect(view.button('Approve').props.disabled).toBe(true); expect(view.text()).toContain('too long ago'); });
  it('shows an unknown outcome without any action until the item was read again', async () => {
    let readable = false; const { view } = await open({ decideItem: async () => { throw new ApiError('unknown_outcome', 'lost'); }, loadInbox: async (_project, query) => { if (query.kind && !readable) throw new ApiError('network', 'down'); return { items: [item], next_cursor: null, sources_unavailable: [] }; } });
    await view.press('Approve'); await view.flip(CONFIRM, true); await view.press('Submit: Approve'); expect(view.text()).toContain('Outcome unknown'); expect(view.has('Approve')).toBe(false); readable = true; await view.press('Read this item again'); expect(view.has('Approve')).toBe(true); expect(view.has('Submit: Approve')).toBe(false);
  });

  const seen: InboxItem = { ...item, item_id: 'campaign_approval:c2', title: 'Seen campaign', state: 'acknowledged' };
  const later: InboxItem = { ...item, item_id: 'campaign_approval:c3', title: 'Snoozed campaign', state: 'snoozed' };
  const titles = (view: Awaited<ReturnType<typeof open>>['view']) => view.text().split('\n').filter(line => /^(Approve|Seen|Snoozed) campaign$/.test(line));
  const chosen = (view: Awaited<ReturnType<typeof open>>['view']) => view.hosts('Pressable').filter(node => node.props.accessibilityState?.selected).map(node => node.props.accessibilityLabel);
  /** Leaves snoozed items out unless it is asked for them, and records each request and mark. */
  const marked = (items: InboxItem[]) => {
    const calls: string[] = []; const mark = (name: string) => async () => { calls.push(name); return {}; };
    return { calls, methods: { loadInbox: async (_project, query) => { calls.push(`read:${query.includeSnoozed}`); return { items: items.filter(entry => query.includeSnoozed || entry.state !== 'snoozed'), next_cursor: null, sources_unavailable: [] }; }, acknowledgeItem: mark('seen'), snoozeItem: mark('snooze') } satisfies Partial<InboxData> };
  };
  it('sums up and filters what is loaded without a request or a mark', async () => {
    const { calls, methods } = marked([item, seen, later]); const { view } = await open(methods); expect(view.text()).toContain('2 open items loaded · 1 new · 1 seen · snoozed items not included · 0 overdue'); expect(chosen(view)).toEqual(['All open (2)']); expect(view.has('Snoozed (not included)')).toBe(true);
    await view.flip('Include snoozed items', true); await view.settle(); expect(view.text()).toContain('3 open items loaded · 1 new · 1 seen · 1 snoozed'); const before = calls.length;
    await view.press('New / unseen (1)'); expect(titles(view)).toEqual(['Approve campaign']); expect(chosen(view)).toEqual(['New / unseen (1)']); await view.press('Snoozed (1)'); expect(titles(view)).toEqual(['Snoozed campaign']); await view.press('All open (3)'); expect(titles(view)).toHaveLength(3); expect(calls).toHaveLength(before); expect(calls.some(call => !call.startsWith('read'))).toBe(false);
  });
  it('says that a filter is empty and resets it with one tap', async () => {
    const { calls, methods } = marked([seen]); const { view } = await open(methods); const before = calls.length; expect(view.has('Show all open')).toBe(false); await view.press('New / unseen (0)'); expect(titles(view)).toEqual([]); expect(view.text()).toContain('None of the loaded items is new.'); expect(view.text()).not.toContain('Nothing waits');
    await view.press('Show all open'); expect(titles(view)).toEqual(['Seen campaign']); expect(chosen(view)).toEqual(['All open (1)']); expect(view.has('Show all open')).toBe(false); expect(calls).toHaveLength(before);
  });
  it('does not report unread snoozed items as none, and loads them on request', async () => {
    const { calls, methods } = marked([item, later]); const { view } = await open(methods); await view.press('Snoozed (not included)'); expect(view.text()).toContain('cannot say whether there are any'); expect(view.text()).not.toContain('None of'); expect(calls).not.toContain('read:true');
    await view.press('Load snoozed items'); expect(calls).toContain('read:true'); expect(view.toggle('Include snoozed items').props.value).toBe(true); expect(titles(view)).toEqual(['Snoozed campaign']); expect(view.has('Load snoozed items')).toBe(false);
  });
  it('says what the counts of a partly loaded list leave out', async () => {
    const counts = { total: 2, overdue: 1 }; const { view } = await open({ loadInbox: async (_project, query) => (query.cursor ? { items: [seen], next_cursor: null, counts, sources_unavailable: [] } : { items: [item], next_cursor: 'n', counts, sources_unavailable: [] }) });
    expect(view.text()).toContain('cover only the 1 item loaded so far. The server lists 2 items, 1 overdue. Use “More items”'); await view.press('New / unseen (1)'); await view.press('More items'); expect(view.text()).not.toContain('Not everything is loaded'); expect(view.text()).toContain('2 open items loaded'); expect(titles(view)).toEqual(['Approve campaign']);
  });
  it('hides no open review under a filter and keeps what was entered', async () => {
    const { view, bodies } = await open({ loadInbox: async () => ({ items: [item, seen], next_cursor: null, sources_unavailable: [] }) }); await view.press('New / unseen (1)'); await view.press('Approve'); await view.type('Message (optional)', 'Looks right'); await view.flip(CONFIRM, true);
    await view.press('Snoozed (not included)'); expect(titles(view)).toEqual(['Approve campaign']); expect(view.text()).toContain('stays listed under every filter'); expect(view.input('Message (optional)').props.value).toBe('Looks right'); expect(view.toggle(CONFIRM).props.value).toBe(true);
    await view.press('Discard'); expect(titles(view)).toEqual([]); expect(view.text()).not.toContain('stays listed'); expect(bodies).toEqual([]);
  });
  it.each(['Load snoozed items', 'Include snoozed items'])('keeps an open review and what was entered through “%s”', async control => {
    let release!: () => void; const { methods } = marked([item, later]);
    const { view, bodies } = await open({ ...methods, loadInbox: async (project, query) => { if (query.includeSnoozed && !release) await new Promise<void>(done => { release = done; }); return methods.loadInbox(project, query); } }); await view.press('Approve'); await view.type('Message (optional)', 'Looks right'); await view.flip(CONFIRM, true); await view.press('Snoozed (not included)');
    if (control === 'Load snoozed items') await view.press(control); else await view.flip(control, true);
    expect(titles(view)).toEqual(['Approve campaign']); await view.settle(() => release()); expect(titles(view)).toEqual(['Approve campaign', 'Snoozed campaign']); expect(view.input('Message (optional)').props.value).toBe('Looks right'); expect(view.toggle(CONFIRM).props.value).toBe(true);
    await view.press('Submit: Approve'); expect(bodies).toEqual([{ action: 'approve', subject_digest: digest('d'), expected_revision: 3, message: 'Looks right' }]);
  });
  it('clears the other items when the read-back of a decision is refused', async () => {
    let refuse = false; const no = () => new ApiError('forbidden', 'no', { status: 403 }); const { view } = await open({ decideItem: async () => { refuse = true; throw no(); }, loadInbox: async () => { if (refuse) throw no(); return { items: [item, seen], next_cursor: null, sources_unavailable: [] }; } });
    await view.press('New / unseen (1)'); await view.press('Approve'); await view.flip(CONFIRM, true); await view.press('Submit: Approve');
    expect(titles(view)).toEqual(['Approve campaign']); expect(view.has('Read this item again')).toBe(true); expect(view.has('Approve')).toBe(false); expect(view.text()).not.toContain('loaded ·'); expect(view.text()).toContain('was refused, so what was shown is cleared');
  });
  it('hides no unknown outcome under a filter', async () => {
    const { view } = await open({ decideItem: async () => { throw new ApiError('invalid', 'timeout', { status: 408 }); }, loadInbox: async (_project, query) => { if (query.kind) throw new ApiError('network', 'down'); return { items: [item, seen], next_cursor: null, sources_unavailable: [] }; } });
    await view.press('New / unseen (1)'); await view.press('Approve'); await view.flip(CONFIRM, true); await view.press('Submit: Approve'); await view.press('Snoozed (not included)'); expect(view.text()).toContain('Outcome unknown'); expect(view.has('Read this item again')).toBe(true); expect(titles(view)).toEqual(['Approve campaign']);
  });
  it.each([401, 403, 404, 408, 503])('after a read answered with %i shows only what may still be seen', async status => {
    let fail = false; const { view } = await open({ loadInbox: async () => { if (fail) throw new ApiError(statusKind(status), 'no', { status }); return { items: [item], next_cursor: null, sources_unavailable: [] }; } });
    await view.press('Approve'); await view.flip(CONFIRM, true); fail = true; await view.press('Refresh inbox'); const refused = status < 405;
    expect(titles(view)).toEqual(refused ? [] : ['Approve campaign']); expect(view.has('All open (1)')).toBe(!refused); expect(view.text().includes('open item loaded')).toBe(!refused); expect(view.text().includes('was refused, so what was shown is cleared')).toBe(refused); expect(view.text()).not.toContain('Nothing waits');
    if (refused) expect(view.has('Submit: Approve')).toBe(false); else expect(view.button('Submit: Approve').props.disabled).toBe(true);
    fail = false; await view.press('Refresh inbox'); expect(view.button('Approve').props.disabled).toBe(false); expect(view.has('Submit: Approve')).toBe(!refused);
  });
});

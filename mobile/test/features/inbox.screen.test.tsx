import { describe, expect, it } from 'vitest';
import { ApiError } from '../../src/core/errors';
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
  it('draws only allowed actions, and agent text as text', async () => { const { view } = await open(); expect(view.has('Approve')).toBe(true); for (const label of ['Reject', 'Cancel campaign', 'Steer', 'Lock']) expect(view.has(label)).toBe(false); expect(view.text()).toContain('<b>x</b>'); expect(view.text()).toContain('Not verified'); expect(view.text()).toContain('no_valid_delegation: no delegation is usable'); });
  it('sends a paid decision only after the confirmation', async () => { const { view, bodies } = await open(); await view.press('Approve'); expect(view.button('Submit: Approve').props.disabled).toBe(true); expect(bodies).toEqual([]); await view.flip(CONFIRM, true); await view.press('Submit: Approve'); expect(bodies).toEqual([{ action: 'approve', subject_digest: digest('d'), expected_revision: 3 }]); });
  it('disables the decision when the list becomes too old', async () => { const { view, clock, app } = await open(); await view.press('Approve'); await view.flip(CONFIRM, true); app.polling.stopAll(); await view.settle(() => clock.advance(STALE_MS)); expect(view.button('Submit: Approve').props.disabled).toBe(true); expect(view.button('Approve').props.disabled).toBe(true); expect(view.text()).toContain('too long ago'); });
  it('shows an unknown outcome without any action until the item was read again', async () => {
    let readable = false; const { view } = await open({ decideItem: async () => { throw new ApiError('unknown_outcome', 'lost'); }, loadInbox: async (_project, query) => { if (query.kind && !readable) throw new ApiError('network', 'down'); return { items: [item], next_cursor: null, sources_unavailable: [] }; } });
    await view.press('Approve'); await view.flip(CONFIRM, true); await view.press('Submit: Approve'); expect(view.text()).toContain('Outcome unknown'); expect(view.has('Approve')).toBe(false); readable = true; await view.press('Read this item again'); expect(view.has('Approve')).toBe(true); expect(view.has('Submit: Approve')).toBe(false);
  });
});

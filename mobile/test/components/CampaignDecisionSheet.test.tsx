import { describe, expect, it } from 'vitest';
import { CampaignDecisionSheet } from '../../src/features/campaigns/CampaignDecisionSheet';
import { digest, signedIn, type Handler, type Reply } from '../fakes';
import { render } from '../render';

const CONFIRM = 'I reviewed the campaign with exactly this digest and revision.'; const APPROVE = 'Approve this exact spec'; const REJECT = 'Reject this campaign';
async function open(action: string, routes: Record<string, Reply | Handler> = {}) {
  const made = await signedIn({ routes: { 'GET /campaigns/c1': { json: { id: 'c1', project_id: 'proj1', status: 'submitted', revision: 2, spec_digest: digest('d'), budget_cap_cents: 500, spec: { name: 'Sweep', stages: [{ key: 'train' }] } } },
    'GET /projects/proj1/approval-delegations': { json: { approval_delegations: [] } }, 'GET /projects/proj1/campaigns': { json: { campaigns: [] } }, 'POST /campaigns/c1/approve': { json: { status: 'running', revision: 3 } }, 'POST /campaigns/c1/cancel': { json: {} }, ...routes } });
  made.app.dispatch({ type: 'openModal', modal: { name: 'campaignDecision', campaignId: 'c1', action } });
  return { ...made, view: await render(<CampaignDecisionSheet campaignId="c1" action={action} />, made.app) };
}
describe('CampaignDecisionSheet', () => {
  it('shows the full digest, revision, cap and spec', async () => { const { view } = await open('approve'); for (const text of [digest('d'), '500 cents', 'Sweep', '"key": "train"', 'It is not proof that anything ran.']) expect(view.text()).toContain(text); });
  it('stays disabled until confirmed, then sends what was shown and closes', async () => { const { app, net, view } = await open('approve'); expect(view.button(APPROVE).props.disabled).toBe(true); await view.flip(CONFIRM, true); await view.press(APPROVE); expect(net.sent('POST /campaigns/c1/approve').map(call => call.body)).toEqual([{ expected_revision: 2, expected_spec_digest: digest('d') }]); expect(app.nav.get().modal).toBeNull(); });
  it('needs a reason as well to reject', async () => { const { net, view } = await open('reject'); await view.flip(CONFIRM, true); expect(view.button(REJECT).props.disabled).toBe(true); await view.type('Reason (required)', ' '); expect(view.button(REJECT).props.disabled).toBe(true); await view.type('Reason (required)', 'costly'); await view.press(REJECT); expect(net.sent('POST /campaigns/c1/cancel')[0]!.body).toEqual({ expected_revision: 2, reason: 'Rejected: costly' }); });
  it('sends the chosen review statement', async () => { const { net, view } = await open('approve'); await view.press('Per-run review: Review each run manually'); await view.flip(CONFIRM, true); await view.press(APPROVE); expect(net.sent('POST /campaigns/c1/approve')[0]!.body).toMatchObject({ no_review_delegation: true }); });
  it('stays open after an unknown outcome and says so', async () => { const { app, view } = await open('approve', { 'POST /campaigns/c1/approve': () => { throw new Error('lost'); } }); await view.flip(CONFIRM, true); await view.press(APPROVE); expect(view.text()).toContain('Command outcome is unknown'); expect(app.nav.get().modal).not.toBeNull(); expect(view.button(APPROVE).props.disabled).toBe(true); });
  it('offers no command when the campaign cannot be read', async () => { const { view } = await open('approve', { 'GET /campaigns/c1': { status: 404 } }); expect(view.has(APPROVE)).toBe(false); expect(view.has('Read again')).toBe(true); });
  it('drops the review when closed', async () => { const { app, view } = await open('approve'); expect(app.campaigns.review.get()).not.toBeNull(); await view.unmount(); expect(app.campaigns.review.get()).toBeNull(); });
});

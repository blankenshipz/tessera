import { describe, expect, it } from 'vitest';
import { MESSAGES } from '../../src/core/errors';
import type { CampaignAction } from '../../src/features/campaigns/model';
import { AGENT, digest, signedIn, tick, type Handler, type Reply } from '../fakes';

const campaign = (change: Record<string, unknown> = {}) => ({ id: 'c1', project_id: 'proj1', status: 'submitted', revision: 2, spec_digest: digest(), spec: { name: 'Run', stages: [] }, budget_cap_cents: 500, ...change });
const ACTIVE = 'GET /projects/proj1/approval-delegations';
const setup = (routes: Record<string, Reply | Handler> = {}, identity?: Record<string, unknown>) => signedIn({ ...(identity ? { identity } : {}), routes: { 'GET /campaigns/c1': { json: campaign() }, 'GET /projects/proj1/campaigns': { json: { campaigns: [campaign()] } }, [ACTIVE]: { json: { approval_delegations: [] } },
  'POST /campaigns/c1/approve': { json: { status: 'running', revision: 3 } }, 'POST /campaigns/c1/cancel': { json: { status: 'cancel_requested', revision: 3 } }, ...routes } });
const open = async (made: Awaited<ReturnType<typeof setup>>, action: CampaignAction = 'approve') => { await made.app.campaigns.openDecision('c1', action); return made.app.campaigns.review.get()!; };

describe('campaign decisions', () => {
  it('decides on a fresh read, not on the list', async () => {
    const made = await setup(); const { app, net } = made; await app.campaigns.list.refresh();
    net.routes['GET /campaigns/c1'] = { json: campaign({ revision: 7, spec_digest: digest('b') }) }; expect(await open(made)).toMatchObject({ revision: 7, digest: digest('b') });
    expect(await app.campaigns.decide({ confirmed: true })).toBe(true);
    expect(net.sent('POST /campaigns/c1/approve').map(call => call.body)).toEqual([{ expected_revision: 7, expected_spec_digest: digest('b') }]);
    expect(app.workspace.notice.get()).toEqual({ text: 'Recorded for campaign c1: status running, revision 3.', error: false }); expect(app.campaigns.review.get()).toBeNull();
  });
  it('refuses an action that no longer applies', async () => {
    const made = await setup({ 'GET /campaigns/c1': { json: campaign({ status: 'running' }) } }); await expect(open(made)).rejects.toThrow('This campaign is now running; the action no longer applies.'); expect(made.app.campaigns.review.get()).toBeNull();
  });
  it.each([{ spec_digest: 'abc' }, { spec_digest: undefined }, { revision: 0 }, { revision: undefined }, { id: 'c2' }, { project_id: 'other' }])('refuses a campaign with %j', async change => { const made = await setup({ 'GET /campaigns/c1': { json: campaign(change) } }); await expect(open(made)).rejects.toThrow('did not return a matching campaign'); });
  it('offers only this person’s active delegations with a review rule', async () => {
    const item = (id: string, change = {}) => ({ id, state: 'active', created_by_principal_id: 'person1', terms: { review_rule: {} }, ...change });
    const made = await setup({ [ACTIVE]: { json: { approval_delegations: [item('d1'), item('d2', { created_by_principal_id: 'other' }), item('d3', { terms: {} }), item('d4', { state: 'expired' })] } } });
    expect((await open(made)).delegations!.map(option => option.value)).toEqual(['', 'manual', 'd1']); expect(made.net.sent(ACTIVE)[0]!.path).toContain('offset=0&limit=200&status=active');
    await made.app.campaigns.decide({ confirmed: true, delegation: 'd1' }); expect(made.net.sent('POST /campaigns/c1/approve')[0]!.body).toMatchObject({ review_delegation_id: 'd1' });
  });
  it('sends a rejection and a cancellation to the same route with different reasons', async () => {
    const made = await setup(); expect((await open(made, 'reject')).delegations).toBeNull(); await expect(made.app.campaigns.decide({ confirmed: true })).rejects.toThrow('Give a reason'); await made.app.campaigns.decide({ confirmed: true, reason: ' too big ' });
    made.net.routes['GET /campaigns/c1'] = { json: campaign({ status: 'running' }) }; await open(made, 'cancel'); await made.app.campaigns.decide({ confirmed: true, reason: 'done' });
    expect(made.net.sent('POST /campaigns/c1/cancel').map(call => call.body)).toEqual([{ expected_revision: 2, reason: 'Rejected: too big' }, { expected_revision: 2, reason: 'done' }]);
  });
  it('sends nothing unconfirmed or without a review', async () => {
    const made = await setup(); await expect(made.app.campaigns.decide({ confirmed: true })).rejects.toThrow('no longer current'); await open(made); await expect(made.app.campaigns.decide({ confirmed: false })).rejects.toThrow('Confirm');
    made.app.campaigns.closeDecision(); await expect(made.app.campaigns.decide({ confirmed: true })).rejects.toThrow('no longer current'); expect(made.net.calls.every(call => call.method === 'GET')).toBe(true);
  });
  it('repeats the same command after an unknown outcome, once online again', async () => {
    const made = await setup({ 'POST /campaigns/c1/approve': () => { throw new Error('socket'); } }); const { app, net } = made; await open(made);
    await expect(app.campaigns.decide({ confirmed: true })).rejects.toThrow(MESSAGES.unknownOutcome); expect(app.campaigns.review.get()).not.toBeNull();
    await expect(app.campaigns.decide({ confirmed: true })).rejects.toThrow(MESSAGES.offline); expect(net.sent('POST /campaigns/c1/approve')).toHaveLength(1);
    await app.session.refreshRecovery(); net.routes['POST /campaigns/c1/approve'] = { json: { status: 'running', revision: 3 } }; await app.campaigns.decide({ confirmed: true });
    const keys = net.sent('POST /campaigns/c1/approve').map(call => call.headers['Idempotency-Key']); expect(keys).toHaveLength(2); expect(keys[0]).toBe(keys[1]);
  });
  it('drops a reply that arrives after a project switch', async () => {
    let release!: (reply: Reply) => void; const made = await setup({ 'GET /campaigns/c1': () => new Promise<Reply>(resolve => { release = resolve; }) }); const pending = made.app.campaigns.openDecision('c1', 'approve'); await tick();
    made.app.workspace.select({ id: 'proj2' }); release({ json: campaign() }); await pending; expect(made.app.campaigns.review.get()).toBeNull();
  });
  it('does not announce a decision in another project', async () => {
    let release!: (reply: Reply) => void; const made = await setup({ 'POST /campaigns/c1/approve': () => new Promise<Reply>(resolve => { release = resolve; }) }); await open(made); const pending = made.app.campaigns.decide({ confirmed: true }); await tick();
    made.app.workspace.select({ id: 'proj2' }); release({ json: { status: 'running' } }); expect(await pending).toBe(false); expect(made.app.workspace.notice.get()).toBeNull();
  });
  it('lets no agent identity decide', async () => { const made = await setup({}, AGENT); const before = made.net.calls.length; await expect(open(made)).rejects.toThrow('Only a person'); await expect(made.app.campaigns.decide({ confirmed: true })).rejects.toThrow('Only a person'); expect(made.net.calls).toHaveLength(before); });
});
describe('delegations', () => {
  const INPUT = { ceiling: '1000', perRun: '100', providers: 'p1', maxApprovals: '', program: '', days: '7' }; const PATH = 'POST /projects/proj1/approval-delegations';
  it('keeps the first expiry when an unchanged form is retried', async () => {
    const { app, net, clock } = await setup({ [PATH]: { status: 500 } }); const form = app.campaigns.delegationForm(); await expect(form.onSubmit(INPUT)).rejects.toThrow(); await clock.advance(60000);
    net.routes[PATH] = { json: { id: 'd1', expires_at: 'soon' } }; await form.onSubmit(INPUT); const [first, second] = net.sent(PATH); expect(second!.body).toEqual(first!.body); expect(second!.headers['Idempotency-Key']).toBe(first!.headers['Idempotency-Key']);
    await clock.advance(1000); await form.onSubmit(INPUT); expect(net.sent(PATH)[2]!.body).not.toEqual(first!.body);
  });
  it('revokes the exact revision shown', async () => {
    const { app, net } = await setup({ 'POST /approval-delegations/d1/revoke': { json: {} } }); const form = app.campaigns.revocationForm({ id: 'd1', revision: 4, terms_digest: digest('c') }); expect(form.details).toEqual([['Delegation', 'd1'], ['Revision', '4'], ['Terms digest', digest('c')]]);
    await form.onSubmit({}); expect(net.sent('POST /approval-delegations/d1/revoke')[0]!.body).toEqual({ expected_revision: 4 }); expect(() => app.campaigns.revocationForm({ id: 'd1' })).toThrow('no usable revision');
  });
});
it('appends wave pages and refuses another wave', async () => {
  const item = (id: number) => ({ campaign_id: `c${id}` }); const PATH = 'GET /projects/proj1/campaign-waves/w1/results-digest'; const { app, net } = await setup({ [PATH]: call => ({ json: { wave_label: 'w1', campaigns: [item(call.path.includes('offset=0&') ? 0 : 1)] } }) });
  await app.campaigns.showWave('w1'); await app.campaigns.showWave('w1', true); expect(app.campaigns.wave.get().value!.campaigns).toEqual([item(0), item(1)]); expect(net.sent(PATH)[1]!.path).toContain('offset=1&limit=64');
  net.routes[PATH] = { json: { wave_label: 'other', campaigns: [] } }; await expect(app.campaigns.showWave('w1')).rejects.toThrow('matching wave digest');
});

import assert from 'node:assert/strict';
import { test } from 'node:test';
import { campaignActions, createCampaignsView, decisionBody, delegationRequest, EFFECTS, digestRows, stageRows } from '../campaigns.mjs';
import { allText, buttonIn, settle, viewFixture } from './view-fixture.mjs';

const digest = 'a'.repeat(64);
const campaign = (changes = {}) => ({ id: 'camp_1', project_id: 'p1', status: 'submitted', revision: 1, spec_digest: digest,
  budget_cap_cents: 500, held_cents: 0, settled_cents: 0, created_at: '2026-12-01T00:00:00Z', approval: null,
  spec: { name: '<img src=x onerror=alert(1)>', metadata: { wave_label: 'wave-1' }, stages: [{ key: 'train', provider: 'salad' }] },
  stages: [{ stage_key: 'train', status: 'pending', attempts_used: 0, provider_id: null, updated_at: 'now' }], attempts: [],
  pending_human_approval: [{ kind: 'campaign_approval', awaiting: 'a person', spec_digest: digest }], ...changes });
const delegation = { id: 'deleg_1', state: 'active', status: 'active', revision: 3, terms_digest: 'b'.repeat(64), created_by_principal_id: 'owner',
  expires_at: '2027-01-01T00:00:00Z', terms: { budget_ceiling_cents: 900, per_run_cap_cents: 100, allowed_providers: ['salad'], review_rule: {} } };
const authority = { project_id: 'p1', as_of: 'now', approver_healthy: false, may_run_unattended: [], delegations: [{ id: 'deleg_1', effective: false, blocked_by: ['ceiling_reached'] }],
  requires_human: [{ code: 'every_campaign', detail: 'Every campaign waits for a person.' }], boundary: 'A read.' };
const api = (changes = {}) => ({ campaigns: async () => ({ campaigns: [campaign()] }), campaign: async () => campaign(),
  approvalDelegations: async () => ({ approval_delegations: [delegation] }), unattendedAuthority: async () => authority,
  approveCampaign: async () => campaign({ status: 'running', revision: 2 }), rejectCampaign: async () => campaign({ status: 'cancelled', revision: 2 }),
  revokeApprovalDelegation: async () => ({}), createApprovalDelegation: async () => ({ id: 'deleg_2', expires_at: 'later' }), ...changes });
async function opened(changes, identity) {
  const ui = viewFixture(createCampaignsView, api(changes), identity);
  await ui.view.load(); await ui.click(buttonIn(ui.$('campaign-list'), 'Open campaign')); return ui;
}

test('actions follow the statuses the control plane accepts', () => {
  const actions = status => campaignActions({ status });
  assert.deepEqual(actions('submitted'), ['approve', 'reject']);
  assert.deepEqual(actions('running'), ['cancel']);
  assert.deepEqual(actions('paused_delegation_lapsed'), ['reapprove', 'cancel']);
  assert.deepEqual(actions('cancel_requested'), ['cleanup']);
  for (const status of ['succeeded', 'failed', 'stopped', 'cancelled', 'new_status', undefined]) assert.deepEqual(actions(status), []);
});

test('a blocked campaign is offered cleanup only while it is being cancelled', () => {
  const cleanup = [{ status: 'cancel_requested', stop_reason: 'cancel: stop' }, { status: 'cancel_requested', stop_reason: null }, { status: 'blocked', stop_reason: 'cancel: stop' }];
  for (const item of cleanup) {
    assert.equal(campaignActions(item)[0], 'cleanup');
    assert.match(EFFECTS[campaignActions(item)[0]], /cleanup.*does not start new stages/);
  }
  for (const stop_reason of ['runner_error: KeyError', 'budget_overrun', 'something_new', 'not a cancel: prefix', '', null, undefined]) {
    const actions = campaignActions({ status: 'blocked', stop_reason });
    assert.deepEqual(actions, ['resume', 'cancel']);
    assert.match(EFFECTS[actions[0]], /may resume.*spend up to its budget cap/);
    assert.doesNotMatch(EFFECTS[actions[0]], /does not start new stages|cleanup/);
  }
});

test('the blocked-campaign dialog states the effect that matches its stop reason', async () => {
  const review = async (changes, label) => {
    const ui = await opened({ campaign: async () => campaign(changes) });
    await ui.click(buttonIn(ui.$('campaign-detail'), label)); return ui;
  };
  for (const status of ['cancel_requested', 'blocked']) {
    const ui = await review({ status, stop_reason: 'cancel: stop' }, 'Review cleanup re-approval');
    assert.match(allText(ui.$('campaign-decision-detail')), /does not start new stages/);
  }
  const ui = await review({ status: 'blocked', stop_reason: 'runner_error: KeyError' }, 'Review re-approval to resume');
  const text = allText(ui.$('campaign-decision-detail'));
  assert.match(text, /runner_error: KeyError.*may resume.*spend up to its budget cap/s); assert.doesNotMatch(text, /does not start new stages/);
  assert.equal(buttonIn(ui.$('campaign-detail'), 'Review cleanup re-approval'), undefined);
  assert.equal(ui.$('campaign-decision-submit').textContent, 'Re-approve and allow spending');
  assert.equal(ui.$('campaign-decision-delegation-field').hidden, true, 'the server refuses a delegation here');
  ui.$('campaign-decision-confirm').checked = true; await ui.submit('campaign-decision-form');
  assert.deepEqual(ui.named('approveCampaign')[0][3], { expected_revision: 1, expected_spec_digest: digest });
});

test('stage rows use the newest attempt and total settled cost', () => {
  const rows = stageRows(campaign({ attempts: [{ stage_key: 'train', attempt: 2, status: 'succeeded', settled_cents: 5 }, { stage_key: 'train', attempt: 1, status: 'failed', settled_cents: 7 }, { stage_key: 'other', attempt: 1, settled_cents: 99 }] }));
  assert.deepEqual(rows[0].slice(0, 7), ['train', 'pending', 'salad', 0, '2: succeeded', 'none', '12 cents']);
  assert.deepEqual(digestRows({ stages: [{ stage_key: 'a', status: 'failed', final_metrics: { ic: 0.1 }, failure_origin: 'workload', failure_class: 'x', attempt_count: 1, output_count: null, cost_cents: 3 }] })[0],
    ['a', 'failed', 'ic=0.1', 'workload (x)', 1, null, '3 cents']);
});

test('decision bodies need confirmation and bind the reviewed revision and digest', () => {
  const review = { action: 'approve', revision: 4, digest };
  assert.throws(() => decisionBody(review, { confirmed: false }), /Confirm/);
  assert.deepEqual(decisionBody(review, { confirmed: true }), { expected_revision: 4, expected_spec_digest: digest });
  assert.equal(decisionBody(review, { confirmed: true, delegation: 'manual' }).no_review_delegation, true);
  assert.equal(decisionBody(review, { confirmed: true, delegation: 'deleg_1' }).review_delegation_id, 'deleg_1');
  assert.throws(() => decisionBody({ ...review, action: 'reject' }, { confirmed: true, reason: ' ' }), /reason/);
  assert.deepEqual(decisionBody({ ...review, action: 'cancel' }, { confirmed: true, reason: ' stop ' }), { expected_revision: 4, reason: 'stop' });
});

test('delegation terms are bounded before signing', () => {
  const input = { ceiling: '900', perRun: '100', providers: 'salad, local', days: '7', maxApprovals: '', program: '' };
  assert.deepEqual(delegationRequest(input, 0), { terms: { budget_ceiling_cents: 900, per_run_cap_cents: 100, allowed_providers: ['salad', 'local'] }, expires_at: '1970-01-08T00:00:00.000Z' });
  for (const bad of [{ ceiling: '1.5' }, { perRun: '901' }, { providers: ' ' }, { days: '31' }, { maxApprovals: '0' }]) assert.throws(() => delegationRequest({ ...input, ...bad }, 0));
});

test('approval re-reads the campaign, shows its digest, and sends nothing until confirmed', async () => {
  let reads = 0; const fresh = 'c'.repeat(64);
  const ui = await opened({ campaign: async () => (++reads === 1 ? campaign() : campaign({ revision: 2, spec_digest: fresh })) });
  assert.match(allText(ui.$('campaign-detail')), /<img src=x/, 'API text stays literal text');
  await ui.click(buttonIn(ui.$('campaign-detail'), 'Review approval'));
  assert.equal(ui.$('campaign-decision-dialog').open, true);
  assert.equal(ui.$('campaign-decision-digest').textContent, fresh);
  assert.match(allText(ui.$('campaign-decision-delegation')), /deleg_1/);
  await ui.submit('campaign-decision-form');
  assert.equal(ui.named('approveCampaign').length, 0); assert.match(ui.state.errors.at(-1), /Confirm/);
  ui.$('campaign-decision-confirm').checked = true; ui.$('campaign-wave-digest').children = [ui.$('campaign-detail')];
  await ui.submit('campaign-decision-form');
  assert.equal(ui.$('campaign-wave-digest').children.length, 0, 'a digest read before the decision is dropped');
  assert.deepEqual(ui.named('approveCampaign')[0], ['approveCampaign', 'one', 'camp_1', { expected_revision: 2, expected_spec_digest: fresh }, 'key']);
  assert.equal(ui.$('campaign-decision-dialog').open, false);
  assert.match(ui.state.notices.at(-1), /status running/);
});

test('rejection requires a reason and a campaign approved meanwhile is not offered for rejection', async () => {
  const ui = await opened();
  await ui.click(buttonIn(ui.$('campaign-detail'), 'Review rejection'));
  assert.equal(ui.$('campaign-decision-digest').textContent, digest);
  ui.$('campaign-decision-confirm').checked = true; ui.$('campaign-decision-reason').value = 'wrong data';
  await ui.submit('campaign-decision-form');
  assert.deepEqual(ui.named('rejectCampaign')[0][3], { expected_revision: 1, reason: 'wrong data' });
  let reads = 0;
  const raced = await opened({ campaign: async () => (++reads === 1 ? campaign() : campaign({ status: 'running', revision: 2 })) });
  await raced.click(buttonIn(raced.$('campaign-detail'), 'Review rejection'));
  assert.ok(!raced.$('campaign-decision-dialog').open); assert.match(raced.state.errors[0], /now running/);
});

test('a project switch discards late reads and open reviews', async () => {
  const ui = await opened();
  await ui.click(buttonIn(ui.$('campaign-detail'), 'Review approval'));
  ui.$('campaign-decision-confirm').checked = true;
  ui.state.project = { id: 'p2' }; ui.state.epoch++;
  await ui.submit('campaign-decision-form');
  assert.equal(ui.named('approveCampaign').length, 0); assert.match(ui.state.errors.at(-1), /no longer current/);
  let finish; const slow = viewFixture(createCampaignsView, api({ campaigns: () => new Promise(resolve => { finish = resolve; }) }));
  const loading = slow.view.load(); slow.state.epoch++; slow.view.clear(); finish({ campaigns: [campaign()] }); await loading;
  assert.equal(slow.$('campaign-list').children.length, 0);
});

test('commands are fenced for agents and for offline or held workspaces', async () => {
  const agent = await opened({}, { role: 'agent', kind: 'agent' });
  assert.equal(buttonIn(agent.$('campaign-detail'), 'Review approval').disabled, true);
  assert.equal(buttonIn(agent.$('delegation-list'), 'Pending campaigns'), undefined, 'this read would end an agent connection');
  const ui = await opened(); ui.state.mutable = false; ui.view.availability();
  assert.equal(buttonIn(ui.$('campaign-detail'), 'Review rejection').disabled, true);
  assert.equal(ui.$('campaign-decision-submit').disabled, true);
  assert.ok(!buttonIn(ui.$('campaign-detail'), 'Show results digest').disabled, 'reads stay available');
});

test('one failed section does not hide the others', async () => {
  const ui = viewFixture(createCampaignsView, api({ approvalDelegations: async () => { throw new Error('delegations failed'); } }));
  await assert.rejects(ui.view.load(), /delegations failed/);
  assert.match(allText(ui.$('campaign-list')), /camp_1/); assert.match(allText(ui.$('unattended-authority')), /ceiling_reached/);
});

test('results and wave digests render, including an unverifiable receipt', async () => {
  const ui = await opened({ campaignResultsDigest: async () => ({ campaign_id: 'camp_1', status: 'failed', source: 'recorded_state', stages: [], total_cost_cents: 4 }),
    campaignWaveDigest: async (_id, _project, label, page) => ({ wave_label: label, campaign_count: 65, status_counts: { failed: 65 }, truncated: page.offset === 0, campaigns: [{ campaign_id: page.offset ? 'camp_9' : 'camp_1', status: 'failed', error: 'receipt_digest_mismatch' }] }) });
  await ui.click(buttonIn(ui.$('campaign-detail'), 'Show results digest'));
  assert.match(allText(ui.$('campaign-digest')), /no verified receipt/);
  await ui.click(buttonIn(ui.$('campaign-detail'), 'Show wave wave-1'));
  assert.match(allText(ui.$('campaign-wave-digest')), /receipt_digest_mismatch/);
  await ui.click(buttonIn(ui.$('campaign-wave-digest'), 'More campaigns in this wave'));
  assert.deepEqual(ui.named('campaignWaveDigest')[1][4], { offset: 1, limit: 64 });
  assert.match(allText(ui.$('campaign-wave-digest')), /camp_1.*camp_9/s);
});

test('delegation list, pending campaigns, revoke and create follow the exact reviewed record', async () => {
  let attempts = 0;
  const ui = await opened({ pendingCampaigns: async () => ({ delegation_id: 'deleg_1', state: 'active', campaigns: [{ campaign_id: 'camp_1', spec_digest: digest, revision: 1, budget_cap_cents: 5, route: 'owner' }] }),
    createApprovalDelegation: async () => { if (++attempts === 1) throw new Error('Command outcome is unknown.'); return { id: 'deleg_2' }; } });
  await ui.click(buttonIn(ui.$('delegation-list'), 'Pending campaigns'));
  assert.match(allText(ui.$('delegation-pending')), new RegExp(digest));
  await ui.click(buttonIn(ui.$('delegation-list'), 'Review revocation'));
  assert.match(allText(ui.$('delegation-revoke-detail')), new RegExp('b'.repeat(64)));
  ui.$('delegation-revoke-confirm').checked = true; await ui.submit('delegation-revoke-form');
  assert.deepEqual(ui.named('revokeApprovalDelegation')[0].slice(2), ['deleg_1', { expected_revision: 3 }, 'key']);
  for (const [id, value] of [['ceiling', '900'], ['per-run', '100'], ['providers', 'salad'], ['days', '7']]) ui.$(`delegation-${id}`).value = value;
  ui.$('delegation-confirm').checked = true;
  await ui.submit('delegation-form'); await new Promise(resolve => setTimeout(resolve, 5)); await ui.submit('delegation-form'); await settle();
  const [first, second] = ui.named('createApprovalDelegation');
  assert.deepEqual(first[3], second[3], 'a retry repeats the exact body, including its expiry');
});

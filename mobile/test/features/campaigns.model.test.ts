import { describe, expect, it } from 'vitest';
import { cents, isDigest, isRevision, shown } from '../../src/core/format';
import { ACTIONS, campaignActions, decisionBody, delegationRequest, digestRows, EFFECTS, stageRows } from '../../src/features/campaigns/model';
import { desktop, hasDesktop } from '../desktop';
import { digest } from '../fakes';

const CASES: [string, string | null, string[]][] = [['submitted', null, ['approve', 'reject']], ['paused_delegation_lapsed', null, ['reapprove', 'cancel']], ['blocked', null, ['resume', 'cancel']], ['blocked', 'budget', ['resume', 'cancel']],
  ['blocked', 'cancel:person', ['cleanup', 'cancel']], ['cancel_requested', null, ['cleanup']], ['running', null, ['cancel']], ['stopping', null, ['cancel']], ['succeeded', null, []], ['stopped', null, []], ['failed', null, []], ['cancelled', null, []], ['new_state', null, []]];
const review = (action: string) => ({ action, revision: 3, digest: digest() });
const DETAIL = { spec: { stages: [{ key: 'train', provider: 'p1' }, { key: 'eval', provider: 'p2' }] }, stages: [{ stage_key: 'train', status: 'running', attempts_used: 2, updated_at: 'T' }, { stage_key: 'eval', status: 'waiting', provider_id: 'p9', attempts_used: 0 }],
  attempts: [{ stage_key: 'train', attempt: 2, status: 'running', settled_cents: null }, { stage_key: 'train', attempt: 1, status: 'failed', failure_class: 'oom', settled_cents: 40 }] };
const DIGEST = { stages: [{ stage_key: 'train', status: 'succeeded', final_metrics: { loss: 0.5, n: 2 }, metrics_truncated: true, attempt_count: 1, output_count: 2, cost_cents: 7 }, { stage_key: 'eval', status: 'failed', failure_origin: 'infra', final_metrics: {}, attempt_count: 2, output_count: 0 }] };
const INPUT = { ceiling: '1000', perRun: '100', providers: 'p1, p2 p1', maxApprovals: '', program: ' ', days: '7' }; const NOW = Date.UTC(2030, 0, 1);
const INPUTS = [INPUT, { ...INPUT, maxApprovals: '5', program: ' x ' }, { ...INPUT, ceiling: '0' }, { ...INPUT, ceiling: '10000001' }, { ...INPUT, ceiling: '1.5' }, { ...INPUT, ceiling: '' }, { ...INPUT, perRun: '1001' }, { ...INPUT, providers: ' ' },
  { ...INPUT, providers: Array.from({ length: 17 }, (_item, index) => `p${index}`).join(' ') }, { ...INPUT, maxApprovals: '1001' }, { ...INPUT, days: '31' }, { ...INPUT, days: '0' }, {}];
const outcome = (work: () => unknown) => { try { return work(); } catch (error) { return `refused: ${(error as Error).message}`; } };

describe('campaign model', () => {
  it.each(CASES)('offers for %s (%s): %j', (status, stop_reason, actions) => { expect(campaignActions({ status, stop_reason })).toEqual(actions); });
  it('offers nothing without a campaign', () => { expect(campaignActions(null)).toEqual([]); });
  it('builds an exact decision only when confirmed', () => {
    expect(() => decisionBody(review('approve'), { confirmed: false })).toThrow('Confirm'); expect(decisionBody(review('approve'), { confirmed: true })).toEqual({ expected_revision: 3, expected_spec_digest: digest() });
    expect(decisionBody(review('reapprove'), { confirmed: true, delegation: 'manual' })).toMatchObject({ no_review_delegation: true }); expect(decisionBody(review('approve'), { confirmed: true, delegation: 'd1' })).toMatchObject({ review_delegation_id: 'd1' });
    for (const action of ['reject', 'cancel']) { expect(() => decisionBody(review(action), { confirmed: true, reason: ' ' })).toThrow('reason'); expect(decisionBody(review(action), { confirmed: true, reason: ' no ' })).toEqual({ expected_revision: 3, reason: 'no' }); }
  });
  it('bounds a delegation', () => {
    expect(delegationRequest(INPUT, NOW)).toEqual({ terms: { budget_ceiling_cents: 1000, per_run_cap_cents: 100, allowed_providers: ['p1', 'p2'] }, expires_at: '2030-01-08T00:00:00.000Z' });
    for (const input of INPUTS.slice(2)) expect(() => delegationRequest(input, NOW)).toThrow();
  });
  it('summarizes stages and results', () => {
    expect(stageRows(DETAIL)).toEqual([['train', 'running', 'p1', 2, '2: running', 'none', '40 cents', 'T'], ['eval', 'waiting', 'p9', 0, 'no attempt', 'none', '0 cents', undefined]]); expect(stageRows(null)).toEqual([]);
    expect(digestRows(DIGEST)[0]).toEqual(['train', 'succeeded', 'loss=0.5, n=2 (truncated)', 'none', 1, 2, '7 cents']); expect(digestRows(DIGEST)[1]!.slice(2, 4)).toEqual(['none recorded', 'infra (no class)']);
  });
  it.skipIf(!hasDesktop)('equals desktop/campaigns.mjs and view-tools.mjs', async () => {
    const original = await desktop('campaigns.mjs'); const tools = await desktop('view-tools.mjs');
    for (const [status, stop_reason] of CASES) expect(campaignActions({ status, stop_reason })).toEqual(original.campaignActions({ status, stop_reason }));
    for (const detail of [DETAIL, {}, null]) expect(stageRows(detail)).toEqual(original.stageRows(detail)); for (const value of [DIGEST, {}, null]) expect(digestRows(value)).toEqual(original.digestRows(value));
    for (const action of Object.keys(ACTIONS)) for (const input of [{ confirmed: false }, { confirmed: true }, { confirmed: true, reason: ' r ' }, { confirmed: true, delegation: 'manual' }, { confirmed: true, delegation: 'd1' }]) expect(outcome(() => decisionBody(review(action), input))).toEqual(outcome(() => original.decisionBody(review(action), input)));
    for (const input of INPUTS) expect(outcome(() => delegationRequest(input, NOW))).toEqual(outcome(() => original.delegationRequest(input, NOW)));
    expect(EFFECTS).toEqual(original.EFFECTS);
    for (const value of [null, undefined, '', 0, 'x', { a: 1 }, 3.5, NaN, digest(), 'A'.repeat(64), 1, -1]) expect([shown(value), cents(value), isDigest(value), isRevision(value)]).toEqual([tools.shown(value), tools.cents(value), tools.isDigest(value), tools.isRevision(value)]);
  });
});

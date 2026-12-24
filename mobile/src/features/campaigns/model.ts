import type { Campaign, ResultsDigest } from '../../api/types';
import { UserError } from '../../core/errors';
import { cents } from '../../core/format';

/** Ports of the pure functions in desktop/campaigns.mjs; tests compare the two. */
export type CampaignAction = 'approve' | 'reapprove' | 'cleanup' | 'resume' | 'reject' | 'cancel';
export const FINISHED = ['succeeded', 'stopped', 'failed', 'cancelled'];
export const ACTIONS: Record<CampaignAction, { label: string; title: string; submit: string }> = {
  approve: { label: 'Review approval', title: 'Approve campaign', submit: 'Approve this exact spec' },
  reapprove: { label: 'Review re-approval', title: 'Re-approve campaign', submit: 'Re-approve this exact spec' },
  cleanup: { label: 'Review cleanup re-approval', title: 'Re-approve for cleanup', submit: 'Re-approve cleanup of this exact spec' },
  resume: { label: 'Review re-approval to resume', title: 'Re-approve blocked campaign', submit: 'Re-approve and allow spending' },
  reject: { label: 'Review rejection', title: 'Reject campaign', submit: 'Reject this campaign' },
  cancel: { label: 'Review cancellation', title: 'Cancel campaign', submit: 'Request cancellation' },
};
export const EFFECTS: Record<CampaignAction, string> = {
  approve: 'Approval authorizes the control plane to run this spec and spend up to its budget cap. It is not proof that anything ran.',
  reapprove: 'The earlier approval lapsed. Re-approval lets this spec continue under the same cap. If the first approval stated unlock requirements, restate them with the CLI; this screen cannot.',
  cleanup: 'This lets the platform finish observation and cleanup of a campaign that is being cancelled. It does not start new stages.',
  resume: 'This campaign is blocked, not cancelled. Re-approval may resume it: the control plane can start its remaining stages and spend up to its budget cap. To end it instead, request cancellation.',
  reject: 'Rejection ends a campaign that was never approved. The control plane records it as a cancellation whose reason starts with “Rejected:”.',
  cancel: 'Cancellation is a request. Running attempts stay unresolved until their termination is observed; settled cost is not refunded.',
};
export const stops = (action: CampaignAction) => action === 'reject' || action === 'cancel';
export const isCampaignAction = (value: string): value is CampaignAction => Object.hasOwn(ACTIONS, value);

export function campaignActions(campaign: Pick<Campaign, 'status' | 'stop_reason'> | null | undefined): CampaignAction[] {
  const status = campaign?.status;
  if (status === 'submitted') return ['approve', 'reject'];
  if (status === 'paused_delegation_lapsed') return ['reapprove', 'cancel'];
  // A block during a cancellation only ever returns to that cancellation. Any other block
  // can resume forward work once a person re-approves.
  if (status === 'blocked') return [String(campaign?.stop_reason || '').startsWith('cancel:') ? 'cleanup' : 'resume', 'cancel'];
  if (status === 'cancel_requested') return ['cleanup'];
  return status === 'running' || status === 'stopping' ? ['cancel'] : [];
}

export const STAGE_HEADERS = ['Stage', 'Status', 'Provider', 'Attempts used', 'Newest attempt', 'Failure class', 'Settled', 'Updated'];
export function stageRows(detail: Partial<Campaign> | null | undefined): unknown[][] {
  const attempts = Array.isArray(detail?.attempts) ? detail.attempts : [];
  return (Array.isArray(detail?.stages) ? detail.stages : []).map(stage => {
    const own = attempts.filter(item => item.stage_key === stage.stage_key);
    const last = own.reduce<(typeof own)[number] | null>((newest, item) => (!newest || (item.attempt ?? 0) > (newest.attempt ?? 0) ? item : newest), null);
    const settled = own.reduce((sum, item) => sum + (item.settled_cents ?? 0), 0);
    const declared = detail?.spec?.stages?.find?.(item => item.key === stage.stage_key);
    return [stage.stage_key, stage.status, stage.provider_id ?? declared?.provider, stage.attempts_used,
      last ? `${last.attempt}: ${last.status}` : 'no attempt', last?.failure_class ?? 'none', cents(settled), stage.updated_at];
  });
}

export function metricsText(metrics: Record<string, unknown> | null | undefined): string {
  const entries = Object.entries(metrics ?? {});
  return entries.length ? entries.map(([name, value]) => `${name}=${value}`).join(', ') : 'none recorded';
}

export const DIGEST_HEADERS = ['Stage', 'Status', 'Final metrics', 'Failure origin', 'Attempts', 'Outputs', 'Cost'];
export function digestRows(digest: ResultsDigest | null | undefined): unknown[][] {
  return (Array.isArray(digest?.stages) ? digest.stages : []).map(stage => [stage.stage_key, stage.status,
    metricsText(stage.final_metrics) + (stage.metrics_truncated ? ' (truncated)' : ''),
    stage.failure_origin ? `${stage.failure_origin} (${stage.failure_class ?? 'no class'})` : 'none',
    stage.attempt_count, stage.output_count, cents(stage.cost_cents)]);
}

/** The exact command body for a reviewed campaign. Throws unless the person confirmed. */
export function decisionBody(review: { action: string; revision: number; digest: string },
  { confirmed, reason = '', delegation = '' }: { confirmed: boolean; reason?: string; delegation?: string }): Record<string, unknown> {
  if (!confirmed) throw new UserError('Confirm the displayed spec digest first.');
  if (['reject', 'cancel'].includes(review.action)) {
    if (!reason.trim()) throw new UserError('Give a reason.');
    return { expected_revision: review.revision, reason: reason.trim() };
  }
  const body: Record<string, unknown> = { expected_revision: review.revision, expected_spec_digest: review.digest };
  if (delegation === 'manual') body.no_review_delegation = true;
  else if (delegation) body.review_delegation_id = delegation;
  return body;
}

export interface DelegationInput { ceiling?: string; perRun?: string; providers?: string; maxApprovals?: string; program?: string; days?: string }
/** A delegation request from text inputs; `now` is fixed by the caller so a retry can be exact. */
export function delegationRequest(input: DelegationInput, now: number) {
  const whole = (value: unknown, name: string, max: number): number => {
    const number = Number(value);
    if (!String(value ?? '').trim() || !Number.isSafeInteger(number) || number < 1 || number > max) {
      throw new UserError(`${name} must be a whole number from 1 to ${max}.`);
    }
    return number;
  };
  const terms: Record<string, unknown> & { budget_ceiling_cents: number; per_run_cap_cents: number; allowed_providers: string[] } = {
    budget_ceiling_cents: whole(input.ceiling, 'Budget ceiling', 10000000),
    per_run_cap_cents: whole(input.perRun, 'Per-campaign cap', 10000000),
    allowed_providers: [...new Set(String(input.providers ?? '').split(/[\s,]+/).filter(Boolean))] };
  if (terms.per_run_cap_cents > terms.budget_ceiling_cents) throw new UserError('The per-campaign cap cannot exceed the budget ceiling.');
  if (!terms.allowed_providers.length || terms.allowed_providers.length > 16) throw new UserError('List 1 to 16 provider IDs.');
  if (String(input.maxApprovals ?? '').trim()) terms.max_approvals = whole(input.maxApprovals, 'Maximum approvals', 1000);
  if (String(input.program ?? '').trim()) terms.program_id = String(input.program).trim();
  const days = whole(input.days, 'Days until expiry', 30);
  return { terms, expires_at: new Date(now + days * 86400000).toISOString() };
}

import { boundedInteger, invalid } from './validators';

/** Closed request bodies, rebuilt from fixed key lists (ports from desktop/connection.mjs),
 * so nothing else a screen passes can reach the control plane. */
type Body = Record<string, unknown>;

export function closedBody(value: unknown, keys: string[], message: string): Body {
  if (!value || typeof value !== 'object' || Array.isArray(value) ||
      Object.keys(value).some(key => !keys.includes(key))) invalid(message);
  return value as Body;
}
export function boundedText(value: unknown, max: number, message: string): string {
  const text = typeof value === 'string' ? value.trim() : '';
  if (!text || text.length > max) invalid(message);
  return text;
}
const expectedRevision = (value: unknown) => boundedInteger(value, 1, Number.MAX_SAFE_INTEGER, 'Invalid expected revision.');

export function campaignApprovalBody(input: unknown): Body {
  const message = 'Invalid campaign approval.';
  const body = closedBody(input, ['expected_revision', 'expected_spec_digest', 'review_delegation_id', 'no_review_delegation'], message);
  if (typeof body.expected_spec_digest !== 'string' || !/^[0-9a-f]{64}$/.test(body.expected_spec_digest)) invalid('Invalid campaign spec digest.');
  const payload: Body = { expected_revision: expectedRevision(body.expected_revision), expected_spec_digest: body.expected_spec_digest };
  if (body.review_delegation_id !== undefined) {
    if (typeof body.review_delegation_id !== 'string' || !/^[a-zA-Z0-9_-]{1,128}$/.test(body.review_delegation_id)) invalid('Invalid resource identifier.');
    payload.review_delegation_id = body.review_delegation_id;
  }
  if (body.no_review_delegation !== undefined) {
    if (body.no_review_delegation !== true || payload.review_delegation_id) invalid(message);
    payload.no_review_delegation = true;
  }
  return payload;
}

export function campaignCancelBody(input: unknown, prefix = ''): Body {
  const body = closedBody(input, ['expected_revision', 'reason'], 'Invalid campaign cancellation.');
  return { expected_revision: expectedRevision(body.expected_revision),
    reason: prefix + boundedText(body.reason, 1000 - prefix.length, 'A bounded reason is required.') };
}

export function delegationBody(input: unknown): Body {
  const message = 'Invalid approval delegation.';
  const body = closedBody(input, ['terms', 'expires_at'], message);
  const terms = closedBody(body.terms, ['budget_ceiling_cents', 'per_run_cap_cents', 'allowed_providers', 'max_approvals', 'program_id'], message);
  const ceiling = boundedInteger(terms.budget_ceiling_cents, 1, 10000000, message);
  const payload: Body = { budget_ceiling_cents: ceiling, per_run_cap_cents: boundedInteger(terms.per_run_cap_cents, 1, ceiling, message) };
  const providers = terms.allowed_providers;
  if (!Array.isArray(providers) || providers.length < 1 || providers.length > 16 || new Set(providers).size !== providers.length ||
      providers.some(name => typeof name !== 'string' || !name.trim() || name.length > 200)) invalid(message);
  payload.allowed_providers = [...(providers as string[])];
  if (terms.max_approvals !== undefined) payload.max_approvals = boundedInteger(terms.max_approvals, 1, 1000, message);
  if (terms.program_id !== undefined) payload.program_id = boundedText(terms.program_id, 200, message);
  const expires = body.expires_at;
  if (typeof expires !== 'string' || expires.length > 64 ||
      !/^\d{4}-\d\d-\d\dT\d\d:\d\d(:\d\d(\.\d+)?)?(Z|[+-]\d\d:\d\d)$/.test(expires) || !Number.isFinite(Date.parse(expires))) {
    invalid('Invalid approval delegation expiry.');
  }
  return { terms: payload, expires_at: expires };
}

export function delegationRevokeBody(input: unknown): Body {
  const body = closedBody(input, ['expected_revision'], 'Invalid delegation revocation.');
  return { expected_revision: expectedRevision(body.expected_revision) };
}
export function agentReasonBody(input: unknown): Body {
  const body = closedBody(input, ['reason'], 'Invalid agent control request.');
  return { reason: boundedText(body.reason, 200, 'A reason of at most 200 characters is required.') };
}
export function agentAnswerBody(input: unknown): Body {
  const body = closedBody(input, ['answer'], 'Invalid agent answer.');
  return { answer: boundedText(body.answer, 8000, 'An answer of at most 8000 characters is required.') };
}
export function agentMessageBody(input: unknown): Body {
  const body = closedBody(input, ['text'], 'Invalid agent message.');
  return { text: boundedText(body.text, 8000, 'A message of at most 8000 characters is required.') };
}
export function dispositionBody(input: unknown): Body {
  const message = 'Invalid human quarantine-retention review.';
  const keys = ['expected_manifest_digest', 'expected_revision', 'disposition', 'rationale'];
  const body = closedBody(input, keys, message);
  if (Object.keys(body).length !== 4 || typeof body.expected_manifest_digest !== 'string' ||
      !/^[0-9a-f]{64}$/.test(body.expected_manifest_digest) || !Number.isSafeInteger(body.expected_revision) ||
      (body.expected_revision as number) < 0 || body.disposition !== 'retain_quarantined' ||
      typeof body.rationale !== 'string' || !body.rationale.trim() || body.rationale.length > 8000) invalid(message);
  return body;
}

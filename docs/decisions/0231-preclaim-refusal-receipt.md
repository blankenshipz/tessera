# 0231 — A pre-claim refusal by the trusted Salad server is a recorded, bare receipt

## Status

Accepted. Narrows the receipt gate of the trusted Salad store and extends the retryable reconcile
of ADR 0216 with the guardian's `absent` verdict. No schema change and no migration.

## Context

`RemoteDispatcher.dispatch` commits an intent, calls the adapter, then always records a receipt.
When the trusted server's first `claim_proxy` raised (a preflight older than the claim's 5 s
bound after a slow intent write, a locked database, a lapsed lease), `request` returned
`admission_denied` with no claim written. The receipt was stamped `provider`, but the store only
accepts provider receipts for a nonce with a committed claim, so `record` raised Forbidden
("Live provider evidence intake is not activated."). The create effect was left with no receipt and
no claim; the unclaimed proof read it as a sent effect (`route_effect`), the attempt stayed
`unknown` holding its route slot, and the campaign blocked.

## Decision

1. The trusted store also accepts a provider receipt with no claim for its nonce when the body is
   the bare refusal: `unknown`, `admission_denied`, no provider or allocation id, no exchange
   field (request id, status, cost, rejection, field, request kind), no evidence, termination not
   confirmed, and `proxy_detail` empty or one of the closed pre-claim classes (`claim_conflict`,
   `claim_forbidden`, `claim_busy`, `claim_invalid`, `claim_error`). This is safe because
   `claim_proxy` refuses an effect that already has a receipt, so no provider call can follow it.
   Any other body without a claim is still Forbidden. The unclaimed proof then settles the attempt
   at 0 and it is retried as infrastructure.
2. The refused class is derived from the exception type only (never its text), logged, and carried
   as the receipt's `proxy_detail`.
3. The dispatcher's pre-intent staleness screen now covers every action (the claim's age bound
   applies to stop, observe and delete too); capacity and group checks stay create/start only.
4. A person's retryable reconcile also accepts the guardian's own `absent` verdict (read by
   control from the guardian record) and settles at 0, only when no output was retained or
   collected and the recorded final, if any, shows no accrued estimate or bill, orphan, pending
   escalation or open (`armed`/`unknown`) frame. Any other doubt refuses as before.

## Limits

Control relies on the guardian's own `absent` verdict; it does not re-read the provider list.

## Amended by ADR 0233

[ADR 0233](0233-cancelled-unknown-settlement.md) makes the `absent` reconcile refuse
(`create_acknowledged`) whenever control itself records a provider, allocation or machine id for
the attempt, and lets the campaign settle at 0 on either recorded basis (`guardian_absent_zero`,
`guardian_absence`) under the same condition.

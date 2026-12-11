# 0233 — A reconciled unknown attempt settles in any campaign status; an absent reconcile fails closed

## Status

Accepted. Amends the addendum of [ADR 0208](0208-route-width-admission-and-sibling-stop.md)
(an `unknown` attempt keeps its route slot), [ADR 0216](0216-limbo-states-automatic-exits.md)
(the retryable reconcile and the cancelled campaign's held unknown attempt) and
[ADR 0231](0231-preclaim-refusal-receipt.md) (the guardian's `absent` verdict). No schema change and
no migration.

## Context

An attempt that ended `unknown` and whose grant a person then reconciled stayed `unknown` and
unsettled when its campaign was `cancelled` (or `failed`, `succeeded`, `stopped`): only a live
campaign's runner pass settled it. Its campaign hold stayed held, its route slot stayed counted
against the project, and the next cancelled campaign's receipt still showed the hold. The only
exit was a database edit.

Two neighbouring gaps made that worse. A person's retryable reconcile accepted the guardian's
`absent` verdict only under the deployed basis (`guardian_absent_zero`), not the basis an earlier
draft recorded (`guardian_absence`), and the claimed attempt waiting in the campaign never read
the recorded basis at all. And the `absent` refusal checked the guardian's final but not what
control itself knew: a Salad row with a provider, allocation or machine id, or a live route, could
still be settled at 0.

## Decision

1. **Sweep.** The runner tick sweeps `unknown`, unsettled attempts whose grant is `reconciled`, in
   a campaign of any status (`cancelled`, `failed`, `succeeded`, `stopped`, `cancel_requested`, or
   `running` with a terminal stage). At most `SWEEP_LIMIT` (20) per pass from a rotating cursor;
   one attempt's error never stops the pass; a per-attempt backoff starts at `RETRY_SECONDS`
   (300) and doubles to `RETRY_MAX_SECONDS` (1800).
2. **Ownership.** The sweep leaves to a campaign pass what that pass settles: a `blocked`
   campaign (the blocked pass settles and retries), a live campaign whose stage is still driven,
   and a live campaign's attempt within `OWNER_GRACE_SECONDS` (600) of its reconcile.
3. **Settlement.** The attempt settles `failed_permanent` (class `infra_reconciled_retryable`
   when it was reconciled through the retryable route) at the provider's own settlement, never an
   amount the sweep chooses. The campaign hold is released through `campaign_settlement`. One
   transaction writes the settlement, `campaign.reconciled_unknown_settled` (attempt, grant,
   settlement cents and basis, reconcile basis, hold released) and `campaign.slot_freed` with
   reason `grant_reconciled`.
4. **Needs operator.** What the sweep cannot settle (a reconciled grant whose settlement waits or
   errors, or an unreconciled `unknown` attempt in a campaign that no pass runs) is named once,
   after `NEEDS_OPERATOR_SECONDS` (4 h), as `campaign.unknown_needs_operator` with the reason
   "needs operator: ..." and a closed code (`unknown_attempt_grant_unreconciled` or
   `reconciled_unknown_attempt_not_settled`). The stuck detector reports it as an
   `attempt_outcome_unknown` finding with evidence `needs_operator`. Its slot and hold stay held;
   a person's reconcile is the exit.
5. **Absent basis in the campaign.** A claimed Salad attempt whose grant was reconciled at 0
   through the retryable route with the recorded basis `guardian_absent_zero` or
   `guardian_absence`, read from the recorded `execution.grant_reconciled_retryable_infra` event
   and never from a caller field, settles at 0 (basis `human_reconcile`, class
   `infra_reconciled_retryable`) only if control's records name no provider resource
   (`acknowledged_create`). Otherwise the existing wait stands.
6. **Fail closed (refusal `create_acknowledged`).** The retryable reconcile's `absent` path refuses
   when control records any provider id, allocation id or machine id on the attempt's Salad row,
   a live receipt, any recorded route state of its route (or a route proposed for the attempt),
   any receipt in those states, or an `external_operations` row of its grant or operation with a
   provider id. Unreadable records refuse. This applies even when no guardian final is stored.
7. **Slot rule.** An `unknown` attempt whose grant is `reconciled` no longer counts toward a
   route slot; any other grant status, or a missing grant, keeps the slot. The project's
   `max_concurrency` already counted only `active` and `cancel_requested` grants and is unchanged.
   A `no_free_slot` placement skip detail now ends with the holders, for example
   `held: 1 route_active, 1 unknown_unreconciled_route_unconfirmed`.
8. **Terminal status is final.** Marking an attempt `unknown` never overwrites a terminal attempt
   status: the status write is conditional. A settled terminal attempt keeps its phase too. An
   unsettled terminal attempt (a `failed_permanent` one whose claimed route end is unconfirmed
   past the route window) keeps its status but takes the `unknown` phase, once, with one
   `campaign.terminal_attempt_held_unknown` event. That phase holds its route slot like an
   `unknown` status (`UNKNOWN_ROUTE_SQL`: until the route end is confirmed or the grant is
   reconciled), and the sweep treats it as a candidate: it settles at its grant's reconcile with
   its status kept (`status_kept` on the settled event), and while the grant stays unreconciled it
   is named `unknown_attempt_grant_unreconciled` after 4 h, in a live campaign too, since no stage
   driver settles a terminal attempt. Its hold stays held throughout.

## Consequences

A reconciled unknown attempt in a cancelled campaign settles on the next tick with no database
edit, and its hold and route slot return. An absent reconcile can no longer settle at 0 an attempt
that control knows created a provider resource. The sweep writes only settlements the provider
already computes; it infers no termination and charges nothing it could not charge before.

## Limits

The slot frees on the grant's status alone (item 7) while the hold stays held until a settlement,
and the attempt is named `reconciled_unknown_attempt_not_settled` after 4 h, in three cases where
control may still know a provider group exists: a legacy `guardian_absent_zero` reconcile recorded
before item 6; a provider id recorded after the reconcile; and a person reconciling a claimed
attempt at 0 outside the retryable route. No money leaks, but route width can over-admit there. A
slot ledger leased at admission is the intended follow-up.

## Not done

- The guardian absence-proof reader, a 24 h late-group watch gate and proof-based slot release for
  an unreconciled `unknown` attempt (from an earlier draft) are not taken; they are a separate
  change. An unreconciled unknown attempt keeps its slot and hold until a person reconciles it.
- No automatic reconcile of an unreconciled grant, and no change to what the guardian's `absent`
  verdict requires beyond the refusal in item 6.
- No new settlement amount, no charge inference and no provider call.

## Addendum 2: settling an absent attempt at its hold on the guardian's fresh final

An unknown attempt of a cancelled campaign can hold a concurrency slot and its campaign hold
indefinitely when the guardian reads its frame `absent`: the attempt's stored guardian final was
captured by the executor while the frame was still `armed` or `unknown`, so the 0-cent path
refuses it (`absent_accrual_unproven`), and the guardian's later proof of absence is never stored.

The person-only retryable reconcile now takes one more path, inside the same route, with no schema
change. When the guardian record reads `absent` and the only reason the 0-cent path refuses is that
the stored final is a readable `armed`/`unknown` capture with no accrual, bill, orphan or pending
escalation, control reads the guardian's fresh final (`read_final`, read-only) and then re-reads the
frame record; the sequence and record digest must equal the first read (a late group that re-arms
the frame refuses). The attempt is then settled **at its hold** (never 0, never a caller amount),
through the existing shared reconcile and the existing event, only when all hold:

- the campaign is `cancelled`, and the stored final has no never-0-cent marker;
- no output is kept, and control's records name no provider group, allocation or machine;
- the route's recorded effects are exactly one `create` (no start, no delete);
- the fresh final is `reconciled` with reason `lost_create_absent`, `create_rejected_absent` or
  `never_ready_absent` (operator reasons and `operator_lost_create_held` are excluded), with no
  orphan, pending escalation or uncertain allocation, and no estimate or bill above 0;
- the hold is at least 1 cent and within the grant's exposure.

The event carries `settlement_basis` `guardian_absent_fresh_final_bound`, the stored final's
status and reason, the fresh final's status, reason, estimate and digest, and the sequence and
digest of the frame read (the second read must equal the first, so one pair stands for both).
The stored final is never overwritten. Refusals are closed codes:
`absent_fresh_final_unproven`, `absent_fresh_final_unreadable`, `absent_fresh_final_moved`.

Limit: the guardian keeps watching after the settlement. A group created after it is cancelled by
that watch, but what it bills is outside the settled hold; the hold bounds the attempt as the
guardian proved it at the time of the reads, not any later provider resource.

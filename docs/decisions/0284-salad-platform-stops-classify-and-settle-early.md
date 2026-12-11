# ADR 0284: Salad stops made by the platform classify as infrastructure and settle early

## Status

Accepted. No schema change, no migration, no new endpoint. Budgets, holds, program caps, the
guardian's termination and accrual rules, lease fences, custody and receipts are unchanged. The
campaign-providers document gains one optional field, `salad_charge_deadline_seconds` (300 to
86400, default 3600, today's value). The per-attempt facts read (ADR 0281) gains `cause_owner`.
It amends ADR 0216 (charge deadline), ADR 0212 (guardian final refresh) and ADR 0257 (fenced
running leases), and ADR 0233 gains addendum 2 (absent creates of cancelled campaigns).

## Context

A guardian restart stopped running routes (stop cause `guardian_restart`). Three problems came
out of it:

1. One attempt was classified `infra_salad_safety_stop` and retried inside its campaign. Another
   attempt in the same restart, with the same receipt reason (`custody_stop_or_reconnect_unresolved`),
   failed permanently as `salad_not_passed`. A resubmission gate that accepts only infrastructure
   classes counted that as the arm's loss.
   - The safety class is selected only from the executor-recorded guardian final's first stop
     cause (`safety_stop_cause`).
   - While the guardian restarted, the executor's read of the final could return nothing. It then
     recorded no final, and the attempt fell through to `salad_not_passed`.
   - Control's own refresh of the final ran only for attempts in phase `unknown`, so nothing
     repaired it.
   - The `running_lease_fenced` and "Salad execution fenced." lines that preceded the exit are a
     consequence of the stop, not its cause. The driver's cancel sets the route's `desired=stop`, and
     a human cancel does the same, so a lease fence can never prove the platform owned the stop.
2. The correctly classified attempt waited the full 3600 s charge deadline, holding a campaign
   slot. Control's route record confirmed termination within seconds, and the guardian read the
   frame `stopped`. Settlement read only the executor-recorded final, which was not terminal.
3. An unknown attempt of a campaign cancelled weeks earlier held its hold and one route slot
   forever. Its guardian frame read `absent`: the guardian's own exact-name read found no group and
   its complete project list confirmed it. The person-only retryable reconcile still refused,
   because it judged the final the executor had stored while the frame was still `armed`.

The executor also logged a merely lapsed soft lease (renewals stalled for 150 s around a restart)
as `running_lease_fenced`. It fenced the adopted live attempt, and stopped renewing the lease for
its live-check child, which can still renew a lapsed lease with the trusted store.

## Decision

1. **Control reads the guardian's final before classifying.**
   - Before `verify_outcome`, when the executor recorded no final or a non-terminal one, control
     reads the final itself, through the same authenticated guardian reader as ADR 0212. Only the
     attempt's own reservation is read.
   - The write is limited to phases `outcome_recorded` and `unknown`. Its WHERE clause refuses a
     row that already holds a terminal (`stopped`/`reconciled`) final, so a recorded terminal final
     is never replaced.
   - The row write and `campaign.salad_guardian_final_refreshed` share one runner transaction.
   - The provider then classifies exactly as before, but on the refreshed row. A safety-plane
     first cause selects `infra_salad_safety_stop`, retried within `retry.infra_retries`.
2. **A bounded wait for an unreadable guardian.**
   - The attempt waits when all of these hold:
     - control's own read fails (`guardian_final_unreadable`);
     - no terminal final is stored;
     - the live receipt is readable and not `passed`.
   - The wait is at most `FINAL_CLASSIFY_WAIT_SECONDS` (300 s) from the first
     `campaign.salad_final_classify_wait` event. After it, the attempt classifies as it did before
     this ADR.
   - A receipt field only delays classification; it never admits a class.
3. **No new safety causes.** `SAFETY_STOP_CAUSES` is unchanged. `control_cancel`, a stop-only
   recovery and a lease fence stay out, because a person's cancel produces the same records.
4. **Early settlement at exactly the hold.** Before the charge deadline, an attempt with no
   recorded charge and no terminal executor-recorded final settles at its hold only when all of
   these hold, in order:
   - control's route record confirms termination;
   - control's own guardian read refreshes the stored final to a terminal one (written only in
     phases `awaiting_charge`, `outcome_recorded` or `resolved`);
   - `guardian_bound_refusal` passes;
   - the clean-guardian check passes: stopped or provider-confirmed reconcile; no orphan,
     escalation, budget fence or unknown rate; a published rate above 0; a finite estimate; no
     bill;
   - the bounded hold equals the attempt's hold, which is exactly what the deadline path settles;
   - control's own frame-record verdict is closed.

   Then:
   - `campaign.salad_charge_early_settled` is recorded once.
   - The settlement row and the hold release are written by the unchanged settle transaction.
   - A later recorded charge is reconciled as for every guardian-bounded settlement.

   Anything unproven waits for the deadline exactly as today. An attempt whose bound is an
   estimate other than the hold (a move, an interruption, a frame that was never allocated) is
   not settled by this check; once control's refresh has stored its terminal final, the
   ordinary guardian-bounded path settles it at that estimate, the same amount the deadline
   path reaches after its block and refresh.
5. **A configurable deadline.** `salad_charge_deadline_seconds` in the campaign-providers
   document is a strict integer from 300 to 86400; a bool or any other value is refused. Left
   out, the deadline is 3600 s (`CHARGE_DEADLINE_SECONDS`).
6. **Who owns a loss.** Each attempt fact has `cause_owner`:
   - `platform` when the stored failure class is infrastructure (`infra_failure`);
   - `stage` for any other `failed_permanent` attempt, with a class or without one (a missing
     class is never taken as the platform's);
   - otherwise null.

   It is derived from the stored class only. A resubmission or rerun gate should count only
   `stage` losses against an arm.
7. **A lapse is not a fence.**
   - `renew_execution_lease` raises `LeaseLapsed`, a `LeaseFenced` subclass, only when the soft
     lease lapsed, the caller is not trusted, the hard expiry has not passed and every fence
     check passed (lease epoch, active grant, grant epoch, no reported launch error). Every
     existing `except LeaseFenced` still catches it.
   - The same holds in the serial keepalive thread, for the running route's own lease and for
     the other kept-alive leases.
   - The executor notes it once as `running_lease_lapsed`. For an attempt in phase `executing`
     it does not fence, so the child's trusted renewal keeps the lease.
   - A lapse before launch still fences.
   - A moved epoch, an inactive grant or a passed hard expiry is a fence exactly as before.
8. **Absent creates of cancelled campaigns** are covered in ADR 0233 addendum 2:
   - the person-only retryable reconcile reads the guardian's fresh final and its frame record a
     second time;
   - it settles at the hold, never 0, only for a guardian-proved absence of a single create of a
     cancelled campaign with nothing accrued, billed, acknowledged or kept.

## Consequences

- Money is unchanged. Each new path settles exactly the amount an existing path would settle,
  only sooner, or reclassifies a stop that already settled the whole hold.
- Attempts classified before this change keep their class; nothing is reclassified.
- A stop whose first guardian cause is `control_cancel`, even one following a resumed frame after
  a guardian restart, stays `salad_not_passed`. Telling it apart needs guardian-side evidence of
  the resume, which is left for later.
- Control reads the guardian's final at most once per 60 s per attempt (`GUARDIAN_FINAL_REFRESH_SECONDS`)
  on these paths.
- The early-settled event is recorded in its own transaction just before the settle
  transaction, as the deadline path already does. A failed settle can leave the event without a
  settlement; the next pass settles it.

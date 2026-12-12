# ADR 0291: The Salad live check charges billed time, by the guardian's own bound

## Status

Accepted. No schema change, no migration, and no spec, plan or contract digest changes.
Amends the live check's pre-create cost check
([ADR 0206](0206-salad-provisioning-not-run-time.md),
[ADR 0207](0207-salad-runtime-retry-and-lease-window.md),
[ADR 0244](0244-salad-gpu-estimate-and-adapted-twins.md)). The guardian's reserve admission,
running cap, accrual and budget fence are unchanged.

## Context

On 2026-12-12 smoke A4 ran one GPU stage on `r3-gpu-3090`: published rate 0.20 USD/h,
`max_duration_seconds` 600, hold 10 cents. The guardian reserved the frame. The live check then
refused the create with `unknown exposure blocks new work`, twice, and the stage's infra retry
was spent.

That message was raised for eight different conditions in `SaladLiveSession.dispatch`. Seven
are about state that really is unknown or unresolved (no rate, no estimate, `rate_unknown`,
`budget_fenced`, `escalation_pending`, `orphan`, `allocation_uncertain`). The eighth is plain
arithmetic, and it is the one that fired:

    accrued estimate + rate x (guardian deadline - now) > max_cost_cents

The guardian deadline is bounded by the lease's hard expiry. Since ADR 0206/0207 that is the
declared run plus the 1500 s provisioning allowance, here 2100 s. So the check charged
0.20 x 2065 / 36 = 11.5 cents against a 10-cent hold.

SaladCloud bills only while an instance is running: "No charges are incurred while your
container group is allocating or downloading" (SaladCloud billing documentation). The guardian
already works this way. Its reserve admission charges the running window (workload seconds plus
the upload grace, never longer than the route window) plus its admission gap, and accrual starts
at the first `running` read. For A4 that is 780 s, 4.33 cents, admitted. ADR 0244 sizes a
stage's hold on the same billed seconds. The live check was the only place that still charged
the provisioning time, so it refused holds that the guardian and the estimate both accept. At
0.20 USD/h every GPU stage of the round-3 main plan (600 s / 8 c, 1800 s / 15 c, 3600 s / 26 c)
would have been refused the same way.

## Decision

1. **One bound, called by both.** `salad_safety_service.admission_billed_bound_seconds(
   argv_binding, max_seconds, remaining, frames)` returns the running window
   (`running_window_seconds`: `max_seconds`, plus `RESERVED_UPLOAD_GRACE_SECONDS` for
   `workload_v1`, capped at `remaining`) plus `admission_gap_seconds(frames)`.
   `billed_bound_cents(rate, seconds)` turns seconds into exact cents. The guardian's `reserve`
   computes its `budget_insufficient` check with these two functions, and so does the live
   check. The values the guardian charged before are unchanged.
2. **The live check's inputs are the guardian's.** `max_seconds` comes from the guardian's own
   `SaladSafetyService._request_for` on the route's proposal; `remaining` is the guardian
   deadline minus now; `frames` is the `max_open_billable_frames` the guardian reports in the
   status the check already reads; the rate and the accrued estimate come from that status as
   before. The check runs after the reserve, so its `remaining` is never larger than the one the
   admission used: with nothing accrued it never refuses a hold the guardian just admitted.
3. **The provisioning allowance still bounds the deadline and the lease.** It caps the running
   window (`remaining`) and nothing else changes about the deadline, the lease or the guardian's
   stop at the route deadline. It is only no longer charged as billed time.
4. **Fail closed.** The whole remaining deadline is charged, exactly as before this ADR, when
   - the status shows a run already seen (`first_running_at` is not `None`): the guardian's own
     worst case for a frame that is accruing without a running cap is the route deadline
     (`_billed_remaining`);
   - the status names no valid frame count (not an `int` in 1..16);
   - the proposal does not yield the guardian's request.
5. **A cost shortfall has its own error.** It is refused before dispatch, as before, with
   `ExposureCapBelowBilledBound` (a `ValueError`): `exposure cap below billed bound: need N c,
   hold M c`, where N is the accrued estimate plus the billed bound, rounded up to a cent. The
   receipt's sanitized error carries the message and the closed detail
   `exposure_cap_below_billed_bound`. The seven other conditions still raise
   `unknown exposure blocks new work`, checked first.

## Consequences

- Smoke A4's shape passes: 600 s at 0.20 USD/h needs 4.33 cents (was 11.5) against 10.
- Main-round holds at the guardian's bound (need in cents; the old bound refused every row):

  | guardian frames | rate | 600 s / 8 c | 1800 s / 15 c | 3600 s / 26 c |
  |---|---|---|---|---|
  | 1 | 0.20 | 4.33 pass | 11.00 pass | 21.00 pass |
  | 1 | 0.22 | 4.77 pass | 12.10 pass | 23.10 pass |
  | 8 | 0.20 | 5.91 pass | 12.58 pass | 22.58 pass |
  | 8 | 0.22 | 6.50 pass | 13.84 pass | 24.84 pass |
  | 16 | 0.20 | 7.33 pass | 14.00 pass | 24.00 pass |
  | 16 | 0.22 | 8.07 refused | 15.40 refused | 26.40 refused |

  The last row is not a disagreement: with 16 open frames the guardian's admission gap is 600 s
  and its own reserve refuses those holds (`budget_insufficient`) at 0.22 USD/h. That is a
  question of the holds and the guardian's frame count, not of this check.
- The check is still an independent refusal for real overspend: a rate above what the hold
  covers over the billed bound, or an accrued estimate that leaves too little, is refused before
  any create is sent.
- Billed time past the bound is still stopped by the guardian (running cap, `_budget` fence);
  nothing here weakens that.
- Not done here: the live receipt's `financial` block is still empty when this refusal is
  raised, because it is filled later. The error detail now names the cause and both amounts.

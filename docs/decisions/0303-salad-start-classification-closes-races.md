# ADR 0303: Salad start-up failures get one retryable label

## Status

Accepted (control part). No schema change, no migration, no spec, plan or contract digest
change. Extends [ADR 0300](0300-salad-exit-before-custody.md) and
[ADR 0299](0299-salad-first-call-deadline.md), and the startup pool of
[ADR 0270](0270-startup-failures-share-a-bounded-pool-with-backoff.md). The automatic requeue of a
lost availability-check or prepare step was deferred here and shipped, opt-in, as
[ADR 0308](0308-salad-first-step-requeue.md).

## Context

ADR 0300 gives an exit 1 before any custody work the retryable class
`infra_salad_exit_before_custody` when the guardian first records the exit or Salad's new
instance id. A third order exists: control's own fence lands first, and the guardian's first stop
cause reads `control_cancel`. That attempt was filed as the permanent
`salad_container_exited_nonzero`. Whether the same failure was retried came down to a race, and
on 2026-12-13 a lost availability-check or prepare step failed whole campaigns this way.

Separately, the guardian stops a group on `cost_cap` when accrued cost plus a full remaining run
would pass the hold. Accrual starts at the first running sighting, so a slow start on a placed
machine can reach that stop before the container makes its first custody call. That attempt was
filed `salad_not_passed`, a permanent class. Other closed attempts with nothing run (a control
fence, a route limit after a long start) also ended in a permanent class, although the stage's
code cannot run before its first custody call.

## Decision

All three rules read only the guardian's own records: the executor's recorded final and the live
receipt's `custody_work_begun`, `outputs`, `output_bytes` and exit keys (the guardian's status).
Container log text never selects any of them.

1. **Control's fence first (M2).** `_exit_before_custody` also accepts the first stop cause
   `control_cancel`, but only when the closed events record names exactly one machine (zero or
   unknown machines keep today's class). Every other ADR 0300 condition is unchanged: first
   non-zero exit code 1, later codes only 1 or 143, a closed frame, `custody_work_begun` exactly
   `false`, no kept output and no `entry`/`entry_timeout` status line. The ADR 0300 precedence
   (the ADR 0227 and ADR 0293 guardian-side rules first) is unchanged.
2. **A budget stop before any custody work (M9).** When the guardian's first stop cause
   (`stop_cause`, else `reason`) is `cost_cap` and `guardian_nothing_after_claim` holds (see 3),
   control files `infra_salad_provisioning_overrun` (retried within `retry.infra_retries`). It is
   checked after every exit rule and the ADR 0299 `start_silent` rule. Settlement is unchanged:
   the accrued-estimate settlement still reads only the guardian's narrow route-deadline record,
   which a budget stop does not carry, so the attempt settles as it did before.
3. **Nothing ran after the claim is never permanent (M3 part 1).** New predicate
   `campaign_infra_retry.guardian_nothing_after_claim`: the frame is `stopped` or `reconciled`;
   `receipt_nothing_ran` (custody positively not begun, no output, no recorded exit); the final
   records no `workload_exit_code`, no `output_retained`, no container log (read only after an
   exit), no `retained_before_move`, no `start_failure`, and no events read that shows a non-zero
   exit or `instance_exited`; and the first stop cause is not `workload_failed:*`. A malformed
   events record or any unknown is false. So is a missing events record, or one whose read
   could not be made or hit the log quota (`unavailable`, `log_quota_exhausted`): the guardian
   makes its one post-stop events read for every stop other than a retained output, so no
   answered read means an exit (say exit 2, with no exit key in the receipt) may have happened
   unseen. Such an attempt keeps today's permanent class (fail closed); only an answered read
   (`read` or `empty`) counts as "no exit". When it holds, the two permanent fall-throughs
   (`route_deadline_reached` and `salad_not_passed`) become the new class
   `infra_salad_startup_no_work`. Every narrower class above them keeps its rule and its order.
   The class is infrastructure, joins `STARTUP_POOL_CLASSES` (so it spends the stage's startup
   pool, never `retry.infra_retries`) and, like ADR 0300's class, always waits the 1/3/10-minute
   startup backoff (`STARTUP_BACKOFF_CLASSES`). A spent pool fails the stage as
   `infra_salad_startup_no_work_exhausted`. Because ADR 0308's first-step requeue
   (`campaign_first_step_requeue.eligible_class`) reads `STARTUP_POOL_CLASSES`, that spent pool
   becomes requeueable when an operator turns the requeue on
   (`salad_first_step_requeue_minutes`); with it off (the default) the stage fails as above.

The budget stop of rule 2 is deliberately **not** the new start-up class: the owner decided it
stays `infra_salad_provisioning_overrun` and spends `retry.infra_retries`, like every other
provisioning overrun, never the startup pool. This holds whether or not the guardian also wrote a
route-deadline record: a narrow one (ADR 0206) decides first and keeps its accrued-estimate
settlement; otherwise rule 2 applies.

## Safety

- No pool size, money cap, hold or guardian stop rule changes. Each retry is a fresh attempt
  with its own grant, hold, receipt and settlement, inside the existing startup pool or
  `infra_retries` bound.
- Settlement of every class is unchanged; no output of a failed attempt is accepted.
- A workload that exits on purpose before its first custody call, or is stopped while silent,
  gets the same bounded fresh attempts a pre-custody move already gets, and no output.
- An attempt stopped on `total_cap` with nothing run now spends the startup pool instead of
  failing at once; its retry is still admitted against the same caps.
- A `route_deadline_reached` run with nothing run may have billed a full route window, and each
  startup-pool retry may bill it again, up to `retry.startup_pool` times. That is a real cost
  increase over failing at once, accepted here: it stays inside the `hold_attempts` ceiling
  that the approval already bounds.

## Deferred, since shipped

- M3 part 2: requeue a lost availability-check or prepare step after the startup backoff. It
  adds held attempts per stage and needed a spend sign-off. Shipped as
  [ADR 0308](0308-salad-first-step-requeue.md), off by default; it covers
  `infra_salad_startup_no_work` through `STARTUP_POOL_CLASSES` (see rule 3).

## Deploy

Control restart only. No guardian or executor change, no migration, no image.

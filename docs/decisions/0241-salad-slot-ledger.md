# 0241 — One Salad slot ledger across every width limit; the lease starts at executor admission

## Status

Accepted. Amends the ADR 0208 addendum (route width admission), ADR 0191 (concurrent frames)
and ADR 0214 (the startup width check). Builds on ADR 0233 (a reconciled grant never holds a
slot). No migration.

## Context

Five limits bounded how many Salad routes run at once, and each counted something different:

1. control's `salad_max_concurrent_routes`, from attempt rows plus unknown holders, checked once
   before the grant;
2. the executor's `max_concurrent_paid_routes` (default 1), from its own route threads;
3. the guardian's `max_open_billable_frames`, from open frames, which outlive routes;
4. the project's `max_concurrency`, over unresolved grants;
5. the campaign's `max_concurrent_stages`.

Only the deploy-time startup check compared them. At run time control issued grants up to its
own width, and the executor leased every attempt it was listed. A lease's hard expiry is fixed
at issue and signed into the runtime package, so an attempt that then waited for an executor or
guardian slot spent its own run window. Past `PRE_ROUTE_WAIT_TOLERANCE_SECONDS` (600 s) it was
requeued at 0 as `lease_window_short_before_route`, spending an attempt number, and after two
identical repeats it became `t1_salad_unclaimed`, a scientific retry. The executor's reasons for
holding a route back were local log lines; control never saw them.

## Decision

1. **One ledger.** Control derives a `salad_slots` view per Salad provider instance
   (`campaign_salad_slots.ledger`). Each held slot names its reason: a live route, an unknown
   attempt whose grant is not reconciled, or a guardian frame still open with no live attempt
   (control's own latest guardian read says `open` for the attempt's frame while the attempt is
   final, its frame ended or its grant is reconciled). An executor-fenced reason is not shown:
   control keeps no readable fence state. The view also carries every limit: control width, the
   executor's reported limit and counts, the guardian's frame limit and open count, and project
   concurrency (unresolved grants). `free_slots` is the minimum room over the known limits. It is served at
   `GET /projects/{project_id}/salad-slots`. Width is shared across tenants, so every holder
   counts, but the route names attempt ids, campaign ids, stage keys and phases only for
   holders whose campaign is in the requested project and the reader's org and that the reader
   may read. Every other holder appears only as a count per reason (`held_elsewhere`).
2. **The executor reports its capacity.** Its worker heartbeat carries an optional
   `salad_route_capacity`: its limit, routes in flight, lease-holding routes not yet executing,
   the guardian's open frames and frame limit with the time that reading was taken
   (`guardian_sampled_at`), and `lease_at_admission`. The executor re-samples the guardian on
   every capacity heartbeat while it has a route to read through. With none, it drops a sample
   older than 60 s (the figures go out as none) and never resends an old reading as current.
   The heartbeat event records it as it records the host memory figures.
3. **Grant issue respects every limit at run time.** A Salad grant is issued only when the
   ledger has room. A stage that waits records `campaign.stage_waiting_slot` naming the binding
   limit (`control_width`, `executor_route_limit`, `guardian_frame_limit`) and when the wait
   began, with counts per reason of the held slots only (no holder ids; the event is readable by
   anyone who can read the campaign). The stage tries again on every pass, and the wait ends
   when the ledger shows room. Guardian figures bound a grant only while their sample is fresh;
   present-but-stale figures defer with `guardian_capacity_stale` until the executor re-samples
   or drops them, and absent figures impose no bound (the guardian still enforces its own limit
   when a route reserves).
   Fail closed: an executor that has reported before but whose report is older than
   `CAPACITY_STALE_SECONDS` (300 s) defers with `executor_capacity_stale`. It never assumes
   room. An executor that has never reported (an older executor) keeps today's rule: control
   width only.
4. **The lease starts when the executor admits the route.** The executor takes a new lease only
   when it would admit the route now: its lease-holding, unfinished routes are below
   `max_concurrent_paid_routes`, and a known guardian frame limit has room. Otherwise it defers:
   no lease, nothing packaged, nothing spent. So time spent queueing no longer counts against a
   lease's hard expiry. One route with nothing else in flight is always admitted, as before.
   The route-level checks at launch (`_admit`, the lease window, guardian room) are unchanged,
   and so are fencing, epochs and every lease bound.
5. **Deferrals reach control.** The executor reports each deferral once per reason
   (`record_salad_deferral`): the attempt's `waiting_reason` becomes
   `executor_deferred:<reason>`, with one `campaign.salad_route_deferred` event. Reason keys are
   stable (`executor_route_limit`, `guardian_frame_limit`, `lease_window_short`, ...); the
   figures go in the event's `detail`, so a changing number never makes a new reason. A requeue
   before the route (`campaign.salad_requeued_before_route`) carries that `deferral_reason`.
6. **A lapse is never a scientific retry.** A requeue for a lapsed lease, a short lease window or
   an unavailable worker stays `not_started` however often it repeats. The attempt-number cap
   ends it (`not_started_exhausted`), never `t1_salad_unclaimed`. Other unclaimed repeats keep
   the ADR 0046 bound.
7. **Mismatch and configuration.**
   - A fresh executor report whose in-flight count exceeds control's executing attempts, or a
     guardian open-frame count above the ledger's held count, raises the stuck finding
     `salad_slot_mismatch`.
   - `serve` refuses to start (configuration refused) when the fresh reports of a Salad
     provider's executors sum to a width below the control width, with the finding
     `salad_executor_width_below_control`. Only fresh reports count, so an executor's old report
     never blocks the restart it is waiting for. The deploy-check width comparison
     (`startup_checks.width_finding`) names the same finding. Deploy-check has no registered
     provider to build the ledger from, so the ledger itself is read from the route.

Money is unchanged. Holds, caps and settlement are untouched. A deferral spends nothing, and a
wait never frees a slot without proof.

## Consequences

- With control width 4 and executor width 2, two routes lease and run while two grants wait in
  control or, unleased, in `awaiting_lease`. None of them burns its window.
- A restart that delays admission no longer lapses leases of routes the executor had not yet
  taken.
- A review wait still counts against a lease taken before it. The 600 s tolerance and the
  requeue still apply there.
- **Rolling an executor back.** If an executor that has reported capacity is rolled back to a
  version that does not report, its last report goes stale, and its grants wait on
  `executor_capacity_stale` until it is upgraded again. That is the fail-closed reading of a
  silent limit; the exit is the upgrade, not a timeout. Roll back control together with the
  executor (an older control has no ledger), or upgrade the executor again.
- **Query cost.** Each Salad grant check reads the latest capacity heartbeat for its worker from
  the events table. That cost has not been measured, including for an executor that never
  reports capacity, where the lookup finds nothing.

## Addendum: a receiptless end and an executor queue wait do not use up stages

Seen in concurrent mode with several multi-hour routes in flight. One live check that ended
without a receipt made the executor hold every other admission (`draining_after_no_receipt`)
until all of its in-flight routes ended, hours later. The held attempts sat in `route_started`
with nothing sent, control released them for a short lease window (`not_started`), and five such
releases ended stages `not_started_exhausted` without a single provider call.

- **Executor (part A).** The receiptless-end hold is scoped to the attempts that ended without a
  receipt. It is released when the guardian's stopped or reconciled final is reported for them,
  or when control stops listing an attempt whose no-receipt report was delivered. Other routes
  are admitted under the ordinary route and guardian limits.
- **Control (part B).** A `not_started` release whose recorded executor deferral is a capacity
  wait (`draining_after_no_receipt`, `executor_route_limit`, `guardian_frame_limit`,
  `guardian_limit_unknown`) is a queue wait. Its detail starts with `(queue_wait)`. Unreadable
  or other deferrals (`lease_unreadable`, `guardian_capacity_unreadable`, `lease_window_short`,
  none) are not queue waits. After a queue-wait release, the stage does not place its next
  attempt while the worker's latest capacity report is fresh, readable and full (in flight plus
  leased pending at its width). One `campaign.salad_queue_wait_hold` event is written per wait.
  The hold lasts at most `QUEUE_WAIT_HOLD_MAX_SECONDS` (4 h) from the release. A stale, missing
  or unreadable report never holds, so the old behavior applies.
- **Why not a sixth attempt.** The attempt number is in the schema
  (`CHECK(attempt BETWEEN 1 AND 5)`, `attempts_used BETWEEN 0 AND 5`). It is also part of step
  idempotency keys, so an attempt row cannot be reused. Letting queue waits not count would need
  a migration. Instead, the next attempt number is spent only when the executor has room.
  `MAX_ATTEMPT_NUMBERS` and every count are unchanged: a queue-wait release still uses an
  attempt number, and five releases still end the stage `not_started_exhausted`. Failure
  classes, the money and the scientific, infrastructure and repeat bounds are unchanged.

## Amendment 2026-12-22: which deferral a release reads

- A short-window deferral (`lease_window_short`) never replaces a recorded queue wait: the window
  is short because the attempt waited, so the release keeps its `(queue_wait)` cause.
- A queue wait on the guardian's frame limit holds the stage's next attempt the same way as one on
  the executor's own route limit, within the same `QUEUE_WAIT_HOLD_MAX_SECONDS`.

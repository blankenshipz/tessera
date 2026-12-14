# ADR 0300: An exit before custody is one startup failure

## Status

Accepted (control part); amended by
[ADR 0315](0315-salad-start-up-and-custody-channel-failures-retryable.md) (below). No schema change, no migration, no spec, plan or contract digest
change. Extends [ADR 0179](0179-precustody-reallocation-retry.md) and
[ADR 0270](0270-startup-failures-share-a-bounded-pool-with-backoff.md) (one
startup pool). The guardian read-failure mark and the runtime identity-token retry from the same
brief are deferred (see "Deferred").

## Context

On 2026-12-12 stage a-6034112d (campaign a, seed 0, try 1) lost seven attempts to one failure:
the GPU runtime exited 1 with `{"reason":"custody"}` seconds after its first start, before any
custody call. Salad restarts an exited container, which changes the instance id. The guardian
records whichever it notices first:

- the new instance id: stop cause `allocation_changed`, and control filed
  `infra_salad_reallocated` (ADR 0224: custody never began on a moved frame). This spent one of
  the stage's two `infra_retries` each time. Six attempts went this way, and that drain later
  left a/s0 #2 with no infra retry;
- the exit: stop cause `container_exited_nonzero`, and control filed the permanent
  `salad_container_exited_nonzero`. One attempt went this way, and only that one counted.

Every record showed one machine, so the "move" was a restart. The label came from a race.

## Decision

1. New class `infra_salad_exit_before_custody`, decided in the Salad provider's exit rules
   (`campaign_provider_salad._exit_before_custody`). It applies only when all of these come from
   the guardian's own records (the executor's recorded final and the live receipt's
   `custody_work_begun`, which is the guardian's status):
   - the closed events record was `read`, names at most one machine, and its first non-zero
     exit code is 1 with every later non-zero code 1 or 143;
   - the guardian's first stop cause (`stop_cause`, else `reason`) is `allocation_changed` or
     `container_exited_nonzero`, and the frame is `stopped` or `reconciled`;
   - `custody_work_begun` is exactly `false`: nothing begun, no input served, no output
     requested or written;
   - no output was kept: no `retained_before_move`, no receipt `outputs`, `output_bytes` 0 or
     absent;
   - no runtime status line names `entry`/`entry_timeout`. The tail is untrusted and only
     narrows: it can keep today's class, never select the new one.
   It is checked after the ADR 0227 rules (a safety-plane stop first, or the guardian's own
   failed provider read) and before the ADR 0224/0264 move rule. Two or more machines keep
   `infra_salad_reallocated`. Unknown or contradicted facts keep today's class.

   Precedence with ADR 0293 (batch 1212 merge note): a frame the guardian recorded answering
   its own begin-once/retain call late (`infra_salad_guardian_late`) can also show
   `custody_work_begun: false`, for example a begin it refused on a stale heartbeat. The
   guardian-late rule then wins, as the two ADR 0227 rules do. The guardian's own record of
   being late is a more specific cause than "the container exited before custody". The
   custody lane's order then applies unchanged: the move rule first (`infra_salad_reallocated`
   when the guardian saw the move first), else `infra_salad_guardian_late`. Either way the
   attempt spends `retry.infra_retries`, not the startup pool. Without a late record inside
   the ADR 0293 window, every ADR 0300 case is unchanged. A first-call-deadline stop (`infra_salad_start_silent`,
   ADR 0299) never overlaps: it needs no recorded exit, and every exit rule runs before it.
2. The class is infrastructure (`is_infra_class`), but it counts against the stage's startup
   pool like `provider_reallocated_before_custody` (`STARTUP_POOL_CLASSES`, read by
   `reallocation_attempts` and `startup_used`). It is excluded from `infra_attempts`, so it
   never spends `retry.infra_retries` and emits no `campaign.stage_infra_retry` event. The
   next attempt always waits the 1/3/10-minute startup backoff. This class is new, so no
   approved immediate retry exists to keep. With the pool spent, the stage fails as
   `infra_salad_exit_before_custody_exhausted`. A stored spec with a pool of 0 makes no retry.

## Safety

- Bound: at most `max_reallocation_retries + startup_retries` fresh attempts per stage, as
  before. Each one is inside `hold_attempts` and has its own grant, hold, receipt and
  settlement. No money cap, hold or guardian stop rule changes.
- Cost accounting: retries for this class moved from `retry.infra_retries`, which the
  experiment ceiling counts in `worst_case_attempts`, to `max_reallocation_retries`, which is
  counted only in `hold_attempts` (ADR 0179). This matches the lane brief and ADR 0179's
  treatment of a pre-custody move: the attempts stay bounded and held, but the experiment
  ceiling no longer includes them.
- A workload that exits 1 early on purpose gets the same bounded fresh attempts a
  pre-custody move already gets. It gets no output: nothing was written, and nothing from the
  failed attempt is accepted.
- Settlement is unchanged: the bounded hold on a clean final, or the recorded charge.
- An exit after custody began is untouched. So are the custody lane's keyed begin/retain retry,
  late record and `infra_salad_guardian_late`.

## Deferred

- Guardian: extend the `workload_read_failures` mark from the input path to every bound
  workload path, and to a rate read that fails inside begin-once, so that the ADR 0227
  `infra_salad_provider_read_failed` rule covers a begin the guardian refused on its own failed
  read. That rule also needs the runtime's `custody` reason added to its accepted status lines.
- Runtime (next image): retry the identity token fetch up to 3 times, 1 s and 3 s apart,
  inside the existing custody limit.

## Deploy

Control restart only. No guardian or executor change, no migration, no image.

## Amendment (ADR 0315, 2026-12-14)

- **The race is closed for `identity_timeout`.** A runtime that printed `failed / custody /
  identity_timeout` before any custody work is `infra_salad_exit_before_custody` (same start-up
  pool, backoff and settlement) whether its exit, Salad's restart (`allocation_changed`) or
  control's lease fence (`control_cancel`) reached the guardian first, and whether or not the
  events read answered. It still needs the guardian's `custody_work_begun: false`, no output and
  no entry line; two or more machines stay `infra_salad_reallocated`, and the ADR 0227 and
  ADR 0293 rules still win.
- This is the one place where the untrusted status line selects a class rather than only
  narrowing, and only next to the guardian's positive "no custody work" (the identity fetch comes
  before every custody call). Decision 1's other conditions are unchanged for every other exit.
- Deferred item 1 (count every bound workload path) is done for output-plan and output-chunk
  calls (ADR 0315 decision 5); the claim, the failure report and a rate read inside begin-once
  are still not counted. Deferred item 2 was done by ADR 0306 in the runtime source and waits for
  an image; ADR 0315 found no server-side cause for the identity timeout and added guardian-side
  timing of the first authenticated call.

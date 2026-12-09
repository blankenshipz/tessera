# ADR 0279: Several stages of one campaign at once (`max_parallel_stages`)

## Status

Accepted. No schema change and no migration. Opt-in through a campaign spec value; a spec that
leaves it out keeps its digest and runs exactly as before. Amends
[ADR 0208](0208-route-width-admission-and-sibling-stop.md) (which sibling exposure blocks a new
hold) and [ADR 0061](0061-campaign-pause-concurrency-stage-cancel.md) (the steering concurrency limit stays and still
binds). Related: [ADR 0038](0038-campaign-specs-and-platform-campaign-runner.md) (fail-fast stop),
[ADR 0234](0234-stage-failure-isolation.md) (`on_stage_failure`),
[ADR 0275](0275-salad-machine-size-and-route-width.md) (route width and spend guardrails).

## Context

The runner already walks every stage of a campaign each pass and reserves any stage whose
inputs have succeeded. On Salad, though, stages of one campaign ran one at a time: the Salad
driver's `exposure_open` reports open exposure for every attempt from `leased` to `unknown`,
and any open exposure blocks every new positive hold of the campaign. Only a 0 cent free retry
(ADR 0208 M2) looked at the narrower `unresolved_exposure_open`. Each stage also pays several
minutes of Salad provisioning, so a campaign of twenty independent fine-tune stages took hours
of wall-clock even when the route width and the money allowed more at once.

## Decision

1. **Spec option.** Spec versions 1 and 2 accept `max_parallel_stages`, an integer from 1 to 64
   (the steering limit's and the route width's maximum). Left out, it is not serialized, so
   every existing digest is unchanged, and the runner reads it as 1. Set, it is part of the
   digest, so the approver approves the width. 1 behaves exactly as absent.

2. **Bound.** Above 1, a stage is reserved only while fewer than `max_parallel_stages` other
   stages of the campaign hold an unfinished attempt, counted like the steering limit
   (`ACTIVE_ATTEMPT` plus `unknown`, since an unknown attempt may still run). The steering
   limit (lower-only, ADR 0061) is checked first and, when lower, binds. A wait writes
   `campaign.stage_waiting_parallel` once per stage and limit, not per pass.

3. **Exposure.** Above 1, a new positive hold asks the provider for `unresolved_exposure_open`
   (as a free retry does): a sibling merely `leased` .. `executing` inside its own hold no
   longer blocks it; `outcome_recorded`, `awaiting_charge` and `unknown` still do. A provider
   without the narrow probe keeps the whole gate (fail closed), so other providers are
   unchanged. The dropped-provider check, the experiment's unknown-exposure check and ADR
   0234's unknown-attempt waits are unchanged.

4. **Money.** Every attempt still reserves its own hold inside `held_cents` and settles on its
   own; the campaign cap check (`held + settled + hold <= cap`) runs in the reservation's own
   transaction and so covers every in-flight hold together. Above 1, when the cap would be
   exceeded and other attempts of the campaign still hold money (and no unknown attempt is
   involved, which keeps its ADR 0234 wait), the reservation waits with
   `campaign.reservation_waiting` reason `sibling_holds_fill_cap` instead of being refused: a
   sibling settles at or below its hold and may make room. Nothing is ever reserved past the
   cap. When nothing else is held, the same `refused_budget` and `budget_refused:<stage>` stop
   as before is recorded. The program's monthly ceiling (ADR 0275) already counts a running
   campaign's whole cap at admission, so parallel holds cannot pass it.

5. **Failure.** Unchanged rules, now visible with siblings in flight. An infrastructure failure
   retries within its stage's `retry` bounds (ADR 0058, ADR 0208 M3). Under the fail-fast stop
   (spec version 1, or `on_stage_failure: stop`), a permanent failure sets the stop reason: no
   new stage is dispatched, pending stages are skipped, and siblings already executing keep
   their grants and leases, finish and settle (ADR 0038). A route queued but never launched is
   released at 0 (ADR 0208 M3). Under `continue` (the version 2 default), only the failed
   stage's dependants are held (ADR 0234) and independent stages go on; that is the spec
   author's explicit choice and this ADR does not override it.

6. **Order.** Stage dependencies are only stage inputs, and a stage runs only once every input
   stage succeeded. A chain where each segment needs the previous checkpoint stays serial, and
   a stage that reads other stages' measurements waits for all of them.

7. **Executor.** No change. The Salad executor keys every route by attempt (in-flight set,
   fences, refusals, step breaker, adoption markers), so routes of one campaign are as
   independent as routes of different campaigns: each has its own lease and heartbeat, one
   route's failure does not touch another, and a restarted executor adopts or cleanly fails
   each live child on its own (ADR 0242). Its route limit, the guardian's open-frame limit and
   control's `salad_max_concurrent_routes` slots (ADR 0208, ADR 0275) still bound all
   campaigns together.

8. **Shared input release (amendment).** Stages that share one input snapshot and one worker
   principal share its one active release, as before. With a deadline shorter than the grant
   lifetime plus 120 s, the approval caps every release, so a sibling's fresh release used to
   look too short and the next stage revoked it ([ADR 0038](0038-campaign-specs-and-platform-campaign-runner.md)
   `revoke_release` of a release the campaign created): the first stage's grant was then
   refused (`step_refused`, nothing spent), or, with a grant already issued, the worker's grant
   calls were. Now, amending ADR 0038's release reuse and
   [ADR 0048](0048-grant-lifetime-and-slot-release.md)'s renewal:
   - A stage reuses the campaign's active release when it ends no earlier than the grant
     needs **or** than a new release could (`RELEASE_MAX_SECONDS`, the approval and the
     approver's and worker's credentials cap both), with the same class and digest.
   - It never revokes a release that another unfinished attempt of the campaign not yet
     granted, or an active or `cancel_requested` grant, still holds (a sibling whose grant has
     ended no longer needs it): it waits
     (`campaign.stage_waiting_release`, once per stage) and replaces the release on a later
     pass once it is free. A release held by another campaign is refused as before.
   - The ADR 0048 renewal still waits while a live grant uses the release. It never revokes a
     release a sibling not yet granted holds, and never waits for it (two such siblings would
     wait on each other): the grant is issued within the release when it still holds
     `max_duration_seconds` plus the settle margin, otherwise the attempt and stage fail
     closed with `deadline_too_short` before any grant, so a grant is never cut short.
   - "A new release would end no later" is compared in whole seconds, as a release's
     `expires_at` is recorded, so a release made under the same caps is no longer renewed for
     nothing. A single stage under a short deadline therefore no longer records the pointless
     `revoke_release` / `release_snapshot` pair in slot 2; with long deadlines nothing changes.
   No spec, digest or schema change.

## Consequences

- A campaign of independent fine-tune stages with `max_parallel_stages: 8` on a width-8
  executor runs eight stages at a time, each with its own hold, grant, lease, receipt and
  settlement.
- Two operator settings must also allow it, or stages wait for them as before: the project's
  execution limits (`max_concurrency` and `monetary_limit_cents`, which hold back grants with
  `campaign.stage_waiting_limits`) and the Salad route width. On the single-provider path a
  stage waiting for a route slot already holds its money (ADR 0208), so a spec width far above
  the route width only ties up cap.
- Per-poll control-database writes do not grow per stage: every new wait is a once-per-wait
  event, and the route-poll fixes (ADR 0273, ADR 0274) apply per route.
- A guardian-estimated overrun still blocks the whole campaign; siblings already
  running are kept alive by the executor but no new stage starts until a person acts.

## Not done

- No automatic choice of width: the spec author sets it, and approval binds it.
- The executor's stage watcher still follows one route at a time; other routes run unwatched
  by it (their leases, guardian and receipts are unaffected).
- A `continue` campaign does not stop new dispatch after a permanent failure (see 5).
- The waiting stage order inside one campaign is the topological order of each pass, not FIFO.

## Tests

`tests/test_parallel_stages.py` (spec option and digests, default unchanged, dispatch beside a
running sibling with its own hold, grant and lease, the bound, the steering limit, unresolved
cost still blocking, waiting rather than refusing while sibling holds fill the cap, refusing
when none is left, failure stopping new dispatch while a sibling finishes and settles, a
restarted control runner carrying on with both stages) and
`tests/test_parallel_stage_executor.py` (two stages of one campaign launching, failing and being
re-adopted independently in the executor). The shared-release amendment (8) is covered by
`test_parallel_stages_sharing_a_snapshot_under_a_short_deadline_share_one_release` and
`test_a_sibling_never_revokes_a_release_a_live_grant_holds` and
`test_a_shared_release_too_short_to_renew_never_yields_a_grant_cut_short` in
`tests/test_parallel_stages.py`.

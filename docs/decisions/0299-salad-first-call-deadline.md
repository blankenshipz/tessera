# ADR 0299: An assigned Salad container that never calls in is stopped and retried

## Status

Accepted. Guardian `assignments.instance_seen_at` column added in place; one optional guardian
configuration key (`first_call_deadline_seconds`); additive guardian status key and guardian
final key (`start_silent`, stored only when present, so existing final digests hold); new
failure class `infra_salad_start_silent`. No control schema change, no control migration, no
image change. Narrows the classification of ADR 0206's provisioning overrun for
classification only.

## Context

On 2026-12-12 four Salad attempts (routes 2f85d905, 756f3830, a9516ab4, 442522b5) were created,
bound, given their input and started, and then the container never made a single custody call.
The guardian held each until the stage's run limit (32 or 62 minutes) and stopped it with the
cause `deadline`. The guardian's allocation and provisioning bounds do not cut a group once a
machine was assigned, and control's `infra_salad_provisioning_overrun` needed the route window
itself to fire with at most 60 s seen running. All four fell through to `salad_not_passed` and
failed their stage, although the runtime cannot run a stage's code before its first custody
call (`runtime.py`). The slowest successful start that day made its first custody call 8 min 8 s
after start.

## Decision

1. **Guardian first-call deadline.** `SaladGuardian(first_call_seconds=...)` (integer 300..3600;
   None, a direct embedding's default, is off). The safety service passes
   `first_call_deadline_seconds` (default 900; JSON null turns it off; validated by the one
   shared validator, so `--check-config` agrees). It counts from `instance_seen_at`, the first
   exact, fresh read that showed a machine assigned (an allocation, an instance count above
   zero, or a first-running instant). A row that shows an assignment but has no instant (latched
   by an older build, or a resume under ADR 0242) gets the clock of its next tick: later, never
   earlier.
2. When it passes and `custody_work_started(operation)` is positively False (no begin-once, no
   input served or requested, no output requested or written), the guardian stops the group
   through the existing stop path with the first stop cause `start_silent` and records
   `{elapsed_seconds, deadline_seconds, instance_seen, first_running}`. An adapter that cannot
   say, or raises, never fires it. It is checked only when no other stop decision was taken.
3. The executor projects the record into the guardian final only for a `start_silent` stop.
4. Control classifies `infra_salad_start_silent` (in `PLACEMENT_RETRY_CLASSES`, retried within
   `retry.infra_retries`; with none left the attempt fails under the same class) when the final
   carries the closed record with no route-deadline, allocation-timeout, start-failure,
   container-log or retained-output record, and the live receipt positively says
   `custody_work_begun: false`, carries no outputs or output bytes, and has no
   `guardian_container_exit` key (where a Salad receipt records a non-zero exit, from
   `salad_exit_watch.container_exit_receipt`; any value under that key, even a malformed one,
   is treated as a run) and no `exit_code` or `workload_exit_code`. Recorded exit events (the
   start-events exit rules) are checked first and keep their class. It settles as any failed
   attempt (the bounded hold or a recorded charge), never at an accrued estimate.
5. **Today's shape.** A `deadline` stop whose `route_deadline` record has `custody_work_begun`
   positively False is classified `infra_salad_provisioning_overrun` whatever its `limit` and
   `running_seconds` say, under the same receipt conditions and with no container log. This is
   classification only: settlement still reads the narrow `provisioning_overrun` predicate
   (route limit, at most 60 s running), so a long cut settles at the hold, as before.

## Fail-closed and money

The guardian change only adds an earlier stop; it never extends a run or lifts a limit. Every
condition is a positive record: unknown custody (guardian or receipt), an output, an exit code
or a begun claim keeps the earlier class. Each retry is a new attempt with its own grant and
hold within the approved `hold_attempts`. No settlement basis changes.

## Deploy

Restart the control service first, then the executor, then the guardian last. The guardian
restart adds the column in place. The configuration key is optional. No image rebuild.

The order matters for mixed versions. Control's `_GuardianFinal` rejects unknown keys, so a new
executor's final carrying `start_silent` would fail validation in an old control: control must
restart before the executor. An old executor drops the guardian's `start_silent` record
harmlessly, so the guardian restarts last and
no `start_silent` stop exists before both control and executor can read it.

This is the batch 1212 order for ADRs 0298 and 0299. The same order control → executor →
guardian is safe for ADR 0298 (provider-read gate) too: (a) a new executor with an old control
would file a `provider_unreadable` deferral lease lapse as not a queue wait, so control must
restart before the executor; and (b) an old executor ignores the guardian's new
`provider_reads` block, so the guardian may restart last.

**The guardian restart switches the deadline on.** With no configuration change, restarting the
guardian turns on the 900 s first-call default, including for frames already assigned when it
restarts: a frame with an assignment but no recorded instant gets its clock at its first tick
after the restart, so it can be cut at restart + 900 s if it still has not called in (and is then
retried at the hold, inside the caps). Frames that have called in are never touched. To keep
today's behaviour while a round is running, set `"first_call_deadline_seconds": null` in the
guardian configuration before the restart, and remove it (or set a value) after the running
round ends.

**Garage, batch 1212.** The code default stays 900 s, and an unset key gets it. Garage's guardian
configuration ships with `"first_call_deadline_seconds": null` while round 3 runs. This is the
operator's decision, made for the user's side. With null the guardian keeps today's
behaviour: no first-call stop, and frames run to the route limit. After round 3 ends, switch
garage's key to 900, or remove it to get the default.

## Not included

- A startup backoff specific to this class: retries use the existing placement-retry path.
- The submit tool's excused-loss lists (sealed experiment tooling) are not changed; whether
  today's losses count is a separate decision.

## Amendment (ADR 0315, 2026-12-14)

The first-call deadline is unchanged: the guardian uses the configured
`first_call_deadline_seconds` (a per-frame clamp to the run limit, briefly in v0.148.0, was
withdrawn because the deadline counts from assignment and the run limit from first running).
A `deadline` stop with no custody call ever is also classed as the retryable
`infra_salad_provisioning_overrun` when the guardian's route-limit record lacks `custody_work_begun` but the live
receipt's guardian status says `false` and every other fact is positive. See
[ADR 0315](0315-salad-start-up-and-custody-channel-failures-retryable.md) decision 3.

# ADR 0264: A non-zero exit on a moved allocation whose log tail could not be read is retried as infrastructure

## Status

Accepted. No schema change and no migration. Amends
[ADR 0224](0224-reallocated-runtime-exit-retryable.md) items 2 and 3. Leaves
[ADR 0227](0227-provider-read-failure-runtime-exit-retryable.md) as it is: a readable tail is
classified exactly as before. No fence, lease, custody, budget cap, retry bound, settlement
rule or verdict of a real completion changes. An attempt that is newly classified
`infra_salad_reallocated` settles by the existing provider-moved rule (ADR 0224 item 1: the
guardian's estimate rounded up, within the hold, provisional) instead of the whole hold.

## Context

Two live GPU attempts on 4 and 5 December failed in the same way. In both, the provider's
system events were `instance_allocated, image_pull, instance_exited, other` with exit codes
`[1]`. The container exited 1 after the guardian refused its custody calls on an allocation
that had moved or become uncertain.

- In the second attempt, the guardian recorded its own move and could read the log tail. The
  runtime's status line named `custody`, so ADR 0224 classified it as
  `infra_salad_reallocated` (signal `runtime_exit`).
- In the first attempt, the exit watch stopped the frame (`container_exited_nonzero`,
  stop-only recovery) rather than an allocation change. Its system-events read saw **two
  machines**, custody had begun, and the guardian's one log read failed (`read_failed`). ADR
  0224 item 3 kept "no status line, custody begun" permanent, so the attempt became
  `salad_container_exited_nonzero` / `failed_permanent`. The only reason was that the tail
  could not be read.

The owner's standing rule is that a crash counts as infrastructure, not as a result. A
permanent class here spends the attempt and can end a stage with what looks like a scientific
failure, even though nothing positively names the stage's own code.

## Decision

1. **Move evidence.** `_move_evidence` reads only the guardian's recorded final (never the
   live receipt's words, never exit codes). It returns the first closed token (`MOVE_EVIDENCE`)
   that holds:
   - `move_record`: ADR 0224's record (`allocation_uncertain` with reason
     `allocation_changed`, or the provider-confirmed reconcile);
   - `machines`: the guardian's closed system-events read (`outcome` `read`) saw two or more
     distinct machines. Salad moved the allocation at least once;
   - `allocation_changed`: the guardian's recorded stop reason is the allocation change.

   The projected final the executor records carries the reason, not the guardian's first stop
   cause, so the stop cause is not read. `allocation_uncertain` alone is not evidence: the
   executor's projection defaults a missing flag to True to mark an unclean final, which says
   nothing about a move. The guardian's stop-only refusal of custody calls is not used as
   evidence either: every frame the exit watch stops is in stop-only recovery, so that refusal
   follows from the exit rather than from a move.
2. **Classification.** A recorded non-zero exit is `failed_transient` /
   `infra_salad_reallocated` when any of these holds:
   - with the strict `move_record`, the runtime's last failed status line names a custody or
     input refusal (ADR 0224, signal `runtime_exit`, unchanged);
   - with the strict `move_record`, the tail holds no status line and custody never began
     (ADR 0224, signal `runtime_exit`, unchanged);
   - **new:** with any move evidence, the tail is unreadable and neither rule above applied.
     Only this branch reads the wider evidence, so it never pre-empts the ADR 0227 read-failure
     or safety-stop rules, which need a readable status line. The new closed signal is
     `tail_unreadable_reallocated`, and the detail names the tail's closed reason and the
     evidence token. For example: `infra_salad_reallocated: signal=tail_unreadable_reallocated;
     ... (the log tail was unreadable (read_failed); move evidence machines) ...`.

   The tail is "unreadable" when no tail is recorded or the recorded one is malformed, when it
   is `unavailable` for any closed reason (`read_failed`, `not_read`, `log_quota_exhausted`,
   `no_trusted_log_source`, `data_class_sealed`), or when it is `empty` (the provider's log
   ingestion lagged the stop).
3. **What stays permanent** (`salad_container_exited_nonzero`):
   - a status line naming `entry` or `entry_timeout` anywhere;
   - a last failed status line naming any other stage-side reason (argv, manifest, fetch,
     install, output, internal);
   - a tail that was read and holds lines but no runtime status line. That text is the stage's
     own output, so it is positive information rather than an absence;
   - any exit with **no** move evidence, whatever the tail says;
   - a readable custody or input line without the strict move record (as before; it may still
     match ADR 0227).
4. **Bounds unchanged.** The class counts against `retry.infra_retries` and settles like every
   provider-moved attempt (ADR 0224 item 1). For the newly retried shape that is the guardian's
   estimate instead of the whole hold. This is the existing rule for the class, not a new one. With no infrastructure retry left, the stage fails under
   `infra_salad_reallocated`, never under a scientific class. The failure vocabulary is
   unchanged.

### One machine, no move evidence, unreadable tail

This shape stays `salad_container_exited_nonzero` (permanent). The owner's rule prefers
infrastructure, but the closed vocabulary has no honest infrastructure class for "exited 1,
cause unknown, no provider fault recorded":

- `infra_salad_reallocated` would state a move that no record shows (AGENTS.md: keep evidence
  honest), and it would settle at the guardian's estimate.
- `salad_interrupted` claims a provider interruption.
- `exit_confirmed_unresolved` uses a scientific retry.

It is also the typical shape of a real stage bug. The exit watch stops a crash loop on its
first machine, before Salad moves it. Retrying that as infrastructure would rerun a failing
GPU stage up to `infra_retries` times at cost. Making this shape infrastructure needs a new
closed failure class. That is a follow-up decision for the owner (see Consequences).

## Consequences

- The December 4 shape (two machines, exit `[1]`, `read_failed` tail, custody begun) is now
  retried within `retry.infra_retries`. The December 5 shape is classified as before.
- A stage's own crash loop that Salad moved to a second machine, with an unreadable tail, also
  gets up to `infra_retries` extra attempts, each within its own hold. This is the intended
  cost of "crashes are infrastructure", and it is bounded by the same infra retry budget.
  Before this change, a readable tail could not widen the decision; now its absence does not
  narrow it once a move is on record.
- Residual risk carried over from ADR 0224: a stage that suppresses the runtime's status line
  and makes the log read fail cannot do better than the same bounded infra retries, and only
  on a frame whose guardian recorded move evidence.
- Follow-up (owner decision): add a closed infrastructure class for an unexplained non-zero
  exit with no move evidence and an unreadable tail, if single-machine crashes should also be
  retried. Tests pin today's permanent result so that the change is deliberate.

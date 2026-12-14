# ADR 0289: Disk-pressure backup prune on every retention tick

## Status

Accepted. No schema change and no migration. Extends
[ADR 0285](0285-scheduled-backup-retention-disk-guard.md) (scheduled backups, retention floor
and disk guard), [ADR 0271](0271-faster-retention-and-unrestorable-removal.md) and
[ADR 0094](0094-storage-retention-policy.md). Every existing refusal is kept.

## Context

The scheduled pass prunes backups only on the passes that take a backup, about once a day. With
`auto_apply: false`, the hourly tick between those passes only reports a dry run. When free
space on the backup filesystem fell below the policy's `disk_free_min_bytes` between daily
passes, an operator had to run `tessera retention plan --backups-only` and then
`apply --plan-digest` by hand. The platform should manage its own internal state, so this chore
is retired.

## Decision

1. **Check on every tick.** `storage_retention.tick` runs, after the verify sweep and the
   scheduled pass and before the ordinary plan, `storage_retention_pressure.pressure_pass`.
   It reads free space on the `backup_root` filesystem. At or above `disk_free_min_bytes` it
   does nothing more and writes nothing.
2. **An explicit knob, not a changed `auto_apply`, and no new authority by default.**
   `disk_pressure_auto_apply` (default null) can authorize the timer to apply one narrow class
   without `auto_apply`: a backups-only plan while the backup filesystem is below
   `disk_free_min_bytes`. It needs `backup_root` and `disk_free_min_bytes`; without a threshold
   nothing changes. An explicit `scheduled_backup_prune: false` always wins (the step is off).
   Otherwise an explicit `true` opts in and `false` opts out; null follows `prune_enabled`
   (`auto_apply`, or `scheduled_backup: true`, or `scheduled_backup_prune: true`), the authority
   the scheduled pass already prunes with, so an existing policy gains no deletion it did not
   have. A policy that is not enabled stays report-only under pressure: the tick's dry run lists
   the plan and nothing is deleted. `auto_apply` keeps its meaning: artifacts, large artifacts
   and scratch still need it. With `auto_apply: true` the tick's own apply already plans backups
   with disk pressure under the same floor, so the step stands aside (`covered_by_auto_apply`).
3. **The same code path as the CLI.** Under pressure the step lists the backups-only plan with
   `build_plan` and applies it with `storage_retention.run(mode="apply", trigger="timer",
   backups_only=True, expect_plan_digest=<that plan's digest>, disk_pressure=True)`. The plan
   digest, the retention receipt and the per-backup reasons (`disk_pressure`, or the policy's
   own `max_age` / `beyond_daily` selections, which disk pressure counts first) are those of a
   manual run; the receipt adds `disk_pressure: true`. The step applies the whole backups-only
   plan, not only its `disk_pressure` entries: under pressure the policy's age and daily rules
   run as well, even when the only authority is an explicit `disk_pressure_auto_apply: true`.
   Disk pressure only adds deletions beyond those, oldest first, until the threshold is met, so
   nothing is removed that the policy's own rules or the pressure do not select. Restricting
   the apply to the pressure entries alone would give a plan (and digest) the CLI cannot list,
   so it was not done. `run` accepts `disk_pressure` only for a
   backups-only timer apply, requires the timer floor and reads free space again: unreadable,
   or no longer below the threshold, refuses the apply.
4. **The floor.** The plan uses `min_current_main = backup_min_restorable` (at least 2), as
   every timer deletion does since ADR 0285: the newest m current-schema bundles are protected,
   unverified bundles are never selected (a bundle selected for deletion is verified first and
   dropped from the pool if it fails), rollback points are kept, and right before the first
   deletion the survivors are re-hashed without the cache and the apply is refused if fewer
   than m would remain or if a candidate is newer than the newest surviving verified bundle.
5. **A restore in progress.** `tessera restore` now holds its bundle's `manifest.json` with a
   shared `flock` for the whole restore, and `delete_backup` takes it exclusively, without
   waiting, from its last re-verification to the removal. A bundle being restored is not
   deleted (the deletion fails with "backup is in use by a restore" and is receipted); a
   restore of a bundle being deleted is refused. This guards every retention deletion, not
   only the pressure step.
6. **Bounded.** At most one prune per tick: the step does not run when the scheduled pass
   pruned in the same tick, and the ordinary tick apply only runs with `auto_apply`, where the
   step stands aside. The step takes the maintenance lock shared and the retention pass lock
   without waiting, so it never runs beside a manual or agent apply, a scheduled pass,
   compaction or another exclusive maintenance command (`skipped`, `pass_busy` or
   `maintenance_busy`, retried next tick). A re-run tick lists a fresh plan: what was deleted is
   no longer listed, and once free space is above the threshold it does nothing.
7. **Fail closed.** Free space that cannot be read (`disk_unreadable`), a plan that cannot be
   built (`plan_failed: ...`), a floor that cannot be proven (the apply's refusal), or pressure
   with nothing removable above the floor (`nothing_removable_above_floor`) deletes nothing and
   records `refused`.
8. **Receipts without spam.** Only a prune, a refusal, a busy skip or the clearing of an
   earlier refusal writes `<stamp>Z-<run id>.pressure.json` (kind `disk_pressure_prune`, newest
   90 kept) next to the retention receipts. An identical refusal or skip (same status, reason,
   plan and policy digest) within 24 hours of the newest receipt updates its `last_seen_at` and
   `repeat_count` instead. When free space is back above the threshold after a refusal or
   failure, one `cleared` receipt ends the alert.
9. **Health.** `GET /operator/health` shows `backups.scheduled.disk_pressure` and raises
   `disk_pressure_prune_refused` or `disk_pressure_prune_failed` (warnings) while the newest
   pressure receipt says so and the step is enabled. With `auto_apply: true` (or the step not
   enabled) the summary reports `enabled: false` and no pressure alert, so a refusal recorded
   before `auto_apply` was switched on is no longer raised; the tick's own apply receipts it. `retention status` has the same summary
   under `disk_pressure`; its run listing no longer counts pressure receipts as unreadable.

Invariants: the platform never deletes below `backup_min_restorable` (at least 2) restorable
current-schema backups, never the newest verified one or anything newer, never an unverified or
rollback bundle and never a bundle a restore holds; every deletion and every refusal is
receipted; no money, custody, guardian, lease-fence, scorer or self-approval path changes.

## Consequences

- No existing policy gains a deletion: with the knob unset the step runs only where the
  scheduled pass could already prune, and `scheduled_backup_prune: false` keeps it off. A
  deployment that wants the manual step retired without enabling scheduled pruning sets
  `disk_pressure_auto_apply: true`.
- The policy digest changes once because the new defaulted field joins the dump; a plan digest
  printed before upgrading must be listed again. A release without this key rejects a policy
  file that has it.
- Free space can change between the plan and the apply; the apply lists again and refuses on a
  changed digest, and the next tick tries again.
- A restore now holds a read-only `flock` on the bundle's manifest; it changes no bytes, so the
  verify cache fingerprint is unaffected.

Rejected: flipping `auto_apply` on for backups; a separate thread; pruning artifacts or scratch
under pressure; waiting for a busy lock inside the timer.

## Verification

`tests/test_storage_retention_pressure.py` (below and above the threshold, the floor, lock
contention and a restore hold, unreadable free space, idempotent re-runs and repeat folding,
gating including `scheduled_backup_prune: false`, an unset knob on a policy without pruning and
an explicit opt-in, the `run` gate and the `tick` integration), plus the existing retention, scheduled
backup, disk guard, disk/backup health and recovery suites. Operator documentation:
`docs/recovery.md`.

## Amendment (ADR 0311)

The pressure prune removes quarantined failed-backup evidence before planning any backup
deletion, and the scheduled pass runs one disk-pressure prune before writing when the new
backup would land below `disk_free_min_bytes` (floor: two verified current-schema backups). See
ADR 0311.

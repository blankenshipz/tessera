# ADR 0285: Scheduled backups, retention floor and disk guard

## Status

Accepted. No schema change and no migration. Extends
[ADR 0094](0094-storage-retention-policy.md) (storage retention),
[ADR 0114](0114-control-db-compaction.md) (compaction) and
[ADR 0271](0271-faster-retention-and-unrestorable-removal.md) (remembered verification and the
two-restorable rule). Every existing refusal is kept; the additions create backups and keep more.

## Context

Retention only pruned: nothing took backups unless an operator or a deploy did. A backup that
crashed part way left a directory without a manifest, which retention never removes. A timer
with `auto_apply` could delete down to a single backup, the two-restorable rule applying only
to the manual `--remove-unrestorable` path. Operators had no view of free disk space, and a
scheduled backup of a large database on a nearly full disk would have made things worse. The
owner wants the platform to manage backups without manual configuration.

## Decision

1. **Scheduler in the retention timer.** `storage_retention.tick` runs the verify sweep, then a
   scheduled pass (`backup_schedule.scheduled_pass`), then the existing plan and apply. The
   timer interval is the check period; `scheduled_backup_interval_hours` (default 24) is the
   backup period. No new thread.
2. **Creation and deletion opt-in.** Only `scheduled_backup: true` (which needs `backup_root`)
   turns scheduled backups on; null and `false` mean off, so a policy with only a
   `backup_root` takes no scheduled backups after an upgrade. Turning creation on by default
   would add a full backup every day on existing deployments with nothing pruning them, which
   on a shared filesystem runs free space down to the warn threshold.
   `scheduled_backup_prune: null` means `auto_apply` or `scheduled_backup: true`. With
   scheduled backups on and no keep rule, health raises a `backup_retention_unset` warning. `scheduled_backup_max_bytes`
   null means the recovery maximum (64 GiB); an explicit value is 1 GiB to 64 GiB. The disk
   guard, not a small cap, protects space.
3. **Maintenance lock.** The pass takes `maintenance_lock.shared` without waiting. Shared locks
   coexist with the serve process's own shared hold; an exclusive holder makes the pass record
   `skipped/maintenance_busy`. A non-blocking `.scheduled-pass.lock` in the receipt directory
   serializes passes; a second pass records `skipped/pass_busy` and does nothing. Every
   retention `apply` (timer, manual or agent) takes the same lock from planning to its last
   deletion and is refused with a receipt while a pass holds it, so a manual apply cannot race
   a scheduled prune; the scheduled pass's own prune runs under the lock it already holds.
   The exclusive probe is never used (it always conflicts with serve's own hold).
4. **Trigger.** Due when the last attempt is older than the interval, or one hour after a
   failed or refused attempt (`over_cap` waits for the normal interval). A due pass is `skipped/up_to_date` when the live event watermark
   equals the newest verified current bundle's. Writes that add no event do not trigger a
   backup.
5. **Atomic bundle.** The backup is written to `.backup-auto-<stamp>.partial`, verified with
   restore's checks, then renamed to `backup-auto-<stamp>`. A failed verification quarantines it.
   `list_backups` ignores the reserved names.
6. **Disk guard.** `disk_guard` classifies free space as ok, warn or floor per filesystem (state
   directory and `backup_root`, deduplicated by device). A scheduled backup needs free space of
   at least the larger of estimate plus 10% plus the margin, and estimate plus the warn
   threshold (never below the floor), so a scheduled backup never takes the filesystem into the
   warn band; otherwise it prunes once for room, then is refused. The scheduled pass uses
   `check_backup_room`.
   Manual backup, uploads, executor output, leases, money and custody paths
   are untouched; they are future candidates.
7. **Retention floor.** `backup_min_restorable` (default 2, at least 2) applies to every
   timer-triggered deletion and the scheduled pass. The plan protects the newest m current-schema
   bundles (and anything newer); right before the first deletion the apply re-hashes without
   the cache and refuses if fewer than m would remain or if a candidate is newer than the newest
   surviving verified bundle (candidates listed as unrestorable are exempt from that
   comparison; only manual runs list them). Verified older-schema bundles, including
   pre-migration snapshots, are kept as rollback points and never deleted by the platform
   (timer or scheduled) paths, the newest 3 verified per schema version
   (`ROLLBACK_KEEP_PER_SCHEMA`); older ones of that version are ordinary candidates. Manual `retention plan/apply` keep their earlier floor.
8. **Daily thinning.** `backup_keep_daily: N` keeps the newest backup of each of the newest N UTC
   days and thins older same-day copies after 24 hours; never floor or protected entries. No
   default thinning is imposed.
9. **Timer gate.** A timer apply is allowed with `auto_apply`, or when it is backups-only and
   pruning is effective. Artifacts, large artifacts and scratch still need `auto_apply`.
10. **Quarantine instead of delete.** Bundles with a content verdict (manifest present, quiet for
    24 hours) and abandoned staging directories move to `<backup_root>/.quarantine/` with a note;
    purge only when `backup_quarantine_delete_after_days` is set, under the same floor guard.
    Recovery is moving the directory back. Manual `--remove-unrestorable` is unchanged.
11. **Honest health.** Health adds `disk_state`, `backups.scheduled` and alerts
    `scheduled_backup_failed` (critical), `scheduled_backup_refused`, `backup_quarantined`,
    `backup_retention_unset` and the disk alerts. `backup_stale` is suppressed only when the newest
    pass inside the stale window was `skipped/up_to_date`; the freshness field stays `stale` and
    `backups.scheduled.status` says why. A skipped pass never writes backup health.
12. **Compaction is suggested only.** `disk_state` suggests `tessera db compact` (stop the service
    first) when compaction is recommended; it is never run.
13. **No compression.** Restore and verification read bundles in place and the verify cache
    fingerprints files; compression would need a format change for a modest gain.

Invariants: the newest verified current bundle is never deleted; the platform never deletes
below m; every move or deletion is receipted; no money, custody, guardian, lease-fence, scorer or
self-approval path changes.

## Consequences

- The policy digest changes once because new defaulted fields join the dump; a plan digest
  printed before upgrading must be listed again. A release without these keys rejects a policy
  file that has them (the model forbids unknown keys).
- Writes that add no event never trigger a backup, so a quiet system shows a `stale` freshness
  with `up_to_date` as the reason.
- Stopping the service during a backup leaves a staging directory, quarantined after 24 hours.
  A scheduled backup writes operator backup health only once its outcome is known: success
  (with the backup id) after the fresh bundle verifies, failure when the backup or its
  verification fails. Manual `tessera backup` keeps recording success when the copy is made.
- Tightening timer apply to a floor of two can change the behaviour of existing `auto_apply`
  deployments that relied on keeping one backup.
- Free space is the filesystem's, not a quota's. The quarantine directory grows until purge is
  configured; disk levels and alerts make that visible.

Rejected: a separate scheduler thread or service; the exclusive lock probe; deletion on by
default; compressing bundles; a database table for receipts.

## Verification

`tests/test_disk_backup_health.py` (health `disk_state` with injected free space, warn and floor
alerts, receipts driving the scheduled alerts, stale suppression only with a fresh up-to-date
receipt, no paths in output, schedule receipts not read as run receipts),
`tests/test_storage_retention_min_restorable.py`, `tests/test_backup_schedule.py` and
`tests/test_disk_guard.py`, plus the existing retention, deploy-check, observability and
compaction suites. Operator documentation: `docs/recovery.md`.

## Amendment (ADR 0311)

A failed backup or fresh verification now records bounded diagnostic detail, keeps at most one
failed-backup directory in the quarantine as evidence (removed first when room is short), and
retries once in the same pass; a pass defers while the serve process has seen recent
non-contention database errors. See ADR 0311.

# ADR 0352: Atomic deploy backups and abandoned backup directories

## Status

Accepted (Unreleased). No schema change (stays 102) and no migration. Amends
[ADR 0285](0285-scheduled-backup-retention-disk-guard.md) (quarantine),
[ADR 0289](0289-disk-pressure-prune-every-tick.md) (the disk-pressure prune) and
[ADR 0311](0311-scheduled-backup-evidence-retry-and-pre-prune.md) (pre-prune, rollback points).
Implemented in `backup_staging`, `storage_retention_abandoned`, `recovery`, `deploy_upgrade`,
`storage_retention*` and `backup_schedule` under `tessera_control`.

## Context

Three gaps let a full disk stay full with removable bytes on it:

1. The deploy's pre-migration snapshot and the `tessera backup` bundle were written in place,
   manifest last, with no clean-up. A deploy that stopped half way left a database-sized
   `backup-<stamp>/snapshot.sqlite3`. Without a manifest it belonged to no retention class, so the
   pressure prune refused with `nothing_removable_above_floor` until someone deleted it by hand.
2. Once two current-schema backups verified, older-schema full bundles failed restore's strict
   check and left the plan altogether: neither rollback points nor candidates.
3. The pressure prune never touched quarantined staging directories or content-corrupt bundles,
   and one whose note could not be written had no age, so it was never purged.

## Decision

### 1. Backups are staged and renamed

- `deploy_upgrade.take_backup` (snapshot) and `recovery.backup_state` (bundle, so also
  `tessera backup`, compaction and the operator snapshots) write to
  `.backup-<kind>-<stamp>-<id>.partial` beside the output, where `<kind>` is `snapshot` or
  `bundle`. Files and directories are fsynced, and the staging directory is renamed to the final
  name only when its manifest exists. The parent directory is then fsynced.
- Any `BaseException` (an interrupt, a time or size limit, a full disk) removes the staging
  directory and goes on unchanged. The final name never exists without its manifest.
- The scheduled pass already stages (`.backup-auto-<stamp>.partial`) and keeps a failed snapshot as
  evidence (ADR 0311), so it passes `in_place=True` and keeps that behaviour.
- `STAGING_RE` covers the new names. They are never listed as backups, and are stale staging
  after 24 quiet hours, like the scheduled pass's own.

### 2. Abandoned directories are removed first

`abandoned_incomplete` is a plain direct child of the backup root that:

- is named `backup-<stamp>`, `backup-extra<N>-<stamp>` or `backup-auto-<stamp>`;
- has none of `manifest.json`, `snapshot-manifest.json` and `checkpoint-manifest.json`;
- holds only `snapshot.sqlite3` (with `-journal`, `-wal`, `-shm`) and/or an `objects` tree of the
  backup writer's shape;
- has a newest modification time at least 24 hours old.

Anything unexpected in it, a symlink included, keeps it. An empty directory is left alone. The
class and stale staging directories go before any real bundle in the disk-pressure prune, in the
scheduled pass's pre-prune and room check, and in a manual `--remove-unrestorable` plan, which
lists them first. They never were backups, so no restorable floor applies: a manual plan that
deletes only these is not refused for having too few backups. The class and the identity
fingerprint are checked again right before removal, under the same locks as other deletions.

### 3. Older-schema full bundles under disk pressure

In a disk-pressure plan whose strict floor holds, older-schema full bundles are checked with the
rollback integrity check. Each older schema keeps its newest rollback points, up to
`ROLLBACK_KEEP_PER_SCHEMA` (3) counting the pre-migration snapshots already kept, and always its
newest full bundle: a snapshot holds the database only and never stands in for one. The rest are
ordinary candidates, oldest first, and their deletion carries the extra reason
`older_full_beyond_rollback_points`. As ordinary candidates they also follow the policy's keep-last,
age and daily rules in that plan. Current-schema floor checks at apply are unchanged. A bundle that
fails the rollback check is neither a pin nor deleted. Plans without disk pressure are unchanged.

### 4. Quarantine content under disk pressure

Quarantined staging goes first, with no floor. Other quarantined content follows only while space
is still short, oldest first, and only while `backup_min_restorable` current-schema backups
re-verify. This applies whether or not `backup_quarantine_delete_after_days` is set. A
directory with no readable note is dated by its newest change and must be quiet for 24 hours; it
skips the floor only when its content is an unfinished backup's. The opt-in purge uses the same
age instead of never purging it.

### 5. Receipts

- A pressure receipt lists these removals in `deleted` and counts them in `bytes_freed`. A step that
  freed only these ends `complete` / `incomplete_directories_removed`; if space is still short,
  the next tick refuses as before.
- A `refused` pressure receipt lists the largest untracked directories (`skipped`, at most 20)
  and `untracked_bytes`. Pressure and scheduled receipts carry `quarantine_bytes`.
- Scheduled receipts record these removals in `incomplete_removed`. A plan's `no manifest` skips
  carry `size_bytes`.

## Consequences

- A killed process (SIGKILL, power loss) still leaves a staging directory. It is removed or set
  aside after 24 quiet hours, not at once.
- Under disk pressure, quarantined content kept for inspection can go without the opt-in purge.
  Copy it off the disk to keep it.
- The age of an abandoned directory is its files' modification time, so an old one moved into the
  backup root can be removed at the next pressure tick.
- Not covered: a free-space check before the deploy's backup, checkpoint-only deploy directories
  and rollback points with a time limit.

Tests: `tests/test_backup_staging.py`, `tests/test_storage_retention_abandoned.py` and
`tests/test_storage_retention_transition.py`.

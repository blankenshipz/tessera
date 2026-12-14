# ADR 0311: Scheduled backup failure evidence, one retry, deferral on database errors, and a pre-write prune

## Status

Accepted. Narrows ADR 0285 (scheduled backup) and ADR 0289 (disk-pressure prune). No schema
change, no migration, no spec, plan or contract digest change. Control restart only. The
restorable floor and every restore refusal text are unchanged.

## Context

A timer-scheduled backup failed with "Backup database integrity validation failed." from
`recovery._validate_snapshot` on the freshly copied snapshot, while the live service was logging
bare `DatabaseError` from several loops. The pass then removed the staging directory (it had no
manifest yet), and the receipt kept only the fixed text, so nothing showed which check failed or
which SQLite error the loops saw. A backup taken minutes later with the services stopped
verified, and the live database showed no damage. The cause stayed unknown.

Separately, the room check needs only "estimate + margin", so a backup can land with free space
below the policy's `disk_free_min_bytes` and rely on the disk-pressure prune afterwards.

## Decision

1. **Bounded failure detail.** `_validate_snapshot` keeps its fixed messages (the restore
   refusal classification matches them exactly) and attaches `error.details`: at most 20
   `PRAGMA integrity_check(20)` rows, each cut to 200 characters, and for
   `foreign_key_check` (read with `fetchmany(1000)`) the count, whether it was cut, and the first
   five (table, parent) pairs. For a SQLite error it records the class name,
   `sqlite_errorname` and `sqlite_errorcode`. Never paths, row values or message text.
2. **The receipt records it.** A failed `backup_state` or fresh verification puts
   `backup.failure = {stage, error_type, cause_type, sqlite_errorname, sqlite_errorcode,
   integrity, foreign_key}` in the receipt. Receipts carry no filesystem paths (only names
   relative to the backup root, as before).
3. **Evidence is quarantined, bounded to one.** A failed staging directory that holds a
   snapshot is moved into `<backup_root>/.quarantine` (ADR 0285 item 10) with reason
   `fresh_backup_failed` and the diagnostic in its sidecar; a fresh bundle that fails
   verification keeps `fresh_backup_unverified`. Both are "failed-backup evidence": at most one
   is kept (a newer one drops the older, `evidence_dropped` reason `superseded`), they never
   count toward the restorable floor, and they are the first thing the scheduled pass's room
   check, the pre-write prune and the disk-pressure prune remove. The quarantine purge
   (`backup_quarantine_delete_after_days`) removes them as before. A staging directory with no
   snapshot is still removed.
4. **One retry.** After a failed backup or fresh verification the pass re-checks room and tries
   exactly one more backup under a new staging name. If room is short it first drops the
   evidence (`evidence_dropped_for_room`): a good backup beats evidence. A retry that succeeds
   ends `complete` with `backup.retried: true`, `backup.first_attempt` and the non-critical
   alert `scheduled_backup_retried` (health does not raise it). Only a failed or refused retry
   ends `failed` with `scheduled_backup_failed`. `over_cap`, `backup_name_in_use`, room
   refusals and a stop request are never retried. Nor is a backup that outgrew its size or
   count bound (an error starting `Backup exceeds`): like `over_cap`, the retry would copy as
   much again and fail the same way. Its staging directory is removed rather than kept as
   evidence (`evidence_dropped: size_limit`); the receipt keeps the detail.
5. **Named loop errors.** The serve loops that logged only the exception class (campaign runner
   tick, guardian frame release sweep and its receipt/ask steps, settled group cleanup, stuck
   acting pass, storage retention sweep and pass) now append `sqlite_errorname` and
   `sqlite_errorcode` of a SQLite error in the exception chain
   (`sqlite_diagnostics.loop_error_label`), never the message.
6. **Deferral.** The same sites note errors in a small thread-safe in-process recorder
   (`note_database_error` / `recent_database_errors`, 64 entries). A `sqlite3.DatabaseError`
   counts only when it is a sign the database or its disk is unwell: primary result code
   SQLITE_CORRUPT, SQLITE_NOTADB, SQLITE_IOERR, SQLITE_FULL or SQLITE_CANTOPEN, or a plain
   `DatabaseError` with no code. Generic SQLITE_ERROR (a code bug such as a missing table would
   otherwise defer every backup), BUSY, LOCKED and INTERRUPT contention, `IntegrityError` and
   `ProgrammingError` are logged with their names but do not count.
   A timer or manual applying pass in the serve process that sees one within 5 minutes ends
   `skipped` with `control_db_errors_recent` before copying. That is not an attempt, so the next
   tick is still due. Repeated deferrals fold into one receipt (`repeat_count`); a
   `maintenance_busy` or `pass_busy` skip between them neither ends the streak nor resets its
   `since`. The fold runs under an in-process lock; a racing write could at worst lose one
   `repeat_count` increment, never the streak start. Once deferral
   has lasted 6 hours, or the last good pass is older than 24 hours, the receipt carries
   `scheduled_backup_deferred` and health raises it (warning). Health reports the last
   non-deferred outcome, so a deferral neither hides an earlier failure nor raises one itself.
   `tessera retention scheduled --apply` from the CLI runs in another process whose recorder is
   empty, so it never defers.
7. **Pre-write prune.** After the room check passes, when the policy enables disk-pressure
   pruning (ADR 0289) and free space minus the estimate minus `disk_backup_margin_bytes` would
   fall below `disk_free_min_bytes`, a timer pass drops failed-backup evidence and then runs one
   backups-only disk-pressure prune through `storage_retention.run` (same planning, re-verify
   and receipt as the pressure pass, holding the pass lock it already has) with a floor of
   `max(2, backup_min_restorable)` verified current-schema backups that must remain before the
   new backup is written. If the floor stops it, the pass proceeds as before and the post-backup
   prune and pressure pass handle it. The result is `pre_prune` in the receipt.

### Amendment (v0.146.1): the room prune no longer replaces the post-backup prune

The room check's prune (ADR 0285: free space short of the backup's room requirement) used to be
stored in `retention`, and the post-backup prune ran only while `retention` was empty. A pass that
pruned for room and then wrote a backup therefore never applied the keep rules to the new one:
live, at 18 GB free with a 17 GB backup and `backup_keep_last: 2`, the room prune removed two old
backups, the backup completed on its retry, and three verified full backups stayed until a manual
`tessera retention apply`. The room prune is now recorded as `room_prune`; `retention` is always
the post-backup prune, which runs whenever the pass wrote a verified backup (`complete`, with or
without a retry), even after a room prune, under the same `backup_min_restorable` floor (at least
two verified current-schema backups, the newest among them). A pass that ends `failed` or
`stopping` still prunes nothing afterwards, and a pass that pruned for room but wrote nothing
(`refused`) does not prune again, as before. The retention timer counts either key as the tick's
one prune before the disk-pressure pass. Tests: `tests/test_backup_schedule_evidence.py`
(`test_room_prune_*`) and the updated `test_prune_for_room_then_backup`.

### Amendment (v0.147.0): the root cause was a raw open of the live database

The failures this decision set out to expose, including the scheduled passes' failures of 13-14
December and serve's `DatabaseError` bursts during them, were one bug: `_backup_state` opened and
closed the live `tessera.sqlite3` with `os.open` inside `tessera serve`, which cancelled every
POSIX lock serve's other connections held, so the executor process committed under them. ADR 0314
removes that open (and a second one in the stop checkpoint) and sets the rule: no descriptor on a
live SQLite file except SQLite's own. The evidence, retry and deferral above stay.

## Consequences

Safety: the floor never drops below two verified current-schema backups that exist before the
new one; evidence is bounded to one directory and always yields to room for a real backup; the
retry is one extra attempt per pass and never repeats refusals; a deferral is bounded by an
alert; no receipt, sidecar or log line carries a path or row content. A bundle that fails fresh
verification is now also bounded to one (it used to stay until purged), including
`fresh_backup_unverified` bundles quarantined before this change; some of those (for example
one that only hit the verification time limit) might have restored, and they are now the first
thing removed when room is short.

Deferred: incremental or compressed backups (ADR 0285 rejected compression for in-place
verification; needs a format change); the root cause of the live `DatabaseError` burst, which
these records are meant to expose; a live-database quick check on failure.

## Verification

`tests/test_backup_schedule_evidence.py` holds the tests of this decision: failure detail from
an injected error and from a real foreign-key violation, quarantine instead of delete and bounded
to one, empty staging removed, `drop_failed_backups` leaving other quarantine reasons and live
bundles alone, retry success and failure, evidence dropped for room, no retry on a room refusal
or a size-limit failure, the fixed `_validate_snapshot` messages and their `_restore_refusal`
classification, deferral only on unwell codes (not SQLITE_ERROR, BUSY, LOCKED, INTERRUPT,
constraint or programming errors), a deferral is not an attempt, alerts after its bound and keeps
its start across busy skips, pre-prune runs, respects the two-backup floor and drops evidence
first, the pressure pass drops evidence first, and the recorder and log-label helpers of
`sqlite_diagnostics` (`tests/test_sqlite_diagnostics.py` is unchanged). Regression suites run
unchanged: `tests/test_backup_schedule.py`, `tests/test_disk_backup_health.py`,
`tests/test_storage_retention_fast.py` and `tests/test_storage_retention_pressure.py`.
Operator documentation: `docs/recovery.md`.

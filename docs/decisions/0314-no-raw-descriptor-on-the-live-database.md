# ADR 0314: No descriptor on a live SQLite file except SQLite's own

## Status

Accepted. Amends ADR 0311 (it names the root cause ADR 0311 deferred) and adds a precondition to
ADR 0268 (WAL). No schema change, no migration, no route, spec, plan or contract digest change.
Widths, frames, caps, the first-call deadline and first-step requeue are unchanged. Needs a
control and executor restart.

## Context

The scheduled backup passes of 13-14 December failed: one with "Backup database integrity
validation failed." (`integrity_check` rows on the fresh snapshot), one with `SQLITE_CORRUPT`
while validating it. Each time, `tessera serve`'s own readers logged `SQLITE_IOERR_SHORT_READ`
and `SQLITE_CORRUPT` for as long as the copy ran (with 503s on worker grant reads), and all of it
stopped when the copy ended. Backups taken with the services stopped verified every time.

The cause was in `recovery._backup_state`: before the copy it opened the live
`tessera.sqlite3` with `os.open` and closed it again, as a path check. On Linux SQLite's file
locks are POSIX `fcntl` locks, owned by the process and not by a descriptor, and closing *any*
descriptor of a file cancels every lock the process holds on it (SQLite's "How To Corrupt An
SQLite Database File", section 2.2). Since scheduled backups moved into `tessera serve`
(ADR 0285), that close happened in a process with many other connections to the same file. When
one of them was inside a transaction (the runner holds read transactions for seconds), its kernel
lock vanished while SQLite still counted it as held, so the backup's source connection and every
reader that started meanwhile took no kernel lock at all. The executor, a separate process
writing the same file, then committed freely under them: the copy mixed pages from before and
after its commits (a torn snapshot), and serve's readers read half-written pages. Had the lost
lock belonged to a serve *write* transaction, the live file itself could have been corrupted or
an update lost; a deliberately exaggerated reproduction did corrupt the file at rest. The
services-stopped backups taken after both incidents passed the full `integrity_check` and
`foreign_key_check`, so there is no sign of structural damage. A lost update in the two incident
windows cannot be excluded by those checks; none has been seen.

A second raw read had the same shape: `db_journal.checkpoint_on_stop`, run as `tessera serve`
and the executor stop while other threads may still be in a transaction, read the file header
through `os.open` to decide whether the database is in WAL mode.

## Decision

1. **Rule: no descriptor on a live SQLite database except SQLite's own.** Code that may run
   while this process has the control database open (serve, the executor, the scheduled backup,
   the stop checkpoint, any request handler or timer) never calls `open()`, `os.open`,
   `Path.read_bytes`/`open`, a `shutil` copy or any other raw open on `tessera.sqlite3` or its
   `-journal`, `-wal` or `-shm`. Path checks use `os.lstat`; content questions go to SQLite.
   Offline tools that run alone (under or probing the maintenance lock: compaction, the journal
   mode switch, table sizes, idempotency trim, the services-stopped deploy backup) may still read
   the file directly.
2. `recovery._backup_state` checks the live database with `_require_regular` (`lstat`: a regular
   file with one link within the size bound; the same refusal texts; a symlink is refused as not
   regular, a missing file still raises `OSError`). The old check gave no extra safety anyway: its
   descriptor was closed before SQLite opened the file by name. `_open_regular` stays for
   manifests, objects and finished snapshots and says it is not for a live database.
3. `checkpoint_on_stop` opens its SQLite connection first and asks `PRAGMA journal_mode`; it no
   longer reads the header. It still never raises and keeps its bounded lock wait.
   `db_compact._read_header` says it is for offline tools only.
4. A guard test records Python `open` audit events on the live database and its sidecars while
   the API serves a request, an online backup runs, a scheduled pass runs and the stop
   checkpoint runs (both journal modes); SQLite's own opens raise no `open` event.

The audit of `src/tessera_control` found no other raw open of the live database on an online
path. Raw reads remain in offline tools only: `db_compact._read_header` (via `_header_journal`,
`_file_identity`, and `_open(readonly=True)` used by `db table-sizes` and `db idempotency-trim`),
`db_journal.switch_journal_mode`, and the services-stopped deploy backup's header check and copy
in `deploy_upgrade` (`take_checkpoint`, `_hash_file`, `_copy_private`).

## Consequences

The scheduled backup, serve's readers and the executor no longer lose each other's locks. In
rollback mode the online copy still holds a shared lock for its whole length, so writers in
serve and the executor wait for it (about 1-2 minutes on a 16 GB database); that cost is real and
is what WAL (ADR 0268) would remove. Running the copy in a child process, and a distinct health
alert for `SQLITE_IOERR_SHORT_READ`/`SQLITE_CORRUPT` during a backup, are not part of this change.

## Verification

`tests/test_recovery.py`: `test_online_backup_keeps_other_connections_locks` (a connection holds
a read transaction, the backup runs, a child process's `BEGIN EXCLUSIVE` must still be refused;
it got the lock on v0.146.1) and `test_online_backup_with_writer_process_and_held_reader` (a
writer process commits throughout while serve-style readers query; the snapshot must verify and
no reader may see an error; on v0.146.1 it failed validation with "database disk image is
malformed"), plus refusals of a symlinked, hard-linked, FIFO or missing live database.
`tests/test_db_journal_mode.py::test_checkpoint_on_stop_keeps_other_connections_locks` (both
modes; the rollback case failed on v0.146.1). `tests/test_live_db_raw_open.py` (the guard; it
caught both raw opens on v0.146.1).

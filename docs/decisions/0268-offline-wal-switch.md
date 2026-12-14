# ADR 0268: Offline WAL switch for the control database, with a bounded WAL and clean-stop checks

## Status

Accepted for build and review; **not enabled anywhere**. No schema change and no migration.
Nothing switches the journal mode on its own: the live database stays in rollback-journal
(`delete`) mode until an operator runs the offline switch. Every fence, lease, custody, budget,
settlement, guardian and approval check is unchanged. Builds on ADR 0114 (offline compaction and
the maintenance lock) and ADR 0267 (reader lock-outs).

## Context

The control database is about 25.7 GB in rollback-journal mode. In that mode a read transaction
holds a SHARED lock, and a writer's COMMIT waits until every reader is gone; while it waits, new
readers queue behind it. One long reader therefore parks every writer. On 6 December
`runner_connection held_ms=290267` ended at 16:05:03Z after 13 consecutive heartbeat give-ups,
longer than the 150 s lease. A synthetic lab on 3 December at 5 GB showed 203 heartbeat failures
in rollback mode and none in WAL mode under the same load.

Switching the mode is a file-header change plus a checkpoint, not a rewrite, so its cost does not
grow with the database. What was missing was a safe way to do it and the safety net around it:
backups and deploys assume no sidecar files, read-only tools open the file without a lock, and a
WAL can grow while a reader pins it.

## Decision

1. **`tessera db journal-mode --to wal|delete`** (`db_journal.py`). Under the exclusive
   maintenance lock (`tessera serve` and the Salad executor hold it shared), it reuses
   compaction's checks (regular single-link file, current schema, not a held restore), refuses a
   non-empty `-wal` next to a rollback-journal file before anything opens it, proves no other
   connection exists (`BEGIN EXCLUSIVE` and, in WAL mode, a `TRUNCATE` checkpoint that must not
   be busy), switches, closes, then checks the header bytes and that no `-wal`, `-shm` or
   `-journal` file remains. A leftover sidecar is reported (`clean: false`, exit 1), not hidden.
   A private receipt goes to `<state-dir>/db-journal-mode/`. `--dry-run` probes the lock and
   reads the file read-only.
2. **`tessera db checkpoint`**: the same run without a mode change, for a WAL left by a crash
   or the empty sidecars read-only openers leave.
3. **Bounded WAL.** Every control connection sets `wal_autocheckpoint=1000` (SQLite's default,
   now explicit) and `journal_size_limit=64 MiB`. A reader pins the frames written after it
   started, so while it runs the WAL grows by what is written; once no reader needs them the next
   checkpoint restarts the log and the file is truncated to 64 MiB. Opening a control connection
   logs `sqlite_wal_large` (at most once a minute) above 1 GiB, half the 2 GB rollback trigger.
   Both settings are inert in rollback-journal mode.
4. **Clean stop.** `tessera serve` and the Salad executor run a best-effort
   `wal_checkpoint(TRUNCATE)` as they exit (never raising; a no-op in rollback mode). SQLite also
   removes the WAL when the last connection closes.
5. **Services-stopped backup.** `deploy-upgrade`'s backup step (after the stop) refuses when a
   `-wal` holds frames or a hot `-journal` exists, naming `tessera db checkpoint`. Empty sidecars
   are allowed. The online `tessera backup` is unchanged: it already copies a consistent snapshot
   from a WAL source and writes the bundle in rollback-journal mode with no sidecars.

## Evidence

- `tests/test_db_journal_mode.py` (16 tests): round trip with no sidecars and data kept;
  refusals while the maintenance lock is held, while another connection is open (both
  directions) and with a stray WAL; a crash-left WAL blocks the stopped backup until
  checkpointed; stopped backup after a clean stop in both modes; refusal with a live WAL and
  success after the service's stop checkpoint; online backup of a live WAL database; the WAL
  bounded under a long reader and truncated after it; every opener in both modes.
- Lab harness (`dev/sqlite_contention.py`): a simulated campaign finish (one write transaction
  settling N stages) and a `wal_bounded` verdict. Smoke at 0.13 GB, 75 s per mode with a 15 s
  long reader every 30 s and a 13-stage, 2600-row finish every 30 s: rollback mode had a finish
  of 10.26 s and 12 busy heartbeat attempts during finishes; WAL mode a finish of 0.16 s, no
  busy attempts, peak WAL 3.3 MB and none left after the stop. The 25 GB run has not been done.

## Openers

Checked in both modes by test: the control store (`tessera serve`, the executor's stores and the
live check share `store._connect`), `validate_database`/`migrate_state`, deploy state and stored
state, the deploy in-flight probe, the request gate's `backend_status`, the agents' first-call
readiness and reasoning admission readers, compaction's dry run, online backup and restore
verification, and the operator's stopped observation after a clean stop. The Salad guardian
(`tessera-salad-guardian`) keeps its own database in rollback mode and does not open the control
database.

## Limits and risks

- A `mode=ro` connection to a WAL database needs write access to the directory (to create
  `-shm`) and leaves empty `-wal`/`-shm` files it cannot remove. Every process that reads the
  control database must run as a user that can write the state directory; this was not checked on
  the deployment. Kubernetes operator paths that refuse any sidecar still need a checkpoint first.
- A reader that never ends lets the WAL grow without limit; the warning and the 2 GB trigger
  are the safeguard, not a hard cap.
- Restores produce rollback-journal databases; the switch must be run again after a restore.
- Precondition (ADR 0314): no code that runs while the database is open in the process may hold
  a non-SQLite descriptor on the database or its `-wal`/`-shm`; closing one cancels the process's
  POSIX locks, which in WAL mode is at least as dangerous as in rollback mode.
- Closing the last connection runs a checkpoint, so with per-call connections some request may
  occasionally pay for one; measured cost in the lab was not separated.

## Rollback

Stop the services, `tessera db journal-mode --to delete`, start. No schema change, so no restore.
Triggers: WAL over 2 GB for 10 minutes, any I/O or corruption error, or a backup refusal.

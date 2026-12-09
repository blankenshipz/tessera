# ADR 0271: Faster retention, explicit removal of unrestorable backups, and a table-size report

## Status

Accepted. No schema change and no migration. Amends
[ADR 0094](0094-storage-retention-policy.md) (storage retention) and adds a read-only command
beside [ADR 0114](0114-control-db-compaction.md) (`tessera db compact`). Every existing
retention refusal is kept; the additions either keep more, or are an explicit, digest-gated,
receipted manual path.

## Context

On the production host each of `tessera retention verify`, `plan` and `apply` took 15 to 25
minutes, and one `plan` timed out at 10 minutes:

- every step re-hashed every backup it looked at (tens of gigabytes), even when nothing had
  changed since the previous step a few minutes earlier;
- a plan also walked every project artifact when only backups were of interest;
- the deploy-upgrade command's small backups of extra state directories
  (`backup-extra<N>-<stamp>`) counted toward `backup_keep_last`, so `keep_last=3` could keep
  only one or two control database backups;
- two unrestorable backups could never be removed: retention reports them and never selects
  them. The operator's standing rule is that unrestorable control database backups may be
  deleted while at least two restorable ones remain; anything else needs an explicit yes.

Separately, there was no way to see which tables make the control database grow.

## Decision

1. **Remembered verifications.** A bundle that passed restore's own validation is remembered
   in `<state>/storage-retention/cache/backup-verify.json` (0600 in 0700; not a receipt, so
   status never reads it), keyed by directory name, its manifest's backup id and digest, and a
   fingerprint of its on-disk identity: for the directory and every entry under it, path, file
   type, size, inode, device, modification time and change time (`lstat`, no symlink
   followed). The fingerprint is taken before and after the hash, and a success is remembered
   only when they match. Only successes are remembered. Planning and the verify sweep accept an
   entry younger than the policy's `backup_verify_interval_hours` whose fingerprint still
   matches; otherwise they hash in full. A damaged or oversized cache file is treated as empty.
   `tessera retention verify --full` ignores the cache. The sweep's receipt counts
   `cache_hits` and `cache_misses`. A cache file not owned by the service's user, or writable
   by its group or others, is ignored. A forged entry in a file the user owns cannot cause a
   deletion (item 2); it could only hide a rotted bundle from planning and the sweep until it
   expires.
2. **Deletion guards never use the cache.** The check right before the first deletion
   (`reverify_kept`, the keep floor), the re-verify of each bundle before it is removed, and the
   new two-restorable check below always hash in full. So the property "a bundle that rotted,
   even keeping its size and modification time, can never cause the last restorable backup to
   be deleted" holds exactly as before.
3. **Backups-only plans.** `tessera retention plan|apply --backups-only` plans backups alone and
   never walks artifacts, large artifacts or test scratch. The receipt records
   `scope: backups`. Because the plan digest covers exactly what would be deleted, an apply must
   carry the same option as the plan it was listed from, or it is refused.
4. **Keep floor per series.** A backup named `backup-extra<N>-<stamp>` belongs to series
   `extra<N>`; every other backup belongs to the control database's series. `backup_keep_last`
   (and the minimum of one) applies to each series separately, and disk pressure never selects
   a series' floor. Every backup the old rule kept is still kept (a bundle among the newest
   *k* overall is among the newest *k* of its own series), so this only keeps more.
5. **Removing unrestorable backups, on request only.** `tessera retention plan|apply
   --remove-unrestorable` additionally lists, as `unrestorable_backup` deletions, backups that:
   are plain direct children of the backup root in the control database series; have a regular
   manifest file (`manifest.json` or `snapshot-manifest.json`), so a directory still being
   written without one is never listed; have had no modification or change anywhere under them
   for 24 hours; and whose **content** is wrong. Every verification failure is classified:
   - *content*, the only removable kind: the snapshot's digest or size does not match its
     manifest, SQLite's integrity or foreign-key check fails, the database file is malformed,
     the manifest's metadata does not match the database, an artifact object is missing
     (`FileNotFoundError`) or has the wrong size or digest, or the manifest's bytes do not
     parse (JSON or UTF-8);
   - *schema*, never removed: an intact backup taken at another schema version (older, after
     an upgrade, or newer, after a rollback). Restore refuses it only because this release holds
     a different schema; it is a rollback point. A manifest with a format version this release
     does not read, or with a different set of keys than its format requires, is checked
     before restore runs and counts here too: a newer release may write it. Likewise a
     manifest that parses but whose fields restore refuses without a parse error is never
     content; The plan and the verify sweep give it the
     reason "schema mismatch (not corruption)", the sweep lists it under `schema_mismatch`
     rather than `unrestorable`, and status reports its count separately;
   - *unknown*, never removed: any `OSError` (permission, I/O), a SQLite operational error
     (locked, cannot open), restore's size bound or time limit, an unsafe or unexpected
     layout, and anything else.
   Reasons carry restore's own fixed refusal text (for example "Backup changed while it was
   being verified."), never just an exception type. The candidate's digest is the identity
   fingerprint. Then:
   - the run (dry run or apply) is refused, with a receipt, unless at least two different kept
     control database backups (by backup id: copies of one backup count once) were verified
     restorable in that plan (the flag makes the plan verify every bundle, through the cache);
   - an apply re-hashes, without the cache, kept control database backups newest first until
     two different ones restore, and refuses the whole apply otherwise. **This full re-hash is
     what enforces the two-restorable rule at apply time; the plan digest does not cover what
     is kept** (item 7);
   - each removal re-checks the fingerprint, that restore still definitely rejects it and that
     it is still quiet, then checks the fingerprint again, and only then removes it (no symlink
     followed). Config copies kept beside it (`<name>-configs`) are left in place;
   - only a `manual` trigger may pass the option. The timer and the HTTP and MCP routes never
     do, so their plans never list such a deletion and their digests cannot apply one;
   - the plan digest differs with and without the option (item 7), so one listed without it
     cannot be applied with it, and the reverse.
6. **Table-size report.** `tessera db table-sizes --state-dir DIR [--top N]` is an offline,
   read-only report: for each table, its row count (cells on its leaf pages) and the bytes of
   its own pages and of its indexes, its share of the file, and the file's page size, page
   count and free pages. It uses SQLite's `dbstat`; without it, it reports row counts only and
   says so. Like `db compact --dry-run` it probes the maintenance lock without taking it (no
   lock file), opens the database `mode=ro` (and `immutable` for a WAL database without
   sidecars) with `query_only`, refuses while another connection is writing, and writes no
   receipt or any other file. It prints names and numbers only. The scan stops at a deadline
   (`--max-seconds`, default 900, at most 21600) through a SQLite progress handler, failing with
   nothing written. While it runs it holds a read transaction: on a rollback-journal database
   that is a shared lock, so a service started mid-scan cannot commit until the report ends or
   its deadline passes (the maintenance lock is only probed at the start, never held); on an
   `immutable` WAL read a writer that starts mid-scan is not blocked and only makes the numbers
   inexact.
7. **What the plan digest covers.** The digest is a hash of the policy digest, the
   `backups_only` and `remove_unrestorable` options, and, for each deletion, its kind, ref, size
   and digest (for an unrestorable backup, the identity fingerprint). It does not cover the
   kept set or verdict reasons. Rules about what survives (the keep floor, two restorable
   control database backups) are enforced by the full, uncached re-hashes right before the first
   deletion, not by the digest. Changing the digest's inputs invalidates any dry-run digest
   listed before this change; list the plan again.

## Consequences

- A retention cycle on an unchanged backup set reads manifests and fingerprints instead of
  every byte. An apply still fully hashes the keep floor and each bundle it deletes; with a
  keep floor of three large backups that remains the slowest step, by design.
- Corruption below the filesystem (the disk returning other bytes for an unchanged inode) is
  seen by planning and the sweep at most one verify interval later than before; deletion is
  never decided on it.
- The unrestorable removal is limited to the control database series and to content failures.
  An unrestorable backup of an extra state directory, an older- or newer-schema backup, and one
  that cannot be read are only reported; removing them needs an operator's explicit decision.
- The table-size report reads every page once, so it takes about as long as reading the file.
  It is not run by anything automatically.

## Tests

`tests/test_storage_retention_fast.py` (unchanged bundles are not re-hashed and a changed one
is; expiry; a damaged cache; the deletion guard re-hashes; the sweep and `--full`; the
backups-only plan never walks or lists artifacts and its digest is option-bound; the per-series
floor and disk pressure; the unrestorable option refuses with fewer than two restorable, is
digest-bound both ways, is manual-only, skips young, manifest-less and extra-series
directories, refuses a changed candidate or a kept bundle that rotted after the plan; an
older-schema bundle and a permission-denied bundle are never listed; each restore refusal's
classification; a symlink or non-direct-child candidate is refused; the removal's own two
fingerprint checks; copies of one backup count once; the digest binds the options and the
policy; a group- or world-writable cache file is ignored and a forged entry cannot cause a
deletion; CLI option checks) and `tests/test_db_table_sizes.py` (the report on a synthetic
database writes nothing, `--top`, refusal under the maintenance lock and under a writer, the
no-dbstat path, the deadline).

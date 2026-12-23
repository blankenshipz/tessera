# After an interrupted database maintenance command

This page says what `tessera db compact`, `tessera db trim-idempotency` and `tessera restore`
leave behind when they are killed or fail late, and what Tessera does about it. The commands
themselves are described in [recovery.md](recovery.md) and
[ADR 0114](decisions/0114-control-db-compaction.md).

## A killed compaction

`tessera db compact` writes a compacted copy next to the database and swaps it in with one
rename. The database is whole at every moment, but a process that is killed (`SIGKILL`, the
out-of-memory killer, a power cut) cannot clean up. In the state directory it can leave:

| File | Killed | What it is |
| --- | --- | --- |
| `.tessera.sqlite3.compact-<id>`, perhaps with `-wal`, `-shm` or `-journal` | before the swap | the copy that was never used |
| `.tessera.sqlite3.precompact-<id>`, same file as the database | just before the swap | a second name (hard link) of the live database |
| `.tessera.sqlite3.precompact-<id>`, a different file | after the swap | the previous database |

`<id>` is 16 lowercase hexadecimal digits. You do not need to remove these files by hand.

**The next compaction** removes all of them, under the exclusive maintenance lock and before its
usual checks, so their space is free again when it checks for room. Its result lists them in
`leftovers_removed`. If one of them is a previous database, the live database must first pass
an integrity check and a foreign key check.

**The next backup** removes only the second name of the live database, because that is the only
leftover that stops a backup. You do not have to stop the services: this works while
`tessera serve` runs, and in the scheduled backup. A compaction needs the maintenance lock
exclusively, so as long as a service, or the backup itself, holds the lock, no compaction can be
running and the second name can only come from a killed one.

**A dry run** (`tessera db compact --dry-run`) removes nothing and lists what it found in
`leftovers`. Its free-space check does not count the space the real run would get back.

The backup root can also hold the interrupted run's own backup: a complete `pre-compact-*`
bundle, which is a normal restorable backup, or an unfinished `.backup-bundle-*.partial`
directory. Neither gets in the way, and neither is removed by the next compaction or backup.

### What is still refused

- **A backup during a compaction or another exclusive maintenance run.** The second name may then
  belong to the running compaction, so it stays, and the backup refuses with
  `Recovery input must be a bounded regular file with one link.` Run the backup again when the
  maintenance run has finished. The same happens if the lock file `.maintenance.lock` cannot be
  used, for example because it is a symbolic link.
- **A hard link compaction did not make.** A link with any other name, in another directory, or
  owned by another user is never removed, and the database is refused until you remove it. If
  such a link exists beside a leftover, both are kept.
- **A live database that fails its checks.** Nothing is removed, and the message names the
  `.precompact-<id>` file. Keep it: it is the database from before the compaction. The
  `pre-compact-*` backup holds the same data.

Symbolic links, directories, files of another user and files with a similar but different name
are never treated as leftovers. Run maintenance commands as the user that owns the state
directory.

## A trim whose receipt cannot be written

`tessera db trim-idempotency --apply` commits its rows first and writes its receipt last. If the
receipt cannot be written (a full disk, for example), the trim still counts as done: the command
succeeds and prints its result with `"receipt_written": false` and the kind of error in
`receipt_error`. Save that output if you need the record. If the trim itself fails, its own error
is reported, whether or not the receipt could be written.

## A restore that runs out of time

`tessera restore` has a time limit. It is checked for the last time just before the restored
database and its owner header are put in place, so a restore that was completed is never reported
as failed. If the limit is exceeded, the destination has no `tessera.sqlite3` and no
`.restore-complete`; remove that directory, or choose a new one, before trying again.

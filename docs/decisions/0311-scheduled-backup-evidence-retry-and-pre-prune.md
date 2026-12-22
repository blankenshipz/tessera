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

### Amendment (Unreleased): the migration transition floor

A deploy that migrates the control database schema leaves only older-schema backups on disk:
its own pre-migration snapshot is the old schema by design, and so is every earlier bundle. The
platform floor counts current-schema backups only, so on a nearly full disk the scheduled pass
could not make room for the first current-schema backup and the disk-pressure prune could not
run either (both refused: live, 14 December, three 16 GB schema-96 bundles and a 16 GB
pre-migration snapshot after the step to schema 97, 7.5 GB free). In addition the verify cache
was keyed only by on-disk identity, so planning trusted a pre-migration verification that the
apply then refused (the plan kept bundles "restorable" that the apply rejected).

While fewer than `max(backup_min_restorable, 2)` current-schema control database backups verify
(for a manual run, fewer than 2), an older-schema one exists, and no current-schema control
database backup on disk fails verification, the floor is now the newest 2 (or
`backup_min_restorable`) distinct verified full `tessera backup` bundles, current-schema first,
then older-schema ones newest first, kept as `transition_floor`. Snapshots do not count toward
the two (owner decision, v0.150.1 review B-S2): a pre-migration snapshot holds the database
only, so it never satisfies or fills the floor; it is kept only as an extra rollback point
below. With fewer than two verified full bundles the transition does not apply and the strict
floor keeps every older-schema bundle and snapshot. An older-schema `tessera backup` bundle
counts only after a full integrity check that is separate from restore's strict validation
(`storage_retention_rollback`: known format (an integer, never a boolean) and manifest keys,
manifest numbers, id and digest shaped as restore requires, the declared files only, database
digest and size, SQLite opened under restore's defensive settings with `integrity_check` "ok"
and no `foreign_key_check` row, schema and event watermark against the manifest, every present
object's digest). A corrupt one is reported as
corruption and never counts; a newer schema never counts. Not checked for an older schema: the
older release's table shape, and that the manifest's `objects` match the database's artifact
placements (restore derives both from this release's tables). Only the control database series
gets this check: an extra series keeps restore's strict check, so its older-schema bundles are
never deleted (as before).

Exactly what the transition keeps, beside the floor, as `rollback_point` (each the newest one
that verifies; extras that never count toward the floor): (1) the newest pre-migration
snapshot; (2) separately, the newest full
`tessera backup` bundle of each older schema; a snapshot of that schema never stands in for
it, since it holds the database only; (3) every control database bundle as new as or newer
than the oldest floor bundle, ties and copies of one backup included. So the incident's disk,
three schema-96 bundles, the snapshot and then the first schema-97 backup, keeps under any
disk pressure at least the schema-97 backup and the newest schema-96 full bundle (the floor)
plus, until the first schema-97 backup verifies, the snapshot (an extra; after that the
scheduled room prune or, since the last amendment below, the disk-pressure pass may release
it); before
the first schema-97 backup the
floor is the two newest schema-96 full bundles, never the snapshot. With two full bundles older
snapshots are removed before any floor bundle; with one full bundle nothing older-schema is
removed. Right before the first deletion the floor is re-hashed (never from the
cache) and the apply is refused unless enough distinct full bundles verify (a snapshot in the
floor is not counted) and every deletion is
strictly older than all of them. The plan and the apply use the same comparison, so the plan
lists exactly what the apply accepts; a delete re-checks an older-schema bundle with the
rollback check only when its caller applies a transition plan. Receipts (retention run,
pressure, `room_prune`) carry `floor_mode: "transition"` and the floor's names, backup ids and
schemas.

A current-schema backup that rots must not silently weaken the floor. So while any
current-schema control database bundle on disk fails verification with a content failure
(corruption: a digest, integrity or metadata mismatch) or is incomplete (its database file
missing, not a regular file or unreadable; review n5), the transition is not used: the strict
floor stays (which never deletes an older-schema full bundle) and the receipts (retention run,
pressure, and the scheduled pass's `room_prune`, also when it deletes nothing) carry
`transition_blocked` with a plain reason. The pressure pass then refuses
(`disk_pressure_prune_refused` as before) until the scheduled pass quarantines the rotten bundle
(after 24 quiet hours) or an operator removes it. With `backup_quarantine: false` there is no
automatic exit: the block stays on every pass until an operator removes or replaces the bundle.
A read or time-limit failure of a bundle whose files are present and readable (for example a
paced 16 GB read hitting the verification time limit) does not block: the bundle is kept, not
counted, and the receipts carry `transition_unchecked` with a plain reason. This is the safer
of the two options the review offered: entering the transition with the pins above would also
keep the older full bundles, but would still treat one bit-rot as a migration. Within one pass
every verdict, failures included, is remembered, so a corrupt bundle is read in full at most
once per pass.

Room for the second current-schema backup. The pins above hold until the strict floor is met,
which needs a second current-schema backup. The scheduled pass's room prune, and only it (a
timer pass: never the pressure pass, a manual scheduled pass, a manual apply, the CLI or the
post-backup prune; `storage_retention.run` refuses `release_room_pin` for any other trigger,
with `disk_pressure`, `remove_unrestorable` or a run that is not backups-only; review n6), may
release the pin of an older full bundle strictly older than the floor (in practice the newest
full bundle of a second, older schema) when the floor holds a verified current-schema backup:
the floor's two full bundles, the current one and the newest older full one, always remain. It
never releases a floor bundle. Deletions stay oldest first and only until the new backup fits;
right before deleting, apply re-hashes the floor (never from the cache) and refuses unless at
least two distinct full bundles verify and they include a current-schema backup. The deletion
carries the reason `older_full_for_room` and the receipts `pin_released: "older_full_for_room"`
with a plain, path-free reason.

Releasing the pre-migration snapshot for room (owner decision, diskfix-1215, review R3: the
platform manages its own disk). Under B-S2 the garage disk (two ~17 GB schema-96 full bundles,
the 16 GB snapshot, 7.5 GB free, 22.4-22.7 GB needed) had nothing removable: the floor was
exactly the two full bundles. (The disk-pressure pass may since release it too: "the
disk-pressure pass may release the snapshot" below.) The same room prune may now release the newest pre-migration
snapshot, as a last resort, only when all of these hold:
(a) at least two distinct verified FULL bundles form the transition floor and remain after the
deletion (current-schema or older-schema full bundles; a snapshot never counts); apply
re-hashes them, never from the cache, with the floor's integrity checks;
(b) every current-schema control database bundle on disk verifies (plan: none failed or was
unchecked; apply: each re-hashed, never from the cache); a corrupt or incomplete one keeps the
transition blocked as above;
(c) nothing is live: the scheduled pass's own live-work reader (`Deps.live`, else
`storage_retention_pacing.live_work`: an unexpired execution lease or a Salad attempt in a
route phase; unreadable counts as live) reads false before the first deletion and again right
before the snapshot's; otherwise the apply is refused (or the snapshot's deletion skipped) and
`room_prune` carries `snapshot_release_deferred_live` with a plain reason; a later quiet pass
releases it. The scheduled pass decides the first check itself before the apply, so a deferred
hourly retry writes no retention receipt, and the backup is refused with reason
`room_prune_deferred_live` (retried like any refusal), not a bare `disk_insufficient` (review
n11). (Superseded by the GB-74 amendment below: the snapshot is now released only in a plan
that deletes nothing else, and apply deletes it last, skipping it when any other deletion
failed; the earlier snapshot-first order and `kept_with_deferred_snapshot`, review n13, are
gone.) A small
window remains after the second check: `delete_backup` re-verifies (re-hashes) the snapshot
before hiding it, so work that starts during that hash is not seen; no lock closes this window
today;
(d) the room needs it: the plan selects it only after everything else that may go (older
bundles below the floor, unpinned extras), and only when taking it then makes room; it is never
taken when the other deletions already make room, nor when even it would not (narrowed by the
GB-74 amendment below: never together with any other deletion).
With fewer than two verified full bundles (one full bundle, a corrupt one, a newer-schema or
unknown-format one) the transition does not apply, nothing is deleted and `room_prune` carries
`snapshot_release_refused` with a plain reason. A rotted snapshot is never released or counted
(it fails its check and is skipped). The release overrides the snapshot's `rollback_point` and
keep-last slot (it is the newest main-series bundle), never a floor bundle. The receipt
(retention run and `room_prune`) carries, only once the snapshot is really gone,
`pin_released: "snapshot_for_room"`, a plain path-free reason, `kept_full` (the floor's full
bundles: names and schemas) and `released_snapshot` (name and size). The deletion carries the
reasons `disk_pressure` and `snapshot_for_room`.

After the transition (the strict floor of `backup_min_restorable` current-schema backups
verifies) the pins end for room: the same room prune may take, oldest first and only as much as
the new backup needs (read against the room reader), older-schema full bundles kept as rollback
points (`pin_released: "older_full_for_room"`; deleted with the rollback integrity check) and
then current-schema backups older than the strict floor, whatever keeps them otherwise
(keep-last, keep-daily; owner decision diskfix-1215 S1: `pin_released:
"current_beyond_floor_for_room"`). The floor is the newest `backup_min_restorable` (at least
two) verified current-schema backups; they are never taken, and a released current backup is
strictly older than every one of them (never a copy of one), so the newest current backup always
stays. A current backup is released only while every current-schema backup on disk verifies (a
corrupt, incomplete or unreadable one blocks it, as before), and nothing is taken when even
these releases would not make room. Right before deleting, the strict apply guard re-hashes the
newest kept current-schema backups (never from the cache) and refuses if any of them fails or
fewer than the floor verify, or if a released one is not older than all of them. These
releases do not wait for live work: ordinary disk pressure never did, and only the
pre-migration snapshot is held for it. The receipt carries `pin_released` (`older_full_for_room`
when one was taken, else `current_beyond_floor_for_room`) with a plain reason, `kept_full` (the
re-hashed floor: names and schemas; review n9) and, once each is gone, `released_current`
(names and sizes). A pre-migration snapshot still present then is not released by it.

End state on the garage disk (timer passes, the default policy and `backup_keep_last` 2 /
`backup_keep_daily` 7; tested at scaled sizes): pass 1 releases the snapshot (floor: the two
schema-96 full bundles) and writes schema-97 backup A; pass 2 removes the older schema-96 full
bundle (older than the floor of A and the newer schema-96 full bundle; no pin release) and
writes B; pass 3 (A and B verify: strict floor) removes the remaining schema-96 full bundle for
room and writes C. At least two verified full bundles remain after every pass. Operator-facing
consequence: once the snapshot is released, rolling back to the pre-migration state is only
possible from the older full bundles (with the older release's restore), and once those are
gone, not from this disk at all; to keep the snapshot, copy it off the disk before the first
scheduled pass after a migrating deploy. With `backup_keep_last` 3 or more the older full
bundles stay inside keep-last, so after the snapshot's release and backup A the second current
backup waits (`disk_insufficient`) until the operator lowers it or frees room. Steady state
after pass 3 (current-schema backups only): ordinary disk pressure reads real free space, so
without the release above the default policy could not take a fourth backup (review S1). With
it, pass 4 and every later pass removes the oldest current backup beyond the floor of two, only
as much as the new backup needs, and writes the next one, under the default policy and the
garage policy (`backup_keep_last` 2, `backup_keep_daily` 7), hourly or daily (tested at scaled
sizes through pass 7; at a daily cadence the garage policy's post-backup thinning already
leaves room). Sustained backups need room on the disk for roughly 2 x the database size (the
floor) plus one backup's room for the new one (about 22-23 GB on the garage); with less, every
pass is refused `disk_insufficient` and nothing is deleted.

Keep-last and daily thinning in the transition. `backup_keep_last` counts the control database
series newest first. The garage policy is `backup_keep_last` 2, `backup_keep_daily` 7,
`backup_min_restorable` 2 (default): keep-last 2 covers the floor only, and a `keep_daily` keep
is not a pin (disk pressure and the room prune may take it), so daily thinning never holds the
older full bundles there.

The scheduled pass's room prune always passes a free-space reader that reads "below
`disk_free_min_bytes`" exactly while the new backup does not fit; a plan reads it only when it
is a transition plan, and for the room releases above (any other selection reads real
free space), so it removes the oldest removable bundles until there is room and no more; and
a timer pass is due again `RETRY_AFTER` (1 hour) after any attempt while no current-schema
bundle is on disk (an
over-cap refusal excepted), instead of waiting out the interval. Once enough current-schema
backups verify, the strict floor applies again unchanged (older-schema full bundles are then
never deleted by it, except by the room prune's releases above). Verify cache
entries now record the kind of check and the
release's schema and backup format versions; entries without them (earlier files) are never
honoured. Downgrade caveat: v0.150.0 ignores the new `tag` field, so after a code rollback to
it a `rollback`-tagged entry would read as a strict verification in planning and the plan/apply
mismatch of the incident could recur until the cache entry ages out or the file is removed
(`tessera retention verify` re-hashes); it is never a deletion risk, since apply never reads the
cache. Tests: `tests/test_storage_retention_transition.py`.

### Amendment (Unreleased, GB-74): a superseded rollback point is released for room

Live, 17 December (v0.150.2, schema 98; 232 GiB disk, 6.3 GB free, `backup_keep_last` 2,
`backup_keep_daily` 7, `disk_free_min_bytes` 32 GiB): the 97 -> 98 deploy arrived before the
96 -> 97 transition had ended. On disk: the deploy's pre-migration snapshot (schema 97,
16.2 GB), two schema-97 full bundles (17.4 GB each, the transition floor), and a schema-96 full
bundle (17.4 GB) pinned as the newest full bundle of its schema. The plan freed nothing, the
pressure pass refused (`nothing_removable_above_floor`, 12 repeats) and the scheduled backup was
refused (`disk_insufficient`: 22.8 GB needed). No schema-98 backup could ever be taken, so the
transition could never end and nothing could ever be freed.

Two causes, both fixed here; no policy value, cap or floor is changed.

1. The pin of an older schema's newest full bundle ended only once a current-schema backup
   existed, which is exactly what could not be made. Now the scheduled pass's room prune (a
   timer pass only, under the same `release_room_pin` restrictions as the other releases: never
   the pressure pass, a manual pass, a manual apply or the CLI) may also take a superseded older
   full bundle: a full `tessera backup` bundle, kept only by that pin, strictly older than every
   floor bundle and of a schema older than every floor bundle's. The floor's two verified full
   bundles are then both newer rollback points than it. It stays pinned (`rollback_point`) in
   every plan and is taken only when the room needs it and taking it helps, oldest first, so
   it is selected before the pre-migration snapshot (which then stays, below). Right before deleting, apply re-hashes the floor (never
   from the cache) and refuses unless at least two distinct full bundles verify, the deletion is
   strictly older than all of them, and it is a full bundle of a schema older than every one of
   theirs. The deletion carries the reasons `disk_pressure` and `superseded_rollback_for_room`;
   the receipts (retention run, `room_prune`) carry `pin_released:
   "superseded_rollback_for_room"` with a plain, path-free reason, `kept_full` (the floor) and,
   once each is gone, `released_superseded` (names and sizes).
2. The room prune's free-space reader read real free space whenever `disk_free_min_bytes` was
   larger than the new backup's requirement (32 GiB against 22.8 GB here). The room prune then
   aimed at the whole threshold instead of the backup's room: it took more than the backup
   needed (on this disk the snapshot as well as the schema-96 bundle) and, because a room
   release is never taken when it cannot reach the target, released nothing when its releases
   could not reach 32 GiB (the snapshot alone before this change; the last schema-97 bundle two
   backups later). While the backup does not fit the reader now reads real free space shifted so
   that it reaches the threshold exactly when the requirement is free, as the amendment above
   already described ("until there is room and no more"). Relieving real disk pressure beyond
   that stays with the post-backup prune and the disk-pressure pass, which read real free space.
   The room prune's target is the requirement plus a fixed 512 MiB headroom
   (`ROOM_HEADROOM_BYTES`), since a deletion may free slightly less than its recorded size, and
   the reader returns that shifted value at every free space (no jump back to real free space
   when free space rises between the room check and the plan). The backup's own admission
   requirement is unchanged: the estimate plus the larger of 10 % + the backup margin and
   `disk_warn_free_bytes`.
3. The pre-migration snapshot is never released in the same pass as any other deletion (owner
   rule: the current release's rollback point is kept whenever possible). When a room plan
   would need other releases and the snapshot together, it takes only the others in that pass
   (even though they alone do not make room; the backup is then refused `disk_insufficient`)
   and the snapshot stays. Should a plan ever list the snapshot beside other deletions, apply
   deletes it last and skips it when any other deletion failed (receipt
   `kept_snapshot_after_failure`): a held or rotted co-deletion no longer leaves the rollback
   point gone with no room made.
4. Round 3 (owner decision on the confirmation's S1): the snapshot is released for room only
   while the verified transition floor holds a full bundle of this release's schema, the
   condition the older-full release (`older_full_for_room`) already requires. Before that the
   plan never offers it (the plan notes "the pre-migration snapshot is kept: no verified full
   backup of this release's schema exists yet", receipt `snapshot_release_refused`); when the
   other room releases fall short the pass deletes nothing further and the backup is refused
   `disk_insufficient` on every tick until the operator frees room. Apply re-hashes the floor
   and refuses the snapshot without a verified current-schema full bundle, before the first
   deletion and again right before the snapshot when other deletions went first.

Floor bundles of an older schema are rollback points for the previous release: they count
toward the transition floor after the rollback integrity check, but this release's restore
rejects them and `retention verify` lists them as schema mismatch.

When the snapshot can still be released for room, all of: a timer pass's room prune (never a
manual pass, a manual apply or the CLI; the pressure pass has its own release, amendment
below); the migration transition (no strict floor
of `min_current_main` verified current-schema bundles yet), with at least two distinct verified
full bundles in the floor, one of them of this release's schema (item 4), and every
current-schema bundle verifying; nothing live; the backup
does not fit; the plan deletes nothing else (no superseded bundle, older full bundle below the
floor, older snapshot or other deletion is available); and the snapshot alone brings free
space to the requirement plus the headroom. Once the strict floor holds it is never released.

Considered and not done:
- Counting the deploy's services-stopped pre-migration backup toward the floor. It is a
  database-only snapshot, so two snapshots-or-bundles would not be two restorable full backups
  (owner decision B-S2 stands). When a deploy's backup is a full bundle it already is the
  newest floor member. The snapshot stays what it was: an extra rollback point kept beside the
  floor.
- Ending the older schema's pin in every plan. The pressure pass would then delete the bundle
  under pressure even when that makes no room for a backup. The release stays with the one pass
  that needs the room.
- Lowering the backup's requirement or any threshold.

What holds: at least two distinct verified full bundles remain after every deletion (the floor
is never a candidate and is re-hashed before the first deletion); the newest backup is never
taken by this release (a superseded bundle is strictly older than the whole floor); a bundle a
restore holds is not removed (`bundle_hold`, unchanged); the plan/apply digest check is
unchanged; the superseded release is not available to a manual plan, a manual pass or the
pressure pass.
The deploy's pre-migration snapshot is not taken on this disk at any step at the live sizes.
The earlier last-resort release of that snapshot (owner decision diskfix-1215, above) still
exists, narrowed by items 3 and 4: it never shares a pass with another deletion and never goes
before a current-schema full backup verifies.

How close the garage is to that last resort (tested): on tick 1 the schema-96 bundle alone
makes room while free space is at least the requirement + 512 MiB - 17.36 GB, about 5.97 GB
(live: 6.29 GB). Below that, tick 1 deletes nothing and the backup is refused
`disk_insufficient`; so does every later tick (item 4: no schema-98 backup exists, so the
snapshot is never offered) until the operator frees room (tested at 1 byte short of the
requirement and at 0.9 GB less free, three ticks). On day
2 the state is still the transition (snapshot, A, the newer schema-97 bundle, which is a floor
member); B fits while the estimate grows by at most about 0.85 GB. Above that the snapshot is
the only release on offer and is released alone, then B is written (tested at +0.9 GB). From
day 3 the strict floor holds and the snapshot is never released.

On the garage disk (tested with the live plan's six backups, their sizes and the live free
space, `tests/test_storage_retention_superseded.py`; a tick is the scheduled pass followed by
the pressure pass): tick 1 releases the schema-96 bundle only (23.65 GB free), writes the first
schema-98 backup, and its post-backup prune removes the older schema-97 bundle under ordinary
disk pressure (older than the new floor of the schema-98 backup and the newer schema-97
bundle). Hours 2-24 do nothing. A day later the second schema-98 backup fits without a release
and the strict floor holds. On day 3 the last schema-97 bundle goes for room
(`older_full_for_room`); from then on each daily backup is followed by the removal of the
oldest schema-98 backup beyond the floor of two. Steady state: the snapshot plus the two newest
schema-98 backups, about 23.6 GB free.

Limits that remain (capacity, not changed here): with the snapshot and two backups on disk the
32 GiB `disk_free_min_bytes` cannot be reached, so the pressure pass keeps reporting
`nothing_removable_above_floor`; and the steady state leaves about 0.8 GB more than the next
backup needs, a margin that shrinks by three times any growth of the database. Once the strict
floor holds (day 3 on), past that margin the scheduled backup is refused `disk_insufficient` and
nothing is deleted, until the operator frees room or changes the policy; a tick-1 shortfall
does the same (item 4); only on day 2 (a schema-98 backup in the floor) can a shortfall
release the snapshot alone as described above.

### Amendment (Unreleased): the disk-pressure pass may release the snapshot

On 21 December a migrating deploy (100 -> 102) left the garage disk with one schema-102 full
backup, one schema-100 full backup and the deploy's 16.9 GB pre-migration snapshot, at 18.1 GB
free against a 34.36 GB `disk_free_min_bytes`. The next backup fitted, so no room prune ran; the
pressure pass could only report `nothing_removable_above_floor`, because the snapshot's one
release belonged to the room prune. An operator removed it by hand.

The disk-pressure pass (ADR 0289), and no other caller, may now release the newest
pre-migration snapshot through a flag of its own, `pressure_snapshot_release`. `release_room_pin`
stays refused together with `disk_pressure`: older full bundles (`older_full_for_room`,
`superseded_rollback_for_room`) and current-schema backups (`current_beyond_floor_for_room`)
remain room-prune releases only. All of these must hold:

1. a backups-only timer apply with `disk_pressure`, enabled by the policy, with free space read
   again at apply still below `disk_free_min_bytes`;
2. the plan is a migration transition plan;
3. the transition floor holds at least two distinct verified FULL bundles (a snapshot never
   counts);
4. at least one of them is of this release's schema;
5. every current-schema control database bundle on disk verifies (none corrupt or unchecked);
6. the target is the newest verified pre-migration snapshot, of the control series, of a schema
   not newer than this release, and not a floor bundle;
7. the plan deletes nothing else: ordinary disk-pressure deletions go first and the snapshot
   waits for a later tick;
8. nothing is live, read before the plan is applied and again right before the deletion;
   unreadable counts as live. This has no time bound, unlike `pressure_defer_max_minutes`, and
   holds below `disk_warn_free_bytes` too;
9. apply re-hashes the floor and every current-schema bundle (never from the cache), and the
   deletion re-verifies the snapshot.

Partial relief is allowed (owner decision): unlike the room prune, the release does not have to
reach the threshold, as ordinary disk-pressure deletions do not. The cost is that the rollback
point may go while `disk_pressure_prune_refused` is still raised on later ticks.

Receipts: the pressure receipt and its retention receipt carry `pin_released:
"snapshot_for_room"` with a reason that names disk pressure, `kept_full` and
`released_snapshot`. While work is live the pressure receipt is `refused` /
`snapshot_release_deferred_live` with `snapshot_release_deferred`; no retention receipt is
written and repeats fold. `snapshot_release_refused` says why a snapshot had to stay (fewer than
two verified full backups, or none of this release's schema).

This changes the GB-74 end state above: on that disk the pressure pass releases the snapshot one
hour after the first schema-98 backup, which brings free space back above the 32 GiB threshold.
The steady state is then the two newest schema-98 backups without the snapshot.

Operator consequence: after the release, rolling back to the state before the migration is only
possible from the kept full bundles (an older-schema one with the older release's restore). To
keep the snapshot, copy it off the disk. A snapshot directory that holds only a manifest never
verifies: it is reported as skipped, never counted, never released and not cleaned up
automatically. The deploy, the pre-write prune, the post-backup prune, manual and agent runs and
the `auto_apply` tick are unchanged and never release the snapshot under pressure. Tests:
`tests/test_storage_retention_pressure_snapshot.py`.

## Consequences

Safety: outside the migration transition the floor never drops below two verified
current-schema backups that exist before the new one; in the transition (amendment above) it
never drops below two distinct verified FULL backups of the current or an older schema (never
deleting the last one; snapshots do not count toward the two: a pre-migration snapshot never
satisfies or fills the floor and is only an extra), plus, as extras, the newest pre-migration
snapshot and the newest full bundle of each older schema (released only by a timer pass's room
prune, or for the snapshot also by the disk-pressure pass: such a full bundle when older than the floor while a verified current-schema backup and
another verified full backup remain; the snapshot as a last resort while at least two
verified full bundles remain, one of them of this release's schema, every current-schema backup verifies and nothing is live; after
the transition, older-schema full bundles and then current-schema backups older than the
strict floor, for room only), and it is not entered
while a current-schema backup on disk is corrupt or incomplete. The cost of the snapshot
release: after it, rollback to the pre-migration state is only to the older full bundles (with
the older release), and the deploy's rollback snapshot is gone unless the operator copied it
off; with `backup_keep_last` 3 or more the second current-schema backup may still wait for the
operator (`disk_insufficient`); after the transition the room prune keeps only the floor of
current backups when room is short, so keep-last and keep-daily beyond the floor yield to the
next backup; sustained backups need roughly 2 x the database size plus one backup's room (about
22-23 GB on the garage) on the disk;
evidence is bounded to one directory and always yields to room for a real backup; the retry is
one extra attempt per pass and never repeats refusals; a deferral is bounded by an alert; no
receipt, sidecar or log line carries a path or row content. A bundle that fails fresh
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

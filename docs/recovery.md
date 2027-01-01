# Local control-state backup and held recovery

## Which procedure do I need?

| Situation | Use | What it covers |
|---|---|---|
| Keep or inspect a copy of the control database and its project objects | `tessera backup`, `tessera restore` ([below](#control-plane-backup-and-restore)), or [scheduled backups](#scheduled-backups-retention-and-disk-guard) | The control database and local project objects. A restore is a held copy for inspection, not a running service |
| A deploy went wrong and the previous release must run again | `tessera deploy-rollback` with the deploy's receipt ([deploy upgrade](deploy-upgrade.md)) | The pre-migration snapshot and the config copies of that deploy. After a deploy that only took a checkpoint the database needs no restore: start the previous release |
| The backup disk is filling up, or old backups must go | [Retention](#retention-of-backups-and-unreferenced-artifacts) and the [disk-pressure prune](#disk-pressure-prune-on-every-tick) | Old backups above the restorable floor. It never restores anything |
| Dated rows, raw downloads or cuts must survive losing the disk | [`research_data_backup backup` and `restore-check`](#research-data-backup-and-restore-check) | The research `data_root`. No control backup holds it |
| Guardian, agent, approver or A2A state must survive losing the disk | [`sidecar_state_backup backup` and `verify`](#sidecar-state-backup) | The SQLite and JSON Lines files you list. No control backup holds them |

A full recovery plan needs the control backup, the research data backup and the sidecar backup.
They are taken separately, so they are not one instant.

## Control-plane backup and restore

Tessera supports consistent local SQLite control-state backups. Recovery
preserves history for inspection; it does not provide operational failover.

Local filesystem project objects are outside SQLite. Current backups
use a versioned bundle when a committed local object exists: one SQLite snapshot,
the exact referenced object bytes, and a declaration of their custody/retention
metadata and SQLite-only legacy artifacts. Object namespaces and keys are verified
against the snapshot, then their regular-file size and SHA-256 are checked before
publication and again during restore. A deleted object is declared as unavailable;
it is never fabricated. A missing, corrupt, substituted, or unsafe required object
fails the backup or restore closed. Retention metadata records manual tombstones,
deletion intent, activity, and degraded/missing-object incidents; it never starts
deletion automatically.

Create a backup while the local control service is running:

```sh
uv run --locked tessera backup --state-dir .tessera --output /safe/place/tessera-backup
```

`--output` must name a new directory. Tessera creates it privately. SQLite-only
backups retain the original `snapshot.sqlite3` and `manifest.json` layout. A bundle
with local project objects additionally contains private `objects/` bytes and a
format-v2 manifest. SQLite's online backup API makes one consistent point-in-time
copy while the source may continue to accept work. It includes control records and
retained SQLite BLOBs, artifact manifests, custody/retention metadata, research
links, upload state, labbook history, and execution/accounting history. It does not
copy `owner.header`, SQLite journals, provider jobs, or runtime journals outside the
control database.

The manifest records the backup ID, time, schema version, event watermark, snapshot
size, and SHA-256 digest. Bundle manifests additionally declare every external
object and every SQLite-only legacy artifact. Backup validates integrity and foreign
keys before publishing the manifest. The total bundle limit is 1 GiB by default;
an operator raises it for one command with `--max-backup-bytes N` (at most 64 GiB) on
`tessera backup`, and a restore needs a bound that covers the backup. The default is
never raised implicitly, and a refusal names the setting. The deadline is 30 seconds per
started GiB of the bound. These, the 4,096-object limit and the 16 MiB per-object limit
are cooperative limits; an in-progress kernel I/O operation cannot be preempted. A failed
attempt leaves nothing under the output name: the bundle is written to a hidden sibling
directory and renamed once it is complete.

Objects kept by a remote storage provider are recorded by reference, not copied. Such a
format-v3 bundle declares, per provider kind, how many references the snapshot holds, their
total size and a digest of them. Retention lists, verifies, keeps and prunes formats 1, 2 and 3
alike, without contacting the provider.

Restore only into an absent destination:

```sh
uv run --locked tessera restore --backup /safe/place/tessera-backup --state-dir /safe/place/tessera-restored
```

Restore rejects incomplete, altered, unsupported, symlinked, hard-linked, FIFO, or
unsafe inputs and refuses existing destinations. It validates the copied snapshot,
the bundle declaration, and all required external object hashes before publishing
the new database. The destination receives a new private `owner.header`; its token
is not printed. Every restored principal and credential is revoked, including prior
owner, human-session, control-agent, and worker credentials.

Schema validation admits only the exact trusted bootstrap definitions, including
the cancellation fence trigger for the Kubernetes dispatch ledger. An added,
removed, renamed, or altered trigger is rejected before restore authority fencing;
recovery never permits arbitrary backup-supplied executable schema.

The restored database enters permanent `held_restore`. Its fresh owner can read APIs
and the desktop can show recovered history, but every mutation and replay is refused.
There is no CLI, API, or desktop resume/clear-hold operation. `GET /recovery` reports
restore lineage, watermark, unresolved grant metadata, and the hold. Its `promotion`
contract is deliberately non-executable: `supported` is always `false`, and the only
permitted path is `manual_fenced_rebuild_only`. A replacement active service requires
an operator to fence the original writer, reconcile recorded external operations,
enroll fresh identities, and obtain fresh human authority. Tessera has no restore
promotion command and a held copy cannot be relabelled active.

Held database bytes are never changed for denials or backup health. Those operational
records use a separate sibling sink and are labeled as such in operator observability;
if that sink is unavailable, Tessera reports the recording failure without changing
the held source.

Restore does not stop or fence the original control service, workers, or provider
jobs. The original branch is unfenced and post-backup activity is unknown to the
restored copy. Historical grants, leases, observations, reservations, settlements,
and accounting remain records; they do not prove provider termination or reconciled
spend. The held copy has no dispatch, lease-renewal, replay, or cleanup authority.
Reconcile external operations before considering replacement work.

## Compacting the control database

SQLite never shrinks its file when rows are deleted (retention and maintenance free pages that
are reused later, not returned to the disk). To give the space back, stop `tessera serve`, the
Salad campaign executor (`tessera-salad-executor`) and anything else that keeps the control
database open, and run (ADR 0114):

```sh
uv run --locked tessera db compact --state-dir .tessera --dry-run   # checks only, writes nothing (it cannot prove nothing else has the database open; a real run does)
uv run --locked tessera db compact --state-dir .tessera [--backup-root /safe/place] [--min-free-bytes N]
```

To see which tables take the space first, run the read-only report on the stopped database
(it writes nothing, not even a lock file; ADR 0271):

```sh
uv run --locked tessera db table-sizes --state-dir .tessera [--top 20] [--max-seconds 900]
```

It reads every page once and holds a read lock while it does, so keep services stopped until
it finishes; it stops itself at `--max-seconds`.

Preconditions, all checked before anything is written: the maintenance lock
(`<state-dir>/.maintenance.lock`) is free; the database is at the current schema (run
`tessera migrate` first if not), is not a held restore and not a symbolic link; a backup root
exists (the `backup_root` in `storage-retention.json`, or `--backup-root`); and free disk is enough
on the state directory's filesystem (at least `--min-free-bytes`, default 8 GiB, and room for a
copy) and on the backup root's (a copy of the database plus 1 GiB).

What the lock enforces, exactly: `tessera serve` and `tessera-salad-executor` (also with
`--once`) hold the lock shared for their whole life, so compaction refuses while either runs, and
either refuses to start (exit 1) while a compaction runs. No other process takes it. Short-lived
commands that open the database directly (`tessera migrate`, `backup`, `restore`, `retention`, the
executor enrollment renewal timer) are covered by the writer guard instead: compaction holds a
`BEGIN IMMEDIATE` write transaction on the source through verification and the swap and re-checks
the source's fingerprint before swapping, so such a writer fails with a busy error and loses
nothing. A long-lived process that opens the database without the lock is not protected; stop it
first.

The run builds a compacted copy with `VACUUM INTO` beside the database, verifies it (integrity and
foreign-key checks, per-table row counts, `schema_meta`, `control_recovery`, the event cursor),
writes the previous database as an ordinary backup bundle under the backup root
(`pre-compact-<UTC timestamp>-<id>`), swaps the file atomically and verifies again; if that
fails it puts the old file back. It prints the receipt as JSON and writes it to
`<state-dir>/db-compact/<UTC timestamp>-<run_id>.json`. Fields include `status` (`compacted`;
`dry_run` for a dry run), `bytes_before`, `bytes_after`, `bytes_reclaimed`, `page_size`,
`page_count_before`, `page_count_after`, `freelist_pages_before`, `tables` (rows per table),
`duration_seconds`, `free_disk_bytes` and `required_free_bytes` (and the `backup_` equivalents),
and `backup` (`path`, `backup_id`, `sha256`, `size`, `registered_with_retention`). It is a file,
not a control-database event.

To roll back after a successful run, stop the service and restore the kept bundle with the usual
`tessera restore --backup <bundle>`. When the bundle is under the retention policy's
`backup_root`, storage retention lists, keeps and ages it like any other backup; with a different
`--backup-root` it is restorable but retention does not manage it.

`GET /operator/health` reports a `database` object (freelist statistics) and raises a
`db_compaction_recommended` warning when the reclaimable space is at least 64 MiB and at least
25% of the file. The alert only recommends; nothing compacts on its own.

## Control database journal mode (WAL switch)

The control database is in rollback-journal mode (`delete`) unless switched. In that mode one
long read transaction parks every writer at commit; in WAL mode it does not. In rollback-journal
mode each control-plane thread, including the readiness probe, reuses its SQLite connections.
An idle connection keeps its parsed schema and prepared statements, about 3 to 4 MiB with the
current schema, and gives its page cache back. At most 3 connections per thread and 64 in total
stay idle, so the control plane can use up to about 250 MiB for them when many threads are active.
No authorization result is kept: credentials and authorization are still read from the database on
every request. A plain read nested in a thread's open read snapshot shares
that snapshot, so it cannot block against a waiting writer until the 45 s lock wait ends. In WAL
mode connections are not reused and nested reads are not shared.

The mode is stored in the database file; no service changes it. To switch, stop `tessera serve`, the Salad executor
and anything else that opens the database, then (ADR 0268):

```sh
uv run --locked tessera db journal-mode --state-dir .tessera --to wal --dry-run   # checks only, writes nothing
uv run --locked tessera db journal-mode --state-dir .tessera --to wal             # or --to delete to switch back
uv run --locked tessera db checkpoint --state-dir .tessera                        # fold a leftover WAL in (after a crash)
```

The switch takes the maintenance lock exclusively, refuses while any other connection is open,
folds any WAL into the database, switches, and checks that the file header records the new mode
and that no `-wal`, `-shm` or `-journal` file remains (exit 1 if one does). Each run leaves a
receipt under `<state-dir>/db-journal-mode/`. It is a header change plus a checkpoint, so it
does not grow with the database size.

In WAL mode every control connection checkpoints automatically and truncates the WAL back to
64 MiB once no reader needs it; a long reader lets it grow by what is written meanwhile, and
`sqlite_wal_large` is logged when it passes 1 GiB. `tessera serve` and the executor checkpoint
as they stop. `deploy-upgrade`'s services-stopped backup refuses when a WAL still holds frames;
run `tessera db checkpoint` and retry. Backups are always written in rollback-journal mode, so a
restored database is in `delete` mode until it is switched again. With a Salad route width above
four, `tessera serve` and the executor refuse to start (`salad_width_needs_wal`) on a new or
restored database until it is switched to WAL (ADR 0349). Read-only tools leave empty
`-wal`/`-shm` files next to a WAL database; they hold no data, and the checkpoint removes them.
Rollback: stop services, `tessera db journal-mode --to delete`, start.

## Stale local-pilot workers and expired reservations

`GET /operator/health` distinguishes an unavailable budget caused entirely by
unattempted authority (`resource_budget_unattempted_authority_reserved`) from
settled or attempted exposure (`resource_budget_exhausted`). Both block new
authority; the former is not evidence of provider spend or a completed attempt.
The projection retains any held amount that cannot be matched to an unresolved
grant as unattributed exposure and does not clear it.

For an owner-confirmed stale local worker, use
`POST /workers/{worker_id}/retire-stale` with an idempotency key and the current
worker revision. The endpoint refuses a fresh or invalid heartbeat. It records a
normal retirement event, revokes the worker credential, and retains the registry,
grant, lease, and audit history. It does not delete a workload, infer provider
termination, release budget, or create replacement authority. Journaled operations
remain fenced for separately authenticated recovery reconciliation.

An owner may use `POST /execution-grants/{grant_id}/reconcile-expired-unattempted`
with the current grant revision only after the grant is expired and only when the
control record has neither an execution lease nor an external-operation intent.
It records zero settlement and releases that reservation without claiming provider
termination. A lease or operation intent, including one without a receipt, blocks
this shortcut: use grant cancellation and the evidence-based recovery path instead.
These actions are local control-record changes; they do not contact a provider.

If restore fails, Tessera leaves its private incomplete destination in place rather
than deleting a path that may contain evidence. Do not reuse it as a restore target.
Expected CLI failures return status 1 with a concise stderr message and no success
output. Successful restore prints only the database and credential-file paths.

Recovery does not bootstrap or attach Kubernetes targets, reapply provisioning, or
re-materialize credentials. Any future reconciliation uses the explicitly recorded
target identity and fresh human authorization; it must not use an ambient context
or automatically destroy resources.

## Salad attempts lost at start-up or on the custody channel

Since ADR 0315 these are retried by the campaign itself; no operator action is needed and no
attempt should be resubmitted by hand:

- A runtime that failed `custody / identity_timeout` before any custody work is
  `infra_salad_exit_before_custody` (start-up pool) whichever stop reached the guardian first,
  including control's lease fence. Its live check ends once the group reads stopped with zero
  instances twice (`stop_tail_ended: runtime_failed_before_custody_provider_stopped`) instead of
  holding the route to the window.
- A container that never makes a custody call is retried whether the guardian stops it as
  `start_silent` (first-call deadline) or at its running cap (`deadline` stop with custody work
  never begun, `infra_salad_provisioning_overrun`), so the configured
  `first_call_deadline_seconds` need not be changed even when it equals the run limit.
- A runtime that reported an `input` or `custody` failure, with no exit code, no output and the
  guardian's own record of a provider-read refusal, a late answer, or an input reply it cut off
  during a partly served input, is `infra_salad_custody_unavailable` (within `retry.infra_retries`). A
  partly served input alone stays permanent (a corrupt chunk fails the same way every time).
- Since ADR 0328 a `custody` report is also `infra_salad_custody_unavailable` when the guardian
  recorded a late or cut-off answer to an output call at most 360 s before the stop
  (`output_stall` on the recorded final) and refused no output call for its content. A `custody`
  report with no exit code, nothing kept and no such record is resubmitted as
  `infra_salad_custody_unexplained`, at most twice per stage, each within `retry.infra_retries`
  and the campaign budget; a refusal is a `campaign.salad_stop_retry_refused` event with rule
  `custody_unexplained`. Any content refusal of an output call (`output_stall.content_refused`
  at least 1, with or without a late answer) keeps the attempt permanent.
- The `output_stall` record does not detect a runtime that timed out while the guardian was
  busy before accepting its connection; that shape is retried only by the bounded resubmission
  (ADR 0328, "What the output record does not cover").
- Upgrade order for this change is mandatory: control first, then the executor. An older
  control refuses a recorded final that carries `output_stall` or `read_failure_lead_seconds`,
  and nothing checks the versions for you. If the executor was upgraded first, upgrade control
  before any further final is recorded; never edit the fields out of a final by hand.

When reading an attempt's recorded guardian final, `workload_connections` (calls bound, replies
served and cut off, header-alarm drops since the first call, seconds from running to the first
authenticated call) and `input_pull` (ranges served against planned) show where a custody channel
went silent. A start-up stuck fetching its identity token shows no bound call or a long lead; the
token comes from the provider's metadata service, not from the guardian.

With `first_call_deadline_seconds` at its 300 s floor, a slow image pull lets the guardian's
`start_silent` stop pre-empt the runtime's 240 s identity budget (the guardian's clock starts at
machine assignment, before the pull; a pull over about 60 s is enough; ADR 0317). Both are
retryable start-up failures, so no action is needed.

Rollback to v0.148.0 after v0.149.0 (ADR 0316) is safe for stored data except: the older control
refuses a campaign spec that sets `retry.wait_for_person_on_declined_review` and a retention policy
that sets `maintenance_read_mib_per_second`, `pressure_defer_max_minutes` or
`scheduled_backup_defer_live_hours` (both models forbid unknown fields; remove the keys first), and a
backup directory whose manifest was renamed to `*.deleting` mid-delete is not listed by v0.149.0 but is
not understood by the older version: remove it by hand (it is no longer a restorable backup) or let
v0.149.0 finish it, since its retention timer finishes leftover `*.deleting` bundles.

Rollback hazard: do not roll control and the executor back to v0.147.1 once v0.148.0 has
recorded guardian finals with its new fields (`input_pull`, `last_refusal_provider_unknown`,
`workload_exit_code`, `workload_connections`). The older stored-final model forbids unknown
fields, so it refuses to load those finals, and the attempts that carry them can no longer be
read or settled.

Rollback hazard (ADR 0317): a control and executor from v0.149.0 or earlier read the stop cause
`workload_failed:input_fetch`, which a runtime image built from this release reports, as
`invalid_code`. To roll back, first move the operator profiles back to the previous image digest
(kept in `allowed_image_digests` for this reason) and let running attempts on the new image end,
then roll control and the executor back. Keep the previous digest listed until a clean round on
the new image. The older control also refuses a guardian final carrying
`input_verification_failed` (its stored-final model forbids unknown fields; the field is recorded
only after the guardian's own verification of an input failed): restart the guardian, control and
executor together, and once such a final is recorded a rollback leaves that attempt unreadable
and unsettled by the older control. An old image with the new guardian is unaffected by the reasons
header (it ignores it), but its `input` reports now get the retained pull record and the
verification flag: ADR 0315's `input_cut_off` becomes reachable, and a verification failure
becomes permanent (ADR 0317, mixed versions).

## Post-migration verification

Run this drill with the intended installed release and its supported schema.
A historical restore receipt does not verify a newer artifact or changed state.

A pre-migration backup is rollback evidence, **not a backup of the migrated
labbook**. Restore requires the running schema version; use the matching older
release to restore an older backup, then explicitly migrate that held copy. Never
edit a manifest's schema version or the database recovery state to bypass this.

Migrations that invalidate active backup freshness retain recorded failures;
take a new backup after upgrade regardless of the health timestamp. Held migration
preserves recovery/credential/health records and does not grant authority. A
repeat migration is not a replacement for this drill. `backups.freshness: fresh`
means recent publication, not successful restore verification. No restore-verification
receipt is persisted in operator health; keep the evidence externally.

For an authorized lab upgrade, retain the pre-upgrade backup, explicitly migrate,
then complete these steps before declaring recovery verification complete:

1. Select the intended source explicitly. For Kubernetes, use the named
   kubeconfig/context/namespace and operator-approved single-writer procedure;
   never mount the production PVC in a second writer or use it as a drill target.
   Keep private backup outputs outside the source state/PVC. Quiesce application
   writes for an exact before/after comparison, or declare an explicit event
   cutoff and record IDs rather than comparing to a subsequently changing source.
2. After the program records to be protected have committed, retain private baseline
   responses for `GET /studies/{id}/export`,
   `GET /studies/{id}/dataset-snapshots`, and
   `GET /interaction/studies/{id}/program-context`. Record their IDs, revisions,
   source/variant metadata, protocol/record/report digests, dataset schema and
   snapshot digests, source/license/provenance links, and review attribution.
   Record the last required event cursor. Check export completeness and pagination;
   do not treat a truncated projection as a complete baseline.
3. Create a **new post-migration backup** with the command above. Retain its
   manifest and require `schema_version` to match the running release, an
   `event_watermark` at least the
   last required cursor, and its backup ID, timestamp, size and SHA-256. A newer
   timestamp alone does not prove inclusion. The digest detects changed bytes,
   not malicious replacement of both manifest and snapshot; protect their custody.
4. Restore using the same release into a new private local drill directory,
   never the source or production PVC. Restore must exit successfully; it checks
   the exact schema, snapshot hash, SQLite integrity/foreign keys, watermark, and
   any required object bundle before publishing held state. Retain failed outputs
   for diagnosis; do not reuse their paths.
5. Inspect only the restored API, authenticated with its fresh `owner.header`
   through a private runtime reference (never print/copy tokens into the report).
   Compare the three projections to the recorded baseline, including attribution,
   event history and all digests. Dataset metadata declares provenance; it neither
   contains external dataset bytes nor proves licensing/content validation.
   Evaluation records remain caller-reported, not new execution evidence.
6. Require `/recovery` to show `held_restore`, `recovery_hold: true`,
   `promotion.supported: false`, and `source_backup.digest`/`event_watermark`
   matching the manifest. The original branch remains unfenced and later activity
   unknown. On this **disposable held target only**, verify old owner, human,
   agent and worker credentials return 401; the fresh owner may read but a valid
   metadata write/review and idempotent replay return 403. Restart the held app and
   repeat. Never test mutation denials on the active source. Do not clear holds,
   renew leases, replay submissions, or infer a writable promotion from this drill.
7. Retain a credential-free report with the release, backup manifest identity,
   cutoff, compared record IDs/digests, restore duration, checks and failures.
   Verify off-PVC custody separately. A local pass is not a PVC-loss drill,
   provider reconciliation, production RPO/RTO, or full integration acceptance.

### Bounded disposable developer drill

This single test invokes the real backup/restore CLI handlers against generated
temporary state with populated program metadata, evaluation reviews and v48 dataset
records. It compares retained rows/API exports, checks SQLite integrity, rejects
old credentials, tests held writes/replays/restarts, and backs up/restores the held
copy again without writable promotion. It uses no network providers or PVCs:

```sh
.venv/bin/pytest -q tests/test_recovery_program_records.py::test_v48_program_cli_backup_restore_drill
```

The full `tests/test_recovery_program_records.py` additionally checks migration freshness,
held migration, altered dataset bytes/schema/foreign keys, and incompatible
schema/watermark manifests. All inputs and credentials are disposable synthetic
fixtures; these checks do not attest to the contents of a live backup.

## Retention of backups and unreferenced artifacts

Backups and placed objects are pruned by policy, not by hand (ADR 0094). Put
`storage-retention.json` in the state directory, for example:

```json
{"backup_root": "/safe/place", "backup_keep_last": 5, "backup_max_age_days": 30,
 "disk_free_min_bytes": 10000000000, "artifact_max_age_days": 90}
```

```sh
uv run --locked tessera retention plan  --state-dir .tessera          # dry run, prints a plan digest
uv run --locked tessera retention apply --state-dir .tessera --plan-digest <digest>
```

The newest verified backup is never deleted, and no artifact that a live campaign, lineage,
manifest, checkpoint or unreleased hold references (or that is held). Apply deletes only what
the listed plan contained. Each run writes a private receipt under `storage-retention/` with the
size and digest of every deletion. `tessera serve` reports a changed plan on a timer and applies
only when `auto_apply` is true, except the backups-only disk-pressure prune described below. Status: `GET /storage-retention/status`, MCP
`tessera_storage_retention_status`.

`tessera retention verify` re-hashes every backup with restore's own validation and receipts which would not restore; the serve timer runs it daily (`backup_verify_interval_hours`) and status reports the last sweep.

Planning and `verify` remember a backup that verified and has not changed on disk since, for
`backup_verify_interval_hours`, so it is not re-hashed each step; `retention verify --full`
re-hashes everything. The checks right before a deletion always hash in full (ADR 0271). Two
options apply to `plan` and `apply`, and an apply needs the same options as its plan:

```sh
uv run --locked tessera retention plan --state-dir .tessera --backups-only          # skip the artifact walk
uv run --locked tessera retention plan --state-dir .tessera --remove-unrestorable   # also list unrestorable control database backups
uv run --locked tessera retention apply --state-dir .tessera --remove-unrestorable --plan-digest <digest>
```

`--remove-unrestorable` lists only control database backups that have a manifest file, have
not changed for 24 hours and whose content is wrong (digest, integrity, metadata, a missing
object or an unparseable manifest), and it is refused unless at least two different restorable
control database backups remain. A backup of another schema version is reported as a schema
mismatch and kept; one that cannot be read is kept. The keep-last count applies separately
to `backup-extra<N>-<stamp>` backups of extra state directories.

Since ADR 0352 `tessera backup` and a deploy's backup are written to a hidden
`.backup-<kind>-<stamp>-<id>.partial` directory and renamed once complete, so a failed one leaves
nothing under its final name. `--remove-unrestorable` also lists, first, directories that never
became a backup: a `backup-<stamp>` directory with no manifest that holds only a snapshot or
objects and is unmodified for 24 hours (older releases left these when a deploy backup stopped),
and staging directories quiet for as long. A plan that deletes only those needs no other backup
to remain. A directory with any other file in it is kept.

A deploy that changes no schema leaves a checkpoint instead of a copy
(`backup-<stamp>/checkpoint-manifest.json`). It restores nothing, so it is listed with kind
`checkpoint` and never counts as a backup. The scheduled backup pass keeps the newest five and
removes older ones with their `-configs` directory, whenever that pass may prune backups. The
receipt then has `checkpoints_pruned`. `tessera retention apply` does not remove checkpoints.

Separately from this policy, a successful `tessera deploy-upgrade` removes older automatic backups
from its `backup_dir` and keeps the newest 2 verified full ones by default. When that is also your
`backup_root`, this policy's minimums and rules apply there too, and an invalid policy stops the removal
([older automatic backups](deploy-upgrade.md#older-automatic-backups)).

### Scheduled backups, retention and disk guard

The online backup never opens the live database outside SQLite (ADR 0314): closing any other
descriptor of the file cancels the SQLite locks of the whole process, which let the executor
commit under `tessera serve`'s transactions and tore the scheduled backups of v0.146.1 and
earlier (validation failures, live `SQLITE_CORRUPT`). Do not add raw reads, copies or header
peeks of `tessera.sqlite3` or its `-journal`/`-wal`/`-shm` to anything that runs while a service
has it open.

Since ADR 0285, `tessera serve` takes control database backups on its own once the policy
sets `scheduled_backup: true` (with a `backup_root`), keeps a floor of restorable backups when
it prunes, and reports disk space. Scheduled backups are opt-in: a policy with only a
`backup_root` takes none, and nothing is deleted by default for an existing policy file.
A recommended policy:

```json
{"backup_root": "/safe/place", "backup_keep_daily": 7, "backup_min_restorable": 2,
 "scheduled_backup": true}
```

With `scheduled_backup: true` the timer also prunes backups by the rules in the file (and the
daily rule keeps the newest backup of each of the last 7 UTC days, thinning older same-day
copies after 24 hours). Artifacts, large artifacts and test scratch still need `auto_apply`.

| key | default | meaning |
|---|---|---|
| `scheduled_backup` | null | `true`: on (needs `backup_root`). null or `false`: off |
| `scheduled_backup_interval_hours` | 24 | 1 to 720; how often a backup is due |
| `scheduled_backup_recent_hours` | 6 | 0 to 168; a timer pass skips as `recent_verified_backup` while the newest verified backup (a deploy's or a scheduled one) is younger than this (capped at the interval); 0 turns the skip off (ADR 0313) |
| `scheduled_backup_recent_max_events` | null | 0 to 10,000,000; when set, the skip above also needs the live event watermark to be at most this many events ahead of that backup. null: age only |
| `scheduled_backup_max_bytes` | null | 1 GiB to 64 GiB; null means 64 GiB. The disk guard, not this cap, protects free space |
| `scheduled_backup_prune` | null | null: prune after a backup when `auto_apply` or `scheduled_backup` is true |
| `disk_pressure_auto_apply` | null | below `disk_free_min_bytes`, every tick prunes backups only, under the floor (ADR 0289). null: only when the scheduled pass may prune; `true`: also without `auto_apply`; `scheduled_backup_prune: false` always wins |
| `backup_min_restorable` | 2 | 2 to 100; the timer never deletes below this many restorable current-schema backups |
| `backup_keep_daily` | null | 1 to 3650; keep the newest backup of each of the newest N UTC days |
| `backup_quarantine` | true | move provably bad backups and abandoned staging directories aside instead of leaving them |
| `backup_quarantine_delete_after_days` | null | 1 to 3650; purge quarantined items after this age (null: never) |
| `disk_backup_margin_bytes` | 1 GiB | extra room required beyond the estimate (the estimate gets 10% headroom) |
| `disk_warn_free_bytes` | 5 GiB | free space below this raises `disk_space_low` |
| `maintenance_read_mib_per_second` | 64 | 0 to 100,000; bundle read rate while live work exists (an attempt holding a route or an unexpired execution lease); 0 = unlimited, nonzero values below 48 are raised to 48 (ADR 0316). Unset keys are not in the policy digest |
| `pressure_defer_max_minutes` | 120 | 0 to 1440; a disk-pressure prune may wait for live work to end at most this long; 0 = never defer (ADR 0316) |
| `scheduled_backup_defer_live_hours` | 6 | 0 to 24; a scheduled backup may wait for live work to end at most this long; 0 = never defer (ADR 0316) |
| `disk_floor_free_bytes` | 1 GiB | below this raises `disk_space_floor` and a scheduled backup is refused; must be less than the warn value |

How a pass behaves:

- The serve retention timer (`timer_interval_seconds`, default hourly) checks whether a backup
  is due: none yet, or the last attempt is older than the interval. A failed or refused attempt
  is retried after one hour, except `over_cap`, which waits for the normal interval.
- A backup is skipped as `up_to_date` when the live event watermark equals the newest verified
  backup's watermark. Writes that add no event (worker heartbeats, last-seen times) do not
  trigger a backup.
- A timer pass is also skipped as `recent_verified_backup` (ADR 0313) when the newest verified
  current-schema backup, whoever took it (`tessera deploy-upgrade`'s services-stopped backup
  into the same `backup_root`, or a scheduled one), is younger than
  `scheduled_backup_recent_hours` (default 6, capped at the interval) and, if
  `scheduled_backup_recent_max_events` is set, the live watermark is at most that many events
  ahead of it. Without this a deploy was followed, seconds after control started, by a second
  full backup because a few events had landed since the deploy backup. The skip counts like
  `up_to_date`: it writes a receipt (with `recent_backup`: the backup's time, age, the window,
  the event delta and the bound; no path), it is not a failure and is not retried after an
  hour, health shows the pass as `up_to_date`, and the next backup is due one interval after
  the recent backup was taken (not after the skip), so the skip never delays the next backup
  beyond the interval. A regressed watermark (the live database behind the backup), a newest
  backup that does not verify (only verified backups count; an older verified one must itself
  be recent), a backup stamped more than 5 minutes in the future, a manual pass and `--force`
  never skip this way.
- The pass takes the maintenance lock in shared mode without waiting. If a stop-the-service
  maintenance command holds it exclusively, the pass records `skipped` with reason
  `maintenance_busy` and tries again on the next tick.
- Passes are serialized by a second, non-blocking lock (`.scheduled-pass.lock`, mode 0600, in
  the `storage-retention/` receipt directory) held for the whole writing part of a pass. If
  another pass (the timer or a manual `--apply`) holds it, the pass records `skipped` with
  reason `pass_busy`; it takes no backup and removes nothing. Every `tessera retention apply`
  (and the timer's or an agent's apply) takes the same lock from planning to its last deletion;
  while a pass holds it the apply is refused with a receipt ("another retention pass is
  running"), so list the plan again when it ends. Dry runs and plans do not need it.
- The bundle is written to `.backup-auto-<stamp>.partial` inside `backup_root`, verified with
  restore's own checks, and only then renamed to `backup-auto-<stamp>`. A backup or fresh
  verification that fails records bounded detail in the receipt (`backup.failure`: stage, error
  class, SQLite error name and code, up to 20 `integrity_check` rows and a `foreign_key_check`
  summary; no paths), moves a staging directory that holds a snapshot to quarantine as evidence
  (reason `fresh_backup_failed` or `fresh_backup_unverified`, at most one kept, removed first when
  space is short), and retries once under a new name. A `fresh_backup_unverified` bundle,
  including one quarantined before this behaviour existed, is now bounded to one and is the
  first thing removed when room is short. A backup over its size or count bound (`Backup
  exceeds ...`) is not retried and its snapshot is not kept (`evidence_dropped: size_limit`). A
  successful retry ends `complete` with `backup.retried` and `backup.first_attempt` (alert
  `scheduled_backup_retried`, not critical);
  only a failed retry ends the pass `failed` (ADR 0311).
- While the serve process has logged a database error that signals an unwell database
  (SQLITE_CORRUPT, SQLITE_NOTADB, SQLITE_IOERR, SQLITE_FULL, SQLITE_CANTOPEN, or a plain
  `DatabaseError` with no code; not generic SQLITE_ERROR or BUSY/LOCKED/INTERRUPT) in the last
  5 minutes, the pass ends `skipped` with `control_db_errors_recent` before copying; that is not
  an attempt and the next tick is still due. Repeats fold into one receipt (a
  `maintenance_busy`/`pass_busy` skip in between keeps the streak's start); after 6 hours of
  deferral (or with no good pass for 24 hours) health raises `scheduled_backup_deferred`. A CLI
  `--apply` runs in
  another process and never defers.
- When disk-pressure pruning is on and the new backup would leave free space below
  `disk_free_min_bytes`, a timer pass first runs one disk-pressure prune (failed-backup evidence
  first, at least two verified current-schema backups kept); the receipt records `pre_prune`.
- Before writing, the backup filesystem must have free space of at least the larger of
  "estimate + 10% of the estimate + `disk_backup_margin_bytes`" and "estimate +
  `disk_warn_free_bytes`". Because the warn value is never below the floor, this also covers the
  floor, and a scheduled backup never takes the filesystem into the warn band. Otherwise the pass
  prunes backups once to make room (when pruning is on; the receipt records it as `room_prune`)
  and, if still short, records `refused` (`disk_insufficient`, or `disk_floor` when free space is
  already below the floor) and writes nothing. When the backup is then written (including after a
  retry), the post-backup prune (`retention`) still runs, so the keep rules also count the new
  backup; before v0.146.1 a room prune made the pass skip it and left one backup over the keep
  count until the next prune. A database larger than the byte cap is `refused` (`over_cap`).
  The pass uses `disk_guard.check_backup_room`.
- Pruning and the quarantine purge still run after a pass that is `up_to_date` or `refused`
  (when enabled), except when that pass already pruned for room. They do not run after a
  `failed` pass or one that is `stopping`.
- Pruning by the timer or a scheduled pass never selects the newest `backup_min_restorable`
  current-schema backups; right before the first deletion it re-hashes the survivors and refuses
  the whole apply if fewer than the minimum would remain, or if any main-series backup it would
  delete is as new as or newer than the newest surviving verified current-schema backup. (A
  candidate listed as an unrestorable backup is exempt from that age comparison, but the
  minimum must still remain; only a manual run can list those.) Backups of an older schema,
  including pre-migration snapshots, that verify are kept as rollback points and are never
  deleted by these platform paths, whatever the age, daily or disk-pressure rules say, up to
  the newest 3 verified per schema version (older ones of that version are ordinary
  candidates). Manual
  `retention plan` and `apply` keep their earlier behavior.
- Migration transition (ADR 0311 amendment): while fewer than `backup_min_restorable` (at least
  2) current-schema backups verify, for example right after a deploy that migrated the schema,
  the floor is the newest 2 (or `backup_min_restorable`) distinct verified full backups,
  current schema first, then older-schema ones newest first (`transition_floor`). Snapshots do
  not count toward the two: a pre-migration snapshot holds the database only, never satisfies
  or fills the floor, and with fewer than two verified full backups nothing older-schema is
  removed. Also kept as extras (`rollback_point`), each the newest that verifies: the newest
  pre-migration snapshot, AND
  separately the newest full `tessera backup` bundle of each older schema (the snapshot never
  counts for it), AND every backup as new as or newer than the oldest floor backup. Only
  control database backups strictly older than every floor backup may then be removed by age,
  thinning, disk pressure or the room prune, so the first current-schema backup can be made; a
  manual apply uses the same floor. Receipts say `floor_mode: "transition"`. The transition is
  not used while a current-schema backup on disk is corrupt: the strict floor stays and
  receipts (the scheduled pass's `room_prune` included) say `transition_blocked`, until the
  scheduled pass quarantines it after 24 quiet hours (never with `backup_quarantine: false`)
  or you remove it. A current-schema backup that could not be read or hit the time limit does
  not block; receipts say `transition_unchecked`. A current-schema backup whose database
  file is missing or unreadable counts as corrupt and blocks. The scheduled pass's room prune
  (a timer pass only; never the disk-pressure pass, a manual pass or `retention apply`) alone
  may also remove a pinned full backup of a second, older schema once the floor holds a
  verified current-schema backup and the newest older full backup (`pin_released:
  "older_full_for_room"`); it never removes a floor backup. As a last resort, when nothing
  else it may remove makes room and removing it does, it also removes the newest
  pre-migration snapshot (the deploy's rollback point; `pin_released: "snapshot_for_room"`,
  with `kept_full` and `released_snapshot` in the receipt), but only while at least two
  distinct full backups verify (re-hashed right before), every current-schema backup on disk
  verifies, and no campaign work or execution lease is live (else `room_prune` says
  `snapshot_release_deferred_live`, the backup is refused with reason
  `room_prune_deferred_live`, nothing else is removed for room, and a later quiet pass
  retries; with fewer than two verified full backups it says `snapshot_release_refused` and
  removes nothing). After that,
  rolling back to the state before the migration is only possible from those older full
  backups (restore needs the older release for them), no longer from the snapshot; copy the
  snapshot off the disk first if you want to keep it. The disk-pressure pass may release the
  same snapshot, and no other pinned backup, under the same conditions (a verified full backup
  of this release's schema and a second verified full backup remain, nothing else is left to
  delete, nothing is live), even when that does not bring free space back to
  `disk_free_min_bytes`; its receipt then has the same `pin_released`, `kept_full` and
  `released_snapshot`. While work is live it is `refused` with
  `snapshot_release_deferred_live`. So after a migrating deploy on a full disk, expect the
  snapshot to go once the first new backup verifies: rollback to the state before the
  migration is then only to the kept full backups. A leftover snapshot directory that holds
  only a manifest is reported as skipped and never removed; delete it and its `-configs`
  directory by hand. On a typical single-host disk (two older
  full backups, the snapshot, room for one bundle) the passes then run: the first removes the
  snapshot and writes current backup A; the second removes the oldest older full backup and
  writes B; once A and B verify the strict floor applies and the room prune may remove the
  remaining older full backup for room (`pin_released: "older_full_for_room"`), always
  keeping at least two verified full backups. With `backup_keep_last` 3 or more the older full
  backups stay inside keep-last, so after the snapshot and the first current backup the second
  current backup waits (`disk_insufficient`) until you lower it or free room. Once enough
  current-schema backups verify the rule above applies again, with one addition for room:
  when the next backup does not fit, the scheduled timer pass's room prune (never the
  disk-pressure pass, a manual pass or `retention apply`) removes current-schema backups
  older than the floor of the two newest verified ones, oldest first and only as many as the
  new backup needs, even ones keep-last or keep-daily would keep (`pin_released:
  "current_beyond_floor_for_room"`, with `kept_full` and `released_current` in the receipt).
  The two newest verified current backups are re-hashed right before and never removed; if
  any current backup on disk fails verification, or removing them would still not make room,
  nothing is removed and the pass is refused `disk_insufficient`. So the scheduled pass keeps
  writing backups after the three recovery backups, on the default policy as on one
  with `backup_keep_last` 2 and `backup_keep_daily` 7. To keep taking backups the disk needs
  room for roughly 2 x the database size plus one backup's room.

Quarantine: a main-series backup with a manifest whose content is wrong and that has been quiet
for 24 hours, and an abandoned staging directory of the same age, is moved to
`<backup_root>/.quarantine/<name>.<run id>` with a small `.json` note beside it. To recover one
that you believe is good, stop the service and move the directory back to `backup_root` under
its original name (drop the `.<run id>` suffix), then run `tessera retention verify`.
Quarantined items are not counted as restorable. They are purged when
`backup_quarantine_delete_after_days` is set, and under disk pressure even when it is not
(ADR 0352, below): copy one you want to keep off the disk. One whose note is missing is as old as
its newest change.

```sh
uv run --locked tessera retention scheduled --state-dir .tessera           # dry run: what a pass would do
uv run --locked tessera retention scheduled --state-dir .tessera --apply   # perform one pass now
uv run --locked tessera retention scheduled --state-dir .tessera --apply --force   # even if up to date
```

A pass that backs up, or that ends `skipped` for `maintenance_busy`, `pass_busy`, `up_to_date`,
`recent_verified_backup` or `stopping`, `refused` or `failed`, writes a private receipt `<stamp>Z-<run id>.backup.json`
under `storage-retention/` (newest 90 kept) with the status, reason, watermarks, disk levels, the
bundle and anything quarantined or pruned. A pass that is disabled or not due, and a dry run,
write none (a dry run prints the result it would have had). Health (`GET /operator/health`, owner only) shows `backups.scheduled` and a
`disk_state` block, with alerts `scheduled_backup_failed` (critical), `scheduled_backup_refused`,
`scheduled_backup_deferred`,
`backup_quarantined`, `backup_retention_unset` (backups accumulate with no rule) and
`disk_space_low` / `disk_space_floor`. Health also raises `operator_config_stale` (warning,
ADR 0312) while a provider, profile, trust or executor file changed after `tessera serve`
started, so Salad launches are held (ADR 0304); its `operator_config` section names the files
(names only) and the fix: restart control, or undo the change. A changed file that was removed,
cannot be read or no longer validates is also listed in `fix_first_files`, and the fix is then
to fix or restore the named file(s) first: a restart now would fail on a trust, provider or
profile file (`tessera serve` loads those at start), while for the executor config and the
executor profiles file it names (`profiles_file`, recorded at start since ADR 0313; neither is
loaded at start, both are listed also in `launch_only_files`) launches cannot proceed on it.
`stale_kinds` gives each stale file's kind (`executor_profiles`, `executor_config`,
`campaign_providers`, `salad_campaign_profiles`, `provider_trust`), which tells apart two files
with the same name. When the executor config names a different profiles file than at start,
the config itself is stale; the file recorded at start is then only reported as changed, never
as one to fix first. A quiet system whose newest pass
was `up_to_date` keeps `backups.freshness: stale` but does not raise `backup_stale`; nothing is
faked as fresh.
`tessera deploy-check` reports the same disk levels as `disk.state`.

Limits: the disk guard refuses only the scheduled backup (manual backups, uploads and
essential writes are not blocked by it); compaction is only suggested (`tessera db compact`,
service stopped), never run; bundles are not compressed. Stopping the service during a
backup can leave a staging directory, which is quarantined after 24 hours. A scheduled
backup updates the operator backup health only after the fresh bundle verifies (or records a
failure when the backup or its verification fails). A policy file with these keys
is rejected by a release that predates them, and the plan digest of an earlier listing changes
once after upgrading, so list the plan again.

### Disk-pressure prune on every tick

Since ADR 0289, when `disk_free_min_bytes` is set and free space on the `backup_root`
filesystem is below it, every serve retention tick (not only the daily backup pass) prunes
backups the way `tessera retention plan --backups-only` followed by `apply --plan-digest` would,
with no operator step. Unset, `disk_pressure_auto_apply` follows the scheduled pass's pruning
authority (`auto_apply`, `scheduled_backup: true` or `scheduled_backup_prune: true`), so an
existing policy gains no deletion; set it to `true` to turn the step on even with `auto_apply`
false, or `false` to keep the tick a report. An explicit `scheduled_backup_prune: false` always
keeps it off. When it is off the tick stays report-only under pressure (its dry run lists the
plan), and since v0.147.1 it leaves a `skipped` pressure receipt with reason
`disabled: <why>` and a warning line, so a step that stays out is visible. A skipped receipt
(`disabled`, `pruned_this_tick`) has no `cleared` follow-up, so status keeps showing the last
skipped reason after free space recovers; check `last_seen_at` and `free_bytes`. With `auto_apply: true` the tick's own apply already covers disk pressure and this step
stands aside.
The step applies the whole backups-only plan: the policy's `max_age` and daily rules run too,
and disk pressure adds the oldest remaining backups until the threshold is met.

- Since ADR 0316 a retention pass verifies each bundle once per pass (a changed file identity forces
  a fresh hash), paces bundle reads while live work exists, and deletes a bundle by renaming its
  manifest to `*.deleting` (listing then skips it), truncating large files in 1 GiB steps with a
  pause (a file with another hard link is only unlinked), and unlinking; an apply, a pressure pass
  and each ordinary timer tick finish leftover `*.deleting` bundles. Deferrals while live
  are bounded by `pressure_defer_max_minutes` and `scheduled_backup_defer_live_hours`, so a disk
  under pressure is still pruned.
- Since ADR 0352 a tick under pressure first removes what never was a backup (abandoned and stale
  staging directories, quarantined staging) and then, if space is still short and
  `backup_min_restorable` current backups re-verify, other quarantined content. If that is all it
  removed, its receipt says `complete` / `incomplete_directories_removed`. Once the current-schema
  floor holds, it may also remove older-schema full backups beyond the newest three rollback points
  of each schema (`older_full_beyond_rollback_points`); each schema's newest full backup stays. A
  `refused` receipt lists the directories no rule tracks and their bytes (`skipped`,
  `untracked_bytes`), and receipts show `quarantine_bytes`.
- A tick with enough free space only reads free space and writes nothing.
- Under pressure the step takes the maintenance lock shared and the retention pass lock (both
  without waiting; a busy lock records `skipped` with `maintenance_busy` or `pass_busy` and the
  next tick tries again), lists the backups-only plan under the `backup_min_restorable` floor
  and applies exactly that plan by its digest. The apply reads free space again and refuses if
  it can no longer be read or is no longer below the threshold. Deletions carry their reasons
  (`disk_pressure`, or the policy's own `max_age` / `beyond_daily`) on the ordinary retention
  receipt, marked `disk_pressure: true`.
- At most one prune runs per tick: the step does not run when the scheduled pass already
  deleted a backup in the same tick (`skipped` / `pruned_this_tick`). A scheduled prune that
  deleted nothing, or was refused, does not keep it out.
- These stay-out receipts are not written while the newest pressure receipt is a refusal or
  failure, so that alert and its later `cleared` stay visible.
- An edit to the policy file wakes the timer: it checks the file every 30 seconds while it
  waits and runs the next pass early once it changed (one extra pass per edit), instead of
  waiting out `timer_interval_seconds`.
- It never deletes below `backup_min_restorable` (at least 2) restorable current-schema
  backups, never a backup newer than the newest surviving verified one, never one that does not
  verify (it is skipped), never a rollback point (except the deploy's pre-migration snapshot, as
  a last resort in a migration transition, see above), and never one a running `tessera restore` is
  reading (a restore holds the bundle's manifest; the deletion of that bundle fails and is
  receipted).
- Fail closed: free space that cannot be read, a plan that cannot be built or a floor that
  cannot be proven removes nothing and records `refused`; so does pressure with nothing left
  above the floor (`nothing_removable_above_floor`).

Each pressure outcome writes `<stamp>Z-<run id>.pressure.json` under `storage-retention/` (newest
90 kept). A repeat of the same refusal or skip within 24 hours updates that receipt's
`last_seen_at` and `repeat_count` instead of adding one. When free space recovers after a
refusal or failure, one `cleared` receipt is written. Health shows
`backups.scheduled.disk_pressure` and raises `disk_pressure_prune_refused` or
`disk_pressure_prune_failed` (warnings) while the newest receipt says so; retention status has
the same summary under `disk_pressure`. Once `auto_apply` is true (`covered_by_auto_apply`) or
the step is off, the summary shows `enabled: false` and an earlier refusal receipt no longer
raises an alert.

## Research data backup and restore check

The research `data_root` (`research-data.json`) is in no control backup. Copy it with:

```sh
uv run --locked python -m tessera_control.research_data_backup backup \
  --data-root /srv/tessera-data --out /safe/place/research/data-20261222 \
  --control-db .tessera/tessera.sqlite3
uv run --locked python -m tessera_control.research_data_backup restore-check \
  /safe/place/research/data-20261222
```

`--out` names a new directory outside the data root. Keep it out of the control `backup_root` too:
retention would report it as a directory it does not track. `--control-db` only records the control
schema version beside the data; without it, this release's version is recorded.

The command is safe while `tessera serve` runs. It holds each connector's writer lock while it
copies that log and its ingest journal, so an ingest waits for that copy. Logs, custody and cuts are
copied. Files under `segments/`, when present, are hard-linked on the same filesystem: they then
share their disk blocks with the original, so also copy the backup to another disk. Files it does
not recognise are listed in `not_copied`.

`restore-check` prints JSON and exits 1 on any failure. It re-hashes every file, verifies each log's
whole hash chain, compares its head and entry count with `data-backup-manifest.json`, and requires
the head to appear in the connector's ingest journal. A log with rows and no journal fails.

To restore, stop `tessera serve`, run `restore-check`, copy `logs/`, `custody/`, `cuts/` and any
`segments/` into a new empty `data_root`, and point `research-data.json` at it. Then run
`tessera data verify CONNECTOR` for each connector.

## Sidecar state backup

These files live outside the control database and are in no control backup: the guardian's
`guardian.db`, `service.db` and `custody.db`, an agent's `reasoning.sqlite3`, the approver's
`decisions.jsonl` and an A2A `peer.sqlite3`. List the ones you have:

```sh
uv run --locked python -m tessera_control.sidecar_state_backup backup \
  --out /safe/place/sidecars/state-20261222 \
  --source guardian=/srv/guardian/guardian.db --source custody=/srv/guardian/custody.db \
  --source decisions=/srv/approver/decisions.jsonl \
  --optional-source peer=/srv/a2a/peer.sqlite3
uv run --locked python -m tessera_control.sidecar_state_backup verify \
  /safe/place/sidecars/state-20261222
```

`--sources-file FILE` takes a JSON list of `{"path", "name", "kind", "required"}` instead. Databases
are copied with SQLite's online backup, so their services can keep running. Each file is consistent,
but the files are not all from one instant. A missing `--source` or a failed copy is recorded in
`sidecar-backup-manifest.json` and makes the command exit 1; the other files are still kept. The
copies can hold private state: keep the directory private.

To restore one, stop the service that owns it, move the old file and its `-wal` and `-shm` aside,
and copy the backup file into place under the original name. A restored guardian or approver does
not know what happened after the backup: reconcile with the provider before you let it act.

## Report both on the scheduled backup receipt

Neither command runs on a schedule by itself; use cron or a systemd timer. To see on each scheduled
backup receipt whether they are recent, write `backup-monitors.json` in the state directory:

```json
{"research_data": {"path": "/safe/place/research", "max_age_hours": 48},
 "sidecar_state": {"path": "/safe/place/sidecars", "max_age_hours": 48}}
```

`path` is absolute: one backup, or a directory of them (the newest counts). Leave out what you do
not use. The receipt then has `research_data` and `sidecar_state`, each with `state`,
`manifest_sha256` and `age_seconds`. `state` is `ok`, `stale` or `absent`, and for sidecars also
`incomplete` when a listed file was not copied. This only reads the manifest, so run
`restore-check` and `verify` yourself. It never fails or delays the control backup.

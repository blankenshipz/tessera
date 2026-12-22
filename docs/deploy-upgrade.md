# Deploy upgrade

`tessera deploy-upgrade` runs an upgrade as one checked command: preflight, backup, migrate,
restart the services in order, wait for health, a fixed cheap smoke and a receipt. It is a dry run
until you pass `--execute`. Design and limits: [ADR 0099](decisions/0099-deploy-upgrade.md); the
preflight is the [deploy check](deploy-check.md).

To run the upgrade once nothing blocks it (for example a remote route still in flight), record a
[deploy request](deploy-request.md) instead of watching for the blocker to clear.

```
tessera deploy-upgrade --plan PLAN            # preflight and what would happen; writes nothing
tessera deploy-upgrade --plan PLAN --execute  # do it and write the receipt
```

The plan is a closed, owner-only (0600) JSON file; every path is absolute:

```json
{
  "schema": "tessera.deploy-upgrade-plan.v1",
  "state_dir": "/var/lib/tessera/state",
  "backup_dir": "/var/lib/tessera/backups",
  "receipt_dir": "/var/lib/tessera/deploy-receipts",
  "max_backup_bytes": 4294967296,
  "source_revision": "0123456789abcdef0123456789abcdef01234567",
  "executor_configs": ["/etc/tessera/executor.json"],
  "providers_file": "/etc/tessera/providers.json",
  "smoke_cpu": false,
  "services": [
    {
      "name": "control",
      "stop_argv": ["systemctl", "stop", "tessera-control.service"],
      "restart_argv": ["systemctl", "start", "tessera-control.service"],
      "health": {"kind": "http", "url": "http://127.0.0.1:8765/health", "timeout_seconds": 5},
      "health_wait_seconds": 120
    },
    {
      "name": "salad-executor",
      "stop_argv": ["systemctl", "stop", "tessera-salad-executor.service"],
      "restart_argv": ["systemctl", "start", "tessera-salad-executor.service"],
      "health": {"kind": "file", "path": "/run/tessera/executor-health.json", "max_age_seconds": 120}
    }
  ]
}
```

Services start in the order listed (control before the executor) and stop in the reverse order. A
command is an argument list run without a shell and with only `PATH` in its environment. Health is
the service-health file the units write (its `last_loop_at` must be at or after the restart) or a loopback
HTTP 2xx. A service without `stop_argv` is not stopped: execute refuses it unless the service sets
`"writes_state": false`; the dry run and receipt list what is not stopped.

### Main only, already-broken minor units, resuming (ADR 0261)

- **Main only.** The dry run and execute refuse (`source.main_only` in the preflight) unless the
  checkout at the plan's `repo_root` (default: the working directory) is on branch `main` and its
  HEAD is the plan's `source_revision`. A plan without `source_revision` is refused. A queued
  deploy needs the same: `deploy-request create` refuses (`main_only`) a plan whose `repo_root`
  checkout is not on local `main` at the release, so the request is refused when it is made
  rather than failing for good at its one fire.
- **Core and minor units.** `control`, `salad-executor` and `salad-safety` are the core units: a
  failing health check of one always halts. Any other service name is a minor unit (for example
  `development-poll`, `local-control`). Right before the stop the command probes every service once
  and records `pre_deploy_health` in the receipt. A minor unit that was already failing there and
  still fails after its restart is a warning (`warnings`, and a `health:<name>` step with
  `"warning": true`); the later services still start. A minor unit that was healthy before and
  fails after halts as before. Name core services exactly as above, or they count as minor.
- **Resume.** After a failed `--execute`, fix the cause and continue from the step it failed at:

  ```
  tessera deploy-upgrade --plan PLAN --execute --resume-from health:development-poll \
      --receipt /var/lib/tessera/deploy-receipts/deploy-...json
  ```

  Resumable steps are the idempotent ones after the migrate: `config-fixes`, `install-venvs`,
  `restart:<service>`, `health:<service>` (waits for health without a restart) and `smoke`. The
  step must be the one the receipt failed at (a failed `install-venv:<venv>` resumes as
  `install-venvs`); an earlier step ("already passed") or a later one ("would skip") is refused, as
  are a receipt outside the plan's `receipt_dir` or with a broken digest, a different
  `source_revision` or installed release, a stored schema that is not the latest or differs from
  the receipt's post-migrate version, and a failure at or before the migrate (run the full upgrade
  again: it takes a fresh backup). Services before a resumed start point get a health wait, not a
  restart, and every resumed health wait needs a health file written after the resume started.
  A resume refuses while a stoppable service it would restart reports healthy (it runs no lease
  guard): stop a unit you started by hand first. A receipt can be resumed once; after that,
  resume from the newer receipt. The new receipt has a `resume` block (step, start time, the old
  receipt's digest and failed step) and keeps the old receipt's backup, so `deploy-rollback`
  works with either receipt.

### Salad routes in flight

Preflight refuses the upgrade, in the dry run and under `--execute` and before anything is stopped,
while any Salad campaign attempt is `executing`:
`salad.executing (N Salad attempt(s) executing: a restart loses the run; wait for it to finish or pass --allow-executing-salad)`.
A plain executor restart (a crash, an OOM kill, `systemctl restart`) no longer loses a running
route: the example unit sets `KillMode=process` and `OOMPolicy=continue`, the live-check child
runs in its own session, and the restarted executor re-adopts it from its marker in the route's
`receipts-child/` directory (ADR 0242). An upgrade is different: it replaces the installed code
under a child that keeps running, so preflight still refuses it while a route executes. Forcing
it can leave a child running old code against new files, and if that child fails the restarted
executor finishes only from a receipt already on disk or relays the guardian's confirmed group
stop (ADR 0160), so the attempt ends `unknown` for a person to reconcile. Wait for the route to finish, or
record a [deploy request](deploy-request.md). `--allow-executing-salad` turns the refusal into a
warning when losing the run is accepted. The receipt records the count as `salad_executing`.
Reserved, preparing and queued (`route_started`) attempts do not block: after v0.104.0 a restart
while stages are only in those states is safe.

**Deploying without the guardian, or only the guardian (ADR 0297).** A plan that sets
`"readopt_executing_salad": true` and whose every service is positively recognised as not the
guardian runs while Salad attempts execute (a warning, not `salad.executing`): the guardian
keeps every frame and the restarted executor re-adopts each live-check child. Recognised means
the service is named `control` or `salad-executor`, its `config_check.program` is not
`salad-guardian`, and no word of its `stop_argv`/`restart_argv` contains `salad-safety`,
`salad_safety` or `guardian` (so `tessera-salad-guardian.service` counts as the guardian).
Any other service, including a minor unit or a guardian under an unexpected name, keeps the
`salad.executing` refusal, which then names the unrecognised services. The lease-lapse gate below still applies. A plan that
restarts the guardian still refuses while an attempt executes: restarting the guardian stops
every frame whose input was delivered (ADR 0242). A plan whose only service is `salad-safety`
skips the lease-lapse gate (the executor keeps renewing) but still refuses an executing route.

**Leases across the stop (ADR 0214).** A Salad lease lasts 150 s and the executor renews it; a
lapsed lease cannot be renewed, so a stop longer than a held lease's remaining time requeues the
stage and spends one of its requeues. Preflight therefore reads every lease-holding Salad attempt
(an attempt from `leased` through `executing` whose grant is still unresolved and whose lease has
not expired) and refuses with `salad.lease_lapse` when any held lease expires within the plan's
`expected_downtime_seconds` (5 to 3600, default 120). A lease is renewed to at most 150 s ahead,
so a downtime of 150 s or more refuses whenever any lease is held. `--allow-lease-lapse` turns
the refusal into a warning. The same read is taken again immediately before the first service is
stopped (after the focused tests); if it blocks then, the step `preflight:lease_recheck` fails and
nothing is stopped. A database that exists but cannot be read blocks (`salad.lease_state`) rather
than counting as no leases. The receipt records `salad_executing`, `salad_route_holding`,
`salad_lease_holding`, `salad_leases_lapsing` and `expected_downtime_seconds`.

**Startup checks (ADR 0214).** A service may name `"config_check": {"program": "serve" |
"salad-executor" | "salad-guardian", "args": [...]}` with the exact arguments its unit passes (not
`--check-config`). Preflight runs that program's own `--check-config` with them under the release
running `deploy-upgrade`, before anything is stopped, and the post-install smoke runs it again.
A refused configuration blocks the upgrade; see the [deploy check](deploy-check.md#startup-checks).
The stored-state check (`state.stored_specs`, `state.stored_attempts`) runs only at the current
schema: for a release that carries a migration it is skipped in preflight and first runs in the
post-migrate smoke, after the stop and restart. A spec it finds then blocks its campaign (not
failed) until a fix or a rollback.

**Service venvs (optional).** A service that runs from its own virtualenv (for example the
reasoning service) declares `"venv": "/abs/path/to/venv"`. Then the plan also needs
`install_source` (a checkout or built wheel path; default `repo_root`) and may set
`venv_install_timeout_seconds` (30 to 1800, default 600). Under `--execute`, after the services
stop, the backup, the migration and the config fixes, and before any restart, the release is
`pip install`ed with each distinct venv's own `bin/python`, and the version it reports is read
back (and must equal the control plane's, when known). The receipt gets `service_venvs`: per venv
the path, services, release (`source_revision`), installed version, `ok` and `error_class`
(`pip_failed`, `timeout`, `version_unreadable`, `version_mismatch`, `not_attempted`, or an OS
error name). A failed install stops the run before any restart and leaves the services stopped.
A venv without an executable `bin/python` blocks preflight, and the dry run lists each planned
install. Details: [ADR 0161](decisions/0161-deploy-upgrade-service-venvs.md).

**Focused tests (optional).** Four more plan fields add a test gate before anything stops
([ADR 0117](decisions/0117-focused-test-selection.md)). All are optional and the step is
disabled by default.

| Field | Meaning |
|---|---|
| `from_revision` | the revision being upgraded from; the range is `from_revision..source_revision` |
| `focused_tests` | `true` to enable the step (needs `from_revision` and `source_revision`) |
| `focused_tests_jobs` | concurrent pytest jobs, 1 to 4 (default 2) |
| `repo_root` | absolute path of the repository checkout (default: the working directory) |

When enabled, preflight adds the finding `tests.focused`. A dry run lists the selected test files
and runs nothing. Under `--execute` it runs them in preflight, before the backup, the migration
and any service stop, so a failure costs no downtime. A failing run, ANY changed file that no
focused test maps to (the upgrade never falls back to the full suite; files the overrides file
declares safe under `[unmapped] safe` are exempt and listed), a range git cannot resolve, or a
checkout that is not at `source_revision` blocks the upgrade. The range is the exact difference
between the two releases, also when `from_revision` is not an ancestor. With no repository checkout at
`repo_root` (no `tests/` and `src/`, as on a packaged install) the step is skipped and the finding
says so. The receipt gets a `focused_tests` key (range, jobs, selected files, smoke set, unmapped
and declared-safe files, what a cap cut, broad changes, selections narrowed by an override, result,
duration) only when the step is enabled.

**Backup.** A database already at the new schema gets the validated `tessera backup` under
`max_backup_bytes`. An older database cannot be backed up that way, so it gets a pre-migration
snapshot (the database file, same bound, with a manifest of its schema version and digest). Restore
it with `tessera deploy-rollback --plan PLAN --receipt RECEIPT` (services must be stopped; it
verifies the digests, keeps the replaced database as `tessera.sqlite3.pre-rollback`, restores the
configs the upgrade rewrote, writes a receipt and starts nothing), then start the release that
wrote the snapshot. `tessera restore` does not take it. The command refuses with
`rollback_below_plan_feature_floor` when the state already uses a one-way feature the snapshot's
schema predates; see [compatibility](compatibility-matrix.md#rollback-floor).

**No migration: a checkpoint, not a copy (ADR 0297).** `backup_mode` defaults to `"full"`.
`"auto"` is opt-in: set `"backup_mode": "auto"` in the plan, or pass `--auto-backup` for one run
(it cannot be combined with `--full-backup`). A checkpoint creates no new restore point, so the
newest scheduled backup (ADR 0285) must stand in for it. Auto therefore reads the scheduled
backup pass receipts (only the receipt files, never the database) and needs a complete,
verified scheduled backup no older than `scheduled_backup_max_age_hours` (1 to 336, default
26). The preflight reports this as `scheduled_backup` (`latest.name`, `latest.finished_at`,
`latest.age_hours`, `max_age_hours`, `fresh`) and warns when it is missing or too old. The
backup step reads it again and records it as `backup.latest_scheduled_backup`. When it is
missing or too old, the step takes the full backup: `backup.effective_mode` is then `full` and
`backup.checkpoint_refused` names the reason. With auto in effect and a database already at the
release's schema, the backup step copies nothing: it checks the
stopped database (empty WAL, SQLite header, file size equals `page_size * page_count`,
`PRAGMA quick_check` unless `checkpoint_quick_check` is `false`) and writes
`checkpoint-manifest.json` with the schema version, size and a digest of `sqlite_master`. Any
doubt takes the full backup instead and the receipt records why (`backup.checkpoint_refused`).
`"backup_mode": "full"` (the default) or `--full-backup` always copies. A checkpoint has nothing to roll back:
start the previous release; the scheduled backups are the restore points. Extra state
directories always get the full backup.

**Memory.** The snapshot's digest, the rollback's copy of it and the config-file copies are streamed
in fixed-size chunks, so they do not hold a whole file in memory. Migrations are not covered: they
still load whole tables, and peak memory is not measured end to end. If a config's saved copy cannot
be written back, the rollback receipt lists it under `configs_not_restored` and still succeeds.

**Who migrated.** The receipt records the stored schema version at each boundary (`schema_trace`: at
preflight, after the services stop, in the backup snapshot, just before the migrate step and after
it). The migrate step says what it did: "migrated schema vN to vM in this step", or "nothing to
migrate" when the schema was current from the start. If the version moved before the step began, the
step is not credited: its detail and `warnings` name the window (while the services stopped, during
the backup, or between the backup and the migrate step), `early_migration` records it, and the backup's
own schema version shows whether the snapshot holds the old schema. A boundary whose stored version
cannot be read is skipped, so the window widens to the nearest readable boundaries ("before the backup was
taken", "before the migrate step began"); when only the snapshot's version is missing between the stop and
the migrate step, the window is named generically ("between two steps").

**On failure** the run stops at that step and the receipt says which. Config keys are dropped only after the
migrate succeeds. A failed backup restarts the stopped services unless a migration is pending (the
new release would fail against the old schema), in which case they stay stopped; after the migration they are left as they are and the receipt names the backup.
Exit status: 0 done (or planned), 1 a step failed, 2 a bad plan.

**Extra state directories.** A second service with its own state directory (for example the local control
plane, which otherwise answers `503 schema_mismatch` after a schema bump) is listed in the plan as
`"extra_state_dirs": ["/abs/path", ...]` (absolute, distinct from `state_dir` and from each other; default
none, which changes nothing). Each directory must be writable and is schema-checked in the preflight. After the main
migrate succeeds, each one in order gets a `backup:<i>` step (the backup directory is created if missing, the
backup is `backup-extra<i>-<UTC>` under `backup_dir`, and it is verified against its digest), then a
`migrate:<i>` step; a directory already current is a no-op. The first failure stops the run, leaves the
services stopped like a failed main migrate, and never touches later directories. The receipt records each
directory's backup and schema versions under `extra_state_dirs`. List every service that writes to an extra
state directory (for example `tessera-local-control`) in `services` with a `stop_argv`, so its database is
quiescent during the backup and migrate. Distinctness is checked after normalization (`..` segments, trailing
slashes and, for paths that exist, symlinks), so two spellings of one directory are rejected. When the plan has
extra directories and at most one service with a `stop_argv`, the preflight and the receipt carry a warning per
directory (never a blocker). A backup without a recorded digest must contain a non-empty `snapshot.sqlite3`.

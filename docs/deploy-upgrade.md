# Deploy upgrade

`tessera deploy-upgrade` runs an upgrade as one checked command: preflight, backup, migrate,
install the release into the service virtualenvs, switch the [release link](#the-release-link) if the
plan has one, pin the executor config to the installed source, restart the services in order, wait
for health, check that every service runs the installed code, a fixed cheap smoke,
[removal of older automatic backups](#older-automatic-backups) and a receipt. It is a dry run until you
pass `--execute`. Design and limits: [ADR 0099](decisions/0099-deploy-upgrade.md); the preflight is
the [deploy check](deploy-check.md).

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
  "repo_root": "/srv/tessera/checkout",
  "service_venv": "/opt/tessera/.venv",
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

List every Tessera service on the host that runs from the installed release: `control`, a local
control plane, the development poll, the Salad guardian (`salad-safety`), the agent host (`agents`)
and any other. At most 16. `service_venv` is the virtualenv they run from. The agent host needs both
commands, so that it is restarted on the new code, checked, and given a new
[manifest](#every-service-runs-the-installed-release):

```json
{
  "name": "agents",
  "stop_argv": ["systemctl", "stop", "tessera-agents.service"],
  "restart_argv": ["systemctl", "start", "tessera-agents.service"],
  "health": {"kind": "http", "url": "http://127.0.0.1:8765/health", "timeout_seconds": 5}
}
```

The agent host has no health endpoint, so the `health` of this example only asks the control plane it
reports to. For a unit that runs `tessera_agent.agent_supervisor`, or is named
`tessera-agents.service`, the command therefore also checks the agent host itself. No plan setting
turns this on, so it applies to existing plans too. `health:agents` passes only when the
configured check passes and the unit's main process has reported a completed start and then keeps
running. `verify-services` then checks that it runs the release.

- **The signal.** Once its credential and manifest are accepted, at least one agent is configured and
  nothing can refuse the start any more, the host names its process `agents-ready`. The command reads
  `/proc/<MainPID>/comm`, which needs no access to the private state directory and no change to the
  unit. By hand: `cat /proc/$(systemctl show -P MainPID tessera-agents.service)/comm`. A wrapper
  script must `exec` the host, so that the host is the unit's main process. One refused agent does
  not refuse the start: see `tessera agent status`.
- **A refused start** fails the deploy at `health:agents` after `health_wait_seconds`, with the unit's
  state and exit status, for example `not running (failed, exit status 78: start refused, see its
  journal)`. So does a host that is stopped, waits for a restart, or runs without reporting. The
  codes are in [hosted agents](hosted-agents.md#when-the-service-refuses-to-start).
- **An exit just after the start.** Once the host has reported a completed start, the step watches
  its unit for 10 more seconds. If the process exits or is replaced in that time, the step fails with
  "exited after its start"; the reason is in the unit's journal. This watch needs a unit whose own
  command names `tessera_agent.agent_supervisor`, not a wrapper script.
- **It is never only a warning**, even when the host was already down before the deploy. To deploy
  while it stays stopped, leave it out of the plan. List it last: services after it are not started
  when it fails.
- **Resume.** Fix the cause, start the unit, and use `--resume-from health:agents`, which does not
  restart it. A resume at an earlier step restarts the host and needs it stopped: `systemctl` must
  show the unit `inactive` or `failed` with no main process. A unit that is still stopping or
  starting, waits for an automatic restart, or cannot be read refuses the resume. A control plane
  that is up no longer counts as a running agent host.
- **An older release** does not report a completed start. A host left on one with
  `allow_undeclared_venvs` fails this check. When a run ends before it changed anything and starts
  the services again, it checks only that the host runs.

### Every service runs the installed release

A restart before the install leaves the old code in memory, and a service the plan leaves out is
not restarted at all. Both look like a finished deploy. For services managed by systemd the command
therefore checks the order, before it stops anything and again after the restart. Design:
[deploys verify the running code](decisions/0356-deploy-verifies-running-code.md).

The unit is read from a `restart_argv` of the form `systemctl start UNIT` or `restart UNIT`
(`sudo` and `--user` are understood). A service restarted by a wrapper script names it with
`"unit": "tessera-control.service"`. A service with no unit is not inspected, and a plan with none
behaves as before.

**Before the stop** (dry run and `--execute`), the preflight refuses:

| Finding | Meaning | Do this |
|---|---|---|
| `service.<name>.venv` | the unit runs from a virtualenv this plan does not install, and that virtualenv does not hold the release: the restart would run the old code | set `service_venv` (or the service's `venv`) to it |
| `service.<name>.venv`, naming a checkout | the unit runs an editable install of a checkout that is not the release | update that checkout to the release |
| `units.<unit>` | a running `tessera*` unit is not in `services`, and the plan replaces its code or it already runs older code. Naming it in `units_not_restarted` is not enough | add it to `services` with its `stop_argv` and `restart_argv`; to leave it on the older code, see below |
| `service.<name>` | the unit is not loaded, or `systemctl` cannot show it | fix the unit name |
| `service_venv.<n>.*`, `install_source` | the install would fail after the services stopped | see [before the install](#before-the-install) |

A release already installed into the virtualenv before the run passes the first check, because the
files are compared with the release. Two opt-outs turn a refusal into a warning in the receipt,
whose `result` is then `ok_with_warnings`:

- `"allow_undeclared_venvs": true`, for the virtualenv of a plan service.
- `"units_not_restarted": ["tessera-example.service"]` together with `"allow_stale_units": true`, for
  a running unit. It keeps running older code until you restart it. A named unit whose code the plan
  does not replace, and that is not older than its code, needs no `allow_stale_units`.

**After the restart**, the step `verify-services` reads each unit's main process and its
virtualenv. It fails the deploy (exit status 1) when a process started before the newest installed
`tessera_*` file was written, when a plan service is not running or cannot be read, or when its
virtualenv does not hold the release. The receipt's `service_processes` has one row per unit:
`service` (null when it is not in the plan), `unit`, `venv`, `editable`, `checkout`, `pid`,
`started_at`, `installed_at`, `status` (`current`, `stale`, `not_the_release`, `not_running`,
`not_installed`, `editable_unresolved` or `unreadable`), `ok`, and `reason` when it is not ok. After a failure, restart the named unit yourself and continue with
`--resume-from verify-services`, which restarts nothing.

- A Salad guardian or executor follows the same rules, and nothing restarts one that is not in the
  plan: a restart can end a paid run ([below](#salad-routes-in-flight)). To deploy without it while
  a route executes, name its unit in `units_not_restarted` and set `allow_stale_units`; it is then a
  warning in the receipt. Restart it in its own deploy when no route executes.
- **Editable installs.** A virtualenv with `pip install -e` holds no package files; its `.pth` file
  makes Python import a checkout. The row then has `"editable": true` and the `checkout`. That
  checkout's `tessera_*` packages must match the release, and the process must have started after the
  newest source file in them was written. Optional packages installed editable are compared the same
  way. The deploy never changes the checkout: update it to the release before you deploy.
- `editable_unresolved` is a warning: it is an editable install, but no `.pth` file names a directory
  that holds `tessera_control` (a moved or deleted checkout, or an import hook instead of a path).
- `not_installed` is a warning: the unit names no virtualenv that has `tessera_control` (a source
  path in `PYTHONPATH`, for example), so there is no install time to compare.
- The check needs `systemctl` and `/proc`. It compares times and files; it does not ask the service
  which version it runs.

**The agent host's manifest.** The agent host refuses to start (`catalog_digest_mismatch`) when its
`platform-agent-manifest.json` is from a release with other tools. When the plan has the unit that
runs `tessera_agent.agent_supervisor`, the step `agent-manifest` regenerates the file its
`--manifest` names, with the release just installed and before any restart. The file is replaced only when
it differs; `agent_manifest` in the receipt has both digests.

The agent host accepts the file only if root owns it and its directory, and nobody else can write
either. Run as root, the deploy leaves them so (`root`, 0644 for the file, no write for group or
others on the directory; a sticky shared directory such as `/tmp` is not changed). A deploy that does
not run as root cannot, and its preflight refuses the plan before anything is stopped. If the file is
still not acceptable after it was written, the step `agent-manifest` fails before any restart. Its
`error_class` is `manifest_owner_untrusted`, `manifest_writable_by_others`,
`manifest_directory_owner_untrusted` or `manifest_directory_writable_by_others`. Correct the owner or
mode and use `--resume-from install-venvs`, or `config-fixes` when the plan installs no virtualenv.
`agent-manifest` itself is not a step you can resume from.

Set `"agent_manifest": "/abs/path"` for a host that
is not a systemd unit, or `false` to regenerate it yourself, for example as root after a deploy that
does not run as root. A host without agents has no such step.
After a rollback, regenerate the file with the release you went back to.

### The release link

Some hosts run services through a symlink that names the current release directory. A service that
reads static files through that link once, at its start (the remote web interface, for example), keeps
serving the previous release when it is restarted before the link is switched. Let the command switch
the link, so that the order is always right:

```json
"release_link": {"link": "/opt/tessera/current", "target": "/opt/tessera/releases/0123456789ab"}
```

Also set `"serves_assets": true` on each service in `services` that reads files through the link at
its start. It needs `release_link`. Both fields are optional; without `release_link` the command
leaves any such link to you, and you must switch it before the services restart.

- **Before the stop**, the dry run and `--execute` refuse the plan (`plan.release_link`) unless
  `target` is an existing directory and not itself a symlink, the link's parent directory exists and,
  if the link must change, is writable, and `link` is a symlink or does not exist yet. Both paths are
  absolute, and `target` must not be the link or below it. The dry run says what the link would be
  switched from and to, or that it is already right.
- **The switch** is the step `switch-release`: after the installs and the agent host's manifest, and
  before the first restart. The link is replaced in one atomic rename. If the step fails, no service is
  restarted.
- **The receipt** has `release_link` with `link`, `target`, `previous_target` (null when there was no
  link), `changed` and `ok`.
- **Resume.** Every resume runs the step again before it restarts anything. A resume that restarts no
  service, such as `verify-services` or `smoke`, only checks the link and fails if it does not point
  at `target`; run the full upgrade again. After a failed `switch-release`, resume from
  `switch-release`. If the failed run was itself resumed at a later step, resume its receipt from that
  same step.
- **Refused resume.** A resume is refused when it would not restart a service with `serves_assets` and
  the earlier receipt does not show that the link was switched first, or the link no longer points at
  `target`. Run the full upgrade again.
- **Rollback.** `tessera deploy-rollback` does not switch the link back. Point it at the previous
  release yourself before you start that release; `previous_target` names what the link held before
  that run.

### The executor source pin

An executor config's `source_revision` records the release commit and a digest of the installed
source, and the executor refuses to start with another one. The step `refresh-source-pin` writes it
for each of the plan's `executor_configs`, with the plan's `source_revision` as the commit.

- **When.** After `install-venvs`, `agent-manifest` and `switch-release`, and before the first
  restart, so that the digest is that of the release just installed. The dry run always lists the step,
  because a pin that is right before the install is not right after it. Before this step existed, the
  pin was written with the config fixes, before the install, and the smoke could fail with
  `config.N.source_pin`.
- **What is measured.** The `.py` files of `tessera_control` and `tessera_worker` in the service
  virtualenvs that the plan installs, because the executor checks the pin against the source it runs
  from. An editable install is measured in the checkout it imports from. If the plan installs no
  virtualenv, the package directory that the `tessera` command itself runs from is measured. The
  release link has no effect on the digest: source that is reached through a symlink is refused.
- **What must agree.** The smoke and `tessera deploy-check` measure the package directory that the
  command runs from. So the step fails, and changes no pin, when that source differs from the
  installed one, when two service virtualenvs of the plan differ, or when one cannot be measured.
- **Where to run the command.** From a service virtualenv that the plan installs, or from a checkout
  of the release being deployed, provided that its `tessera_control` and `tessera_worker` sources are
  the same as the installed release: no stray or modified `.py` files. This is checked only after the
  install, when the services are stopped, so check first that
  `git status --short --ignored --untracked-files=all src` lists no `.py` file.
- **An executor outside the plan's virtualenvs** is not measured. Name its virtualenv in the plan
  (`service_venv` or the service's `venv`).
- **The originals** are copied beside the backup in `config-fixes`, before the first change to a config.
  The step checks those copies against the receipt first and changes nothing when one is missing or
  differs; then run the full upgrade again.
- **If it fails**, no further service is restarted and the backup is kept. The detail of the step says
  why: `command_source_differs` (run the command from the service virtualenv or a clean checkout),
  `venvs_differ` or `source_unmeasurable` (run the full upgrade again to reinstall),
  `config_copies_missing`, or `source_pin_failed` (for example, the config cannot be written).
  Unless the full upgrade must run again, correct the cause and resume from `refresh-source-pin`. If
  the failed run was itself resumed at a later step, resume its receipt from that same step.
- **Resume.** Every resume runs the step, also one at `verify-services` or `smoke` and one of a receipt
  from an older release. A pin that is already right is left alone. If the pin changes while services
  that the resume does not restart are running, a warning names them: restart the executor if it is one
  of them, because it keeps the config it read at its start.
- **The receipt** lists each rewrite in `fixes` as `refresh_source_pin`. A resumed receipt can show an
  earlier one too, with `carried_from`; the one without `carried_from` is the current pin.

A plan without `source_revision` or `executor_configs` has no such step.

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
  fails after halts as before. The agent host is the exception: its
  failure is never only a warning (see above). Name core services exactly as above, or they count
  as minor.
- **Resume.** After a failed `--execute`, fix the cause and continue from the step it failed at:

  ```
  tessera deploy-upgrade --plan PLAN --execute --resume-from health:development-poll \
      --receipt /var/lib/tessera/deploy-receipts/deploy-...json
  ```

  Resumable steps are the idempotent ones after the migrate: `config-fixes`, `install-venvs`,
  `switch-release` (when the plan has a [release link](#the-release-link)), `refresh-source-pin` (when
  it has an [executor config](#the-executor-source-pin)), `restart:<service>`,
  `health:<service>` (waits for health without a restart), `verify-services` and `smoke`. The step must be the one the receipt failed at (a failed `install-venv:<venv>` or
  `agent-manifest` resumes as `install-venvs`, the latter as `config-fixes` when the plan installs
  no virtualenv); an earlier step ("already passed") or a later one ("would skip") is refused, as
  are a receipt outside the plan's `receipt_dir` or with a broken digest, a different
  `source_revision` or installed release, a stored schema that is not the latest or differs from
  the receipt's post-migrate version, and a failure at or before the migrate (run the full upgrade
  again: it takes a fresh backup). Services before a resumed start point get a health wait, not a
  restart, and every resumed health wait needs a health file written after the resume started.
  A resume refuses while a stoppable service it would restart reports healthy (it runs no lease
  guard): stop a unit you started by hand first. It also refuses while `systemctl` cannot show the
  unit of such a service, which could be an agent host under another name; nothing has changed
  then, so run the same command again once `systemctl show` works. A receipt can be resumed once; after that,
  resume from the newer receipt. The new receipt has a `resume` block (step, start time, the old
  receipt's digest and failed step) and keeps the old receipt's backup, so `deploy-rollback`
  works with either receipt.
- **What a resumed receipt shows.** A resume does not repeat the restarts, virtualenv installs and
  agent manifest that the earlier run finished. It copies their rows into its own `services`,
  `service_venvs` and `agent_manifest`; `carried_from` in a copied row is the `receipt_sha256` of the
  receipt that first recorded it. The earlier `fixes` are copied in the same way, and the earlier
  `warnings` are kept as they were, for example about missing dependencies of an optional package.
  Warnings from a step that the resume repeats are not copied: the step warns again if the cause is
  still there. The other steps before the resume point, such as the stops and the migration, are only
  in the earlier receipt. The resume checks this again:
  - The `resume-check` step refuses when the old receipt lacks one of those rows, when a virtualenv
    no longer holds the release, or when the manifest file changed. Nothing was changed, so you can
    correct the cause and resume the same receipt; when a row is missing, run the full upgrade again.
  - The health of every service that is not restarted is checked again. A resume at `verify-services`
    or `smoke` records this as `recheck-health:<service>`. If one fails, restart that service yourself
    and resume the new receipt from `verify-services`, or from `smoke` when the plan has no
    `verify-services` step. Neither restarts anything.
  - `verify-services` runs again, so `service_processes` describes the processes running now.

  `service_processes` is empty when no service in the plan is a systemd unit, `service_venvs` when the
  plan installs no virtualenv, and `agent_manifest` is null when the plan has no agent host or sets
  `"agent_manifest": false`. The same holds for a deploy that was not resumed.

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
A plan that leaves a running guardian out names its unit in `units_not_restarted` and sets
`allow_stale_units` ([above](#every-service-runs-the-installed-release)).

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

**Service venvs.** `"service_venv": "/abs/path/to/venv"` is the virtualenv every service runs from.
A service that runs from another one (for example the reasoning service) declares its own
`"venv"`. Then the plan also needs
`install_source` (a checkout or built wheel path; default `repo_root`) and may set
`venv_install_timeout_seconds` (30 to 1800, default 600). Under `--execute`, after the services
stop, the backup, the migration and the config fixes, and before any restart, the release is
`pip install`ed with each distinct venv's own `bin/python`, and the version it reports for the
`tessera-control` distribution is read back (and must equal the control plane's, when known). The
receipt gets `service_venvs`: per venv the path, services, release (`source_revision`), installed
version, `ok` and `error_class` (`pip_failed`, `timeout`, `version_unreadable`, `version_mismatch`,
`content_mismatch`, `source_unreadable`, `source_copy_failed`, `not_attempted`, or an OS error
name). A failed install stops the run before any restart and leaves the services stopped.
A venv without an executable `bin/python` blocks preflight, and the dry run lists each planned
install. Details: [ADR 0161](decisions/0161-deploy-upgrade-service-venvs.md).

When `install_source` is a checkout, pip installs from a temporary copy of it, made once per run in
the system temporary directory (`TMPDIR`) and removed afterwards. pip builds in the directory it is
given, and a `build/` left there by an earlier release would put modules deleted since then into the
install. The checkout is never built in or changed, and a stale `build/` in it needs no cleanup.

- Not copied: top-level `build/`, `dist/`, `experiments/` and hidden entries; `desktop/out/` and
  `desktop/release/`; and anywhere `*.egg-info`, `__pycache__`, `node_modules`, virtualenvs,
  symlinks and special files. Symlinks are never followed.
- `source_copy_failed`: the copy could not be completed, for example because the temporary directory
  is full, a file in the checkout cannot be read, or the copy would exceed 100,000 entries or 2 GiB.
  Nothing was installed into any venv. Fix the cause and resume.
- A run that is killed can leave a `tessera-install-*` directory in the temporary directory; it is
  safe to delete once no upgrade is running.
- A wheel is installed directly, without a copy.

#### Before the install

A failed install leaves the services down, so the preflight (dry run and `--execute`) reads each
virtualenv the plan installs into and refuses what would fail. It changes nothing in them.

| Finding | Meaning | Do this |
|---|---|---|
| `install_source` | the release source does not exist, or cannot be read or copied completely | fix the path or the named problem |
| `service_venv.<n>.pip` | the virtualenv's Python cannot run pip | recreate the virtualenv |
| `service_venv.<n>.writable` | this user cannot replace files in site-packages or a package directory | fix the owner, or run as the user that owns it |
| `service_venv.<n>.record` | an installed distribution has no readable `RECORD`, so pip cannot uninstall it | recreate the virtualenv |
| `service_venv.<n>.content` | a `tessera_*` package holds a file that pip did not record and the release does not have, or a symlink or unreadable entry | remove the named files, or recreate the virtualenv |

pip removes only the files its `RECORD` lists. A module left by an interrupted install, a second
`dist-info` of the same distribution or a copy by hand therefore survives a successful install and
ends in `content_mismatch`. Files the old release recorded, files the new release writes, bytecode
and hidden files are not findings. The check cannot foresee a pip failure, a full disk, or a
checkout that changes during the upgrade.

#### After the install

The version does not change between releases, so it cannot show a stale install. The upgrade
therefore also compares the sha256 of every installed `tessera_*` package file in the venv's
site-packages with the same file in `install_source` (a checkout's `src/`, or the wheel):

- `content_mismatch`: a file differs, is missing or is extra, a package is absent, or an installed
  file is a symlink or cannot be read. A checkout is compared itself, not its temporary copy, so
  changing it during the upgrade also ends here. The receipt's `service_venvs[].mismatched_files`
  names the first 20 files, as a `path` relative to site-packages and a `kind` (`changed`, `missing`,
  `extra`, `symlink` or `unreadable`); `mismatched_total` counts them all. No content is recorded.
- `source_unreadable`: `install_source` exists but is not a readable checkout or wheel (an sdist,
  a tree without `tessera_control`, a symlink inside a package). The install cannot be verified, so
  it is not reported as good.
- An `install_source` that does not exist is not compared: pip fails on it first (`pip_failed`).
- pip skips a wheel whose version is already installed, whatever it contains. A wheel that does not
  match after the normal install is installed once more with `--force-reinstall --no-deps` and
  compared again. Each of the two installs may take `venv_install_timeout_seconds`, so allow twice
  that per venv.
- Bytecode and hidden files are ignored. From a checkout, a data file that the build did not install
  is not an error; one that is installed must match.

**Optional packages.** The optional workspace packages (`packages/*`: the Trading packages, the
connectors, the R2 storage provider and the others) are separate distributions. In the same step,
after the release itself and before any restart, each one a venv already has is reinstalled from the
release, in name order, with one `pip install --force-reinstall --no-deps`, and its files are
compared with its own directory by the same rules. A package that is not installed is never added,
unless the plan lists it:

```json
"install_optional_packages": ["tessera-materials", "tessera-materials-surfaces"]
```

- A listed package goes into every service venv of the plan. A name the release does not have is
  refused in the preflight.
- The receipt's `service_venvs[].optional_packages` has one row per package: `name`, `version`,
  `action` (`reinstalled`, `installed` or `not_in_release`), `was_editable`, `ok` and
  `error_class`. A package that fails, or whose files differ afterwards, fails the step and leaves
  the services stopped.
- `not_in_release` is a `tessera-*` distribution that this release does not contain. It is left as
  it is, with a warning.
- An editable install is replaced by an ordinary one, so the service runs the release.
- No dependency is installed. What `pip check` reports for these packages, for example a dependency
  the release added, is a warning: install it yourself.
- When `install_source` is a wheel, the packages come from the checkout at `repo_root`.
- The install may take `venv_install_timeout_seconds` once more per venv.
- Installing a package does not enable its module ([research modules](research-modules.md)).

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

#### Older automatic backups

After an upgrade whose smoke passed, and just before it writes the receipt, the command removes older
automatic backups from `backup_dir`. It keeps the newest 2 full ones that are verified restorable. This
is on by default, also for existing plans. To keep more, set `"keep_auto_backups": N` in the plan or pass
`--keep-auto-backups N` for one run, which overrides the plan. A number below 2 is refused. A failed
upgrade removes nothing. A resume that finishes removes them too; pass the option again there, since a
resume does not take it over from the earlier run.

- **Automatic** is decided by the name: `backup-<stamp>` (this command) and `backup-auto-<stamp>` (the
  [scheduled backup](recovery.md#scheduled-backups-retention-and-disk-guard), when it writes to the
  same directory). A `backup-<stamp>` goes together with its `backup-<stamp>-configs` copies.
- **Only full backups count.** A pre-migration snapshot holds the database without the artifact
  objects, so it never takes the place of a full backup. The newest snapshot stays as the rollback
  point; older ones are removed only while at least 2 verified full backups remain. Copies of one
  backup count once.
- **Never removed:** the backup of this deploy, backups with any other name, `backup-extra<N>-<stamp>`,
  symlinks, checkpoints, and directories without a manifest. To keep a backup for good, copy it
  out of `backup_dir`.
- **Verified restorable** means that the backup is read in full and passes restore's or the rollback's
  own checks. Before each removal the kept full backups are re-checked by manifest and on-disk identity,
  without reading an unchanged one in full again, and the removals stop if one no longer passes.
  Reading large backups takes time; the services are already running then.
- **A backup that fails the check** never counts as one of those kept. When the storage retention policy
  below applies, it is left to that policy, which can quarantine it. Otherwise it is removed only when its
  content is definitely wrong, nothing in it changed for a day, and at least 2 verified full backups remain.
  One that could merely not be read is kept.
- **The [storage retention policy](recovery.md)** also applies when its `backup_root` is this
  directory. The number of full backups kept is then the highest of `keep_auto_backups`,
  `backup_keep_last` and `backup_min_restorable`. A scheduled backup is removed only when the policy's
  own rules select it and its pruning is on, so all of them stay without such a rule, with
  `scheduled_backup_prune: false`, or when that field is unset and neither `auto_apply` nor
  `scheduled_backup` is `true`. Verified full backups of an older schema all stay here, as rollback
  points. Backups the policy keeps for a reason of its own, such as rollback points and
  `backup_keep_daily`, stay too. Low disk space is left to the policy's own pass. If the policy file
  cannot be read or is invalid, nothing is removed and the receipt has a warning.
- **Rollback.** `deploy-rollback` needs the backup its receipt names. Once that backup is removed, the
  older receipt can no longer be used.

The receipt's `backup_retention` has `keep`, `floor` (the number of full backups that applied),
`policy` (`status`: `none`, `applies`, `other_directory` or `invalid`; when it applies also its two
minimums and, in `held`, the backups that stayed because of it), `mode`, `examined`, `kept`,
`pruned` (name, bytes,
whether it was verified, and what happened to its config copies), `skipped` with the reason, and
`error`. An error, for example because another retention or backup pass is running, is only a warning:
the upgrade stays successful and its `result` does not change. A dry run that nothing blocks makes the
same checks, removes nothing and lists `would_prune` instead of `pruned`; `expects_new_backup` says
whether the upgrade itself will take a backup, and `expects_full_backup` whether that is a full one,
for which one place is left. A pending migration takes a snapshot, which fills no place. With
`backup_keep_daily` the dry run can list fewer backups than the upgrade then removes.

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

**Result.** The receipt's `result` is `ok`, `ok_with_warnings` or `failed`. `ok_with_warnings` means
that every step passed but `verify-services` could not show that every service runs the release: a row
in `service_processes` is not `ok`, or the check left a warning. It is a finished deploy: the exit
status is 0, a [deploy request](deploy-request.md) ends as `fired`, and there is nothing to resume.
Read `warnings`, then restart or fix the named service. Other warnings, for example about an
optional package's dependencies, leave the result `ok`.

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

## Receipts and records across a crash or power loss

Every record and receipt the deploy commands write (deploy receipts, fix receipts, rewritten
configs, [deploy request](deploy-request.md) records) is written to a temporary file, synced,
renamed into place, and then its directory is synced too. If that last sync fails the command
reports an error: the file is in place, but it might not survive a power loss. When the file was a
config rewritten by a fix, the command stops before it writes the fix receipt, so the config can be
changed with no receipt for it. Compare the config with your copy of it before you run the command
again: the fix may find nothing left to do and then writes no receipt either. A filesystem that does
not support syncing a directory fails the same way; keep these directories on one that does.

A deploy request upgrades **at most once**. It writes the `fire` receipt, then marks the record
`firing`, and only then starts the upgrade. Each receipt is written before its record is saved, so a
crash between the two leaves receipts the record does not count. The next `tick`, `cancel` or
`create` that reads the open request first adopts them, so no sequence number is used twice and the
next receipt chains to the last one on disk:

| Receipts found ahead of the record | What happens |
|---|---|
| `waiting` | The record takes its blockers and the request continues. |
| `fire` while the record is still `pending` | It is never fired. The next tick ends it as `failed` (`fire_interrupted`), even though the upgrade may not have started. Check the services and the deploy receipts, then make a new request. |
| `cancelled`, `refused`, `fired` or `fire_failed` | The request had already ended: the record takes that status and reason, and no second receipt is written. |
| Damaged, forked or with a gap | The chain cannot be continued. The request ends as `failed`: `fire_interrupted` if any of its receipts is a `fire`, else `receipt_chain_broken`. The final receipt chains to the last good one and is numbered above every receipt on disk. |

A crash while a request is being created can leave a `requested` receipt with no record. No request
exists then, and a new one gets a new id.

## Provider trust file in the deploy check

`tessera deploy-check --providers-file FILE --trust-file FILE` also validates the provider trust
file and reports it as `providers.trust`. The path must be absolute, and `--trust-file` without
`--providers-file` is refused with status 2 before any fix is applied. Without the flag nothing about
trust is reported. `deploy-upgrade` does not check a trust file.

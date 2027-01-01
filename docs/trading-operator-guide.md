# Trading operator guide

`tessera_trading.operator_cli` is a small command-line tool that answers three questions about
the optional Trading module: what is installed, what is wrong and how to fix it, and whether an
instance is set up for dry-run/paper research. It only reads the instance.

The module itself is described in [Trading module v1](trading-module-v1.md). To create an
instance, follow [A standalone Trading instance](trading-standalone-instance.md).

## Safety model

- **It authorizes nothing live.** Live and broker trading are out of scope. The tool does not
  place, simulate or approve an order, and no result of it is a permission to trade. Every
  report says so, and every JSON report carries `"authorizes_live_trading": false`.
- **It never writes to the state directory.** SQLite is opened read-only with
  `PRAGMA query_only`, and a write-ahead-log (WAL) database is opened so that SQLite does not
  create `-wal` or `-shm` files. The tool never creates, migrates or repairs a database. Outside
  the state directory, Python can write `__pycache__` bytecode in the package directory when it
  runs the tool.
- **It reads one consistent snapshot under a short lock.** The whole database read is one read
  transaction that holds SQLite's shared read lock from start to end. Meanwhile no other process
  can change the journal mode, and in rollback-journal mode a commit by the control plane waits
  for the read to end. A control plane that stops during the read leaves its own `-wal` and `-shm`
  files in place for its next start. The exception is a cleanly closed WAL database, which is read
  without locks: a control plane that starts writing meanwhile can disturb that read. The side-file guarantee relies on POSIX file locks: where Python has no `fcntl`
  module (Windows), a journal-mode change or a stop of the control plane at the moment the tool
  opens the database can still make SQLite create or delete those files.
- **It uses no network and starts no process.** It changes no module state: enabling and
  configuring the module stay proposals that the owner approves.
- **Its output is safe to share.** It holds statuses, versions, booleans, counts and fixed codes.
  It never holds a config, a plan, a path, a secret, the value of an environment variable or the
  text of an exception.

Tests: `tests/test_trading_operator_cli.py`.

## Setup

Install core and Trading into one environment, as in
[Install core and Trading](trading-standalone-instance.md#1-install-core-and-trading-from-one-commit-not-verified-by-the-test).
There is no separate command to install. Run the module with that environment's Python:

```sh
python -m tessera_trading.operator_cli {status,doctor,readiness} [--json] [--state-dir PATH]
```

- Use the same environment as the control plane, and run as the user that owns the state
  directory. The tool reports on the environment it runs in, not on a running service.
- `python -m` imports the `tessera_trading` package first, which needs `tessera-control` to be
  importable. If core is missing or broken, see [Troubleshooting](#troubleshooting).
- `--json` and `--state-dir` may come before or after the command.

The state directory is `--state-dir` if given, else `TESSERA_STATE_DIR`. With neither, the
installation is still checked and every instance check is `skip`. The current directory is never
assumed to be an instance.

## Commands

| Command | Reports |
| --- | --- |
| `status` | versions, schema, module state and config mode, then any check that is `warn` or `fail` |
| `doctor` | all 15 checks in a fixed order, with a `fix:` line for each one that is not `ok` |
| `readiness` | a verdict, the six [readiness stages](#readiness-stages-and-verdicts) and what blocks them |

All three run the same checks. They differ in what they print and in their exit code:

| Command | Exit 0 | Exit 1 |
| --- | --- | --- |
| `status` | otherwise, even when other checks fail | a state directory was named and its database cannot be read |
| `doctor` | no check is `fail` (`warn` and `skip` do not count) | any check is `fail` |
| `readiness` | every stage is ready | any stage is blocked |

A usage error, such as an unknown command or an empty `--state-dir`, exits 2.

In a script, use `readiness` as the gate. `status` exits 0 on a schema mismatch, and `doctor`
exits 0 when the module is not enabled.

`status` on an instance configured with a locked plan (the title line of the output is left out):

```text
$ python -m tessera_trading.operator_cli status --state-dir /private/path/trading-state
Read-only diagnostics for dry-run/paper research. This authorizes nothing live; live and broker trading are out of scope.

trading_version: 0.1.0
core_version: 0.1.0
plugins_switched_off: no
schema_version: 104
expected_schema_version: 104
module_state: enabled
config_mode: locked_plan_ref

checks: 13 ok, 0 warn, 0 fail, 2 skip
```

The two skipped checks are the optional packages. `module_state` is `enabled`, `disabled`,
`not_configured` or `unknown`. `config_mode` is `locked_plan_ref`, `data_only`, `none`, `invalid`
or `unknown`.

## Checks

A check is `ok`, `warn`, `fail` or `skip`. A skipped check did not run, or looked for an optional
package that is not installed.

| Check | What it verifies | Typical fix |
| --- | --- | --- |
| `python_version` | Python is 3.11 or newer | create the environment with Python 3.11 or newer |
| `trading_package` | `tessera_trading` imports and is an installed distribution (`warn` for a bare source path) | install `tessera-trading` with pip |
| `trading_data_files` | the packaged JSON files (the example plan, the plan schema and the list of Trading packages) parse | reinstall `tessera-trading` |
| `core_package` | `tessera_control` imports and is an installed distribution (`warn` for a bare source path) | install `tessera-control` and its dependencies |
| `module_discovery` | core finds `tessera.trading` through its entry point and can load it | reinstall `tessera-trading` with pip |
| `plugins_switch` | `TESSERA_TRADING_PLUGINS` does not switch the plugins off in this environment (`warn` if it does) | unset it and restart the control plane |
| `historicaldata_package` | whether the optional `tessera-trading-historicaldata` is installed | install it only if needed |
| `securitymaster_package` | whether the optional `tessera-trading-securitymaster` is installed | install it only if needed |
| `state_dir` | the state directory exists and is a directory | check `--state-dir`, or create an instance with `tessera init` |
| `database_file` | `tessera.sqlite3` exists there and is a regular file | check `--state-dir` |
| `database_readable` | the database opens read-only and can be queried | see [Troubleshooting](#troubleshooting) |
| `schema_version` | the database schema is the one the installed `tessera-control` needs | back up, then `tessera migrate`; for a newer database, use the release that wrote it |
| `module_enabled` | the module is enabled on this instance (`warn` if not, which is the default) | propose the enable and approve it as the owner |
| `module_activation` | core accepts the enabled module with the installed package, the config and its locked plan | see [Troubleshooting](#troubleshooting) |
| `config_mode` | the config names a locked plan (`warn` for `data_only`, `fail` for no config or an invalid one) | lock a plan, configure the module with its `experiment_ref` and approve it |

When `state_dir`, `database_file` or `database_readable` fails, the instance checks after it are
`skip`. Fix the first failure and run the command again.

## Readiness stages and verdicts

A stage is ready only when every check in it is `ok`; `warn` and `skip` block it too. The two
optional packages belong to no stage and never block.

| Stage | Checks |
| --- | --- |
| `package_installed` | `python_version`, `trading_package`, `trading_data_files` |
| `core_compatible` | `core_package`, `module_discovery`, `plugins_switch` |
| `instance_readable` | `state_dir`, `database_file`, `database_readable` |
| `schema_current` | `schema_version` |
| `module_enabled` | `module_enabled`, `module_activation` |
| `plan_configured` | `config_mode` |

- **`ready_for_dry_run`**: every stage is ready (exit 0).
- **`not_ready`**: at least one stage is blocked (exit 1). The blockers are listed with a fix.

**`data_only` blocks readiness.** An instance in that mode can load and inspect data, but
everything that reads a plan is refused, so `plan_configured` stays blocked. This is expected
while [onboarding data before a plan](trading-standalone-instance.md#onboard-data-before-any-plan-verified).

`ready_for_dry_run` describes the setup at the moment the command ran. It does not start a run,
and it does not check that data is loaded, that a worker or provider is available, or that a
campaign will be admitted or pass its gates.

## Dry-run/paper checks workflow

Run these before starting dry-run/paper research, and again after every upgrade or config change.

1. Check the installation alone, before there is an instance. With `TESSERA_STATE_DIR` unset, the
   seven instance checks are `skip`.

   ```sh
   python -m tessera_trading.operator_cli doctor
   ```

2. Create the instance, lock a plan and enable the module with it, as in
   [A standalone Trading instance](trading-standalone-instance.md) (steps 3 to 5).
3. Look at the instance. Confirm that `schema_version` equals `expected_schema_version`, that
   `module_state` is `enabled` and that `config_mode` is `locked_plan_ref`.

   ```sh
   python -m tessera_trading.operator_cli status --state-dir /private/path/trading-state
   ```

4. List every problem and fix them from the top, because later checks depend on earlier ones.
   Repeat until nothing is `fail` and you can explain each `warn`.

   ```sh
   python -m tessera_trading.operator_cli doctor --state-dir /private/path/trading-state
   ```

5. Ask for the verdict. Continue only on `ready_for_dry_run`, exit 0.

   ```sh
   python -m tessera_trading.operator_cli readiness --state-dir /private/path/trading-state
   ```

6. Run the research through the usual governed path
   ([Trading module v1](trading-module-v1.md)). Its approvals, gates and refusals all still apply.

## JSON output

`--json` prints one JSON object. This is `readiness --json` on a `data_only` instance, with
`checks` and `stages` shortened to one entry each:

```json
{
  "command": "readiness",
  "ok": false,
  "notice": "Read-only diagnostics for dry-run/paper research. This authorizes nothing live; live and broker trading are out of scope.",
  "authorizes_live_trading": false,
  "state_dir_source": "flag",
  "counts": {"ok": 12, "warn": 1, "fail": 0, "skip": 2},
  "checks": [
    {
      "id": "schema_version",
      "status": "ok",
      "summary": "database schema 104",
      "remediation": null
    }
  ],
  "verdict": "not_ready",
  "stages": [
    {"id": "plan_configured", "ready": false, "checks": ["config_mode"]}
  ],
  "blockers": [
    {
      "stage": "plan_configured",
      "id": "config_mode",
      "status": "warn",
      "summary": "config is data_only: data can be loaded, but nothing that reads a plan can run",
      "remediation": "Lock a plan, then configure the module with its experiment_ref and approve it."
    }
  ]
}
```

- `ok` is true exactly when the exit code is 0.
- `state_dir_source` is `flag`, `environment` or `null`. The path itself is never printed.
- `checks` always holds all 15 checks in the order of the table above. `remediation` is `null`
  only for an `ok` check.
- `verdict`, `stages` and `blockers` are in `readiness` only.
- `status` adds `summary` instead, with the seven values of its text form. An unknown version or
  switch is `null` there. `doctor` adds nothing.

Match on `id`, `status`, `stage` and `verdict`. The `summary` and `remediation` texts are for
people.

## Troubleshooting

### The module is not enabled

`module_enabled` is `warn`. Installing the package enables nothing. Propose the enable with a
locked plan and approve it as the owner:

```
POST /modules/tessera.trading/enable      {"config": {"experiment_ref": "rexp_<id>@<digest>"}}
tessera modules approve <proposal_id> --expected-proposal-digest <digest> ...
```

See [Trading module v1](trading-module-v1.md#optional-install-enable-disable). A module that was
disabled keeps its stored config: enable it again without a different one, and propose
`configure` afterwards to change it.

### The module is not discovered

`module_discovery` is `fail`. Core finds the module through the entry point that a pip install
registers. A source directory on `PYTHONPATH` has none, and `trading_package` is then `warn`.
Install the package into the environment that runs the control plane. If it is installed, it
failed to load, and `GET /modules` lists it under `broken_packages` with the reason.

If `python -m` itself fails with an import error, core is missing from this environment. Run the
file by its path in the source tree to get the report anyway:

```sh
python packages/tessera-trading/src/tessera_trading/operator_cli.py doctor
```

### Plugins are switched off

`plugins_switch` is `warn`. `TESSERA_TRADING_PLUGINS` is set to `off`, `0`, `false`, `no` or
`disabled`. Unset it and restart the control plane, which reads it at start. The check sees only
the environment the tool runs in, so a service with its own environment must be checked there.

### The schema does not match

`schema_version` is `fail`. The summary names both versions. The expected one is read from the
installed `tessera-control`. If core is missing or broken, the summary says that it cannot be read,
and `expected_schema_version` is `unknown`: fix core first.

- **Older database:** stop the control plane, back up, then migrate
  ([backup and restore](recovery.md#control-plane-backup-and-restore)):

  ```sh
  tessera backup --state-dir /private/path/trading-state --output /private/path/trading-backup
  tessera migrate --state-dir /private/path/trading-state
  ```

- **Newer database:** use the Tessera release that wrote it. Do not downgrade the database.
- **No schema recorded:** the file is not a Tessera database. Check `--state-dir`.

### `digest_mismatch` after an upgrade

`module_activation` is `fail` with `(digest_mismatch)`. An approval covers one exact package: core
puts the SHA-256 of every file in the Trading package into the module digest and refuses to
activate the module when the installed digest differs from the approved one. Any changed or added
file changes the digest, even when the version number does not.

**This tool is such a file.** An instance that enabled Trading on a release without
`operator_cli.py` must have the module approved again after upgrading.

The module is still enabled, so a new `enable` is refused with `module_already_enabled`. Restart
the control plane on the new package, propose `configure` with the same config, and approve it:

```
POST /modules/tessera.trading/configure   {"config": {"experiment_ref": "rexp_<id>@<digest>"}}
tessera modules approve <proposal_id> --expected-proposal-digest <digest> ...
```

For a data-only instance the config is `{"mode": "data_only"}`. Disabling the module and enabling
it again also works, with an approval for each. Campaigns pinned to the old digest stop matching.
The proposal lists them, and approving it then needs `--accept-impact`. To avoid this during a
season, [pin one commit](trading-standalone-instance.md#pin-one-commit-for-a-season-not-verified-by-the-test).

### Another activation code

The code in parentheses is core's own reason. `config_refused:...` means that the module refused
the config or the plan it names, for example a plan that is not locked. Correct the config or
plan, then propose and approve it again.

### The config is `data_only`

`config_mode` is `warn` and readiness is blocked. This is correct while you load data. When the
plan is locked, propose `configure` with its `experiment_ref` and approve it.

### The database is missing, corrupt or locked

- **Missing** (`database_file` is `fail`): `--state-dir` names the wrong directory, or the
  instance was never created. The tool never creates a database.
- **Corrupt or not SQLite** (`database_readable` is `fail`): check `--state-dir` first. If it is
  right, run the tool again with the control plane stopped: a control plane that starts writing
  during the read can look like corruption, although the tool already tries such a read twice.
  If the failure persists, restore a verified backup ([Backup and recovery](recovery.md)).
- **Locked** (`database_readable` is `fail`): another process held the database for longer than
  the tool's one-second wait. Try again when the control plane is idle.
- **File locking is unavailable** (`database_readable` is `fail`): the filesystem refuses POSIX
  file locks, as some network mounts do. Run the tool on the host that stores the state directory.
- **Side files changed** (`database_readable` is `fail`): the control plane was starting or
  stopping at that moment. Run the command again.

### A WAL database needs recovery

`database_readable` is `fail` and says that the database was not closed cleanly or needs recovery.
A crash left a write-ahead log that can only be read by writing to the database, which this tool
will not do. Start the control plane, or fold the log in while it is stopped
([journal mode](recovery.md#control-database-journal-mode-wal-switch)), then try again:

```sh
tessera db checkpoint --state-dir /private/path/trading-state
```

Do not delete the `-wal` file: it can hold committed changes.

### Permission errors

A summary ending in `(PermissionError)` on `state_dir`, `database_file` or `database_readable`
means that this user cannot read the instance. Run the tool as the user that owns the state
directory. Do not widen the permissions: the directory also holds the owner credential.

## Related documents

- [Trading module v1](trading-module-v1.md): what the module does, and how it is enabled.
- [A standalone Trading instance](trading-standalone-instance.md): install, create, lock, enable.
- [Trading read surfaces](trading-read-surfaces.md): reading gate, plan and vendor-archive state.
- [Trading fold inputs](trading-fold-inputs.md) and
  [Trading security master](trading-security-master.md).
- [Backup and recovery](recovery.md): backups, restores and the journal mode.

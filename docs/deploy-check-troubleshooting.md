# Deploy check troubleshooting

Every failed or warning check in `tessera deploy-check` prints a `next:` line, and the JSON report
lists the same guidance in `next_steps`. This page repeats each next step with what the check's
result means. For the options and what each check reads, see [deploy check](deploy-check.md).

## Reading the report

The text output has one line per check, marked with its status:

| Mark | Meaning |
| --- | --- |
| `[ok  ]` | the check passed |
| `[warn]` | something needs attention, but it does not fail the deploy |
| `[FAIL]` | the deploy is not ready |
| `[skip]` | the check did not apply or was not requested |

Up to two more lines follow a failed or warning check:

- `fix:` is a change the command can make with `--apply`, or a command or edit you make yourself.
  Only some findings have one.
- `next:` says what a person does next, and names the section of this page.

With `--format json`, `next_steps` has one entry per failed or warning check, in check order:

```json
[
  {
    "id": "startup.guardian_labels",
    "status": "fail",
    "next_step": "Set a distinct `group_label` in each guardian config.",
    "doc": "docs/deploy-check-troubleshooting.md#startupguardian_labels"
  }
]
```

`id` is the reported check id, such as `config.1.keys`; this page writes the number as `N`. The
list is empty when nothing failed or warned. `GET /admin/deploy-check` returns the same key for
the checks it covers. Names such as `detail.listed` below are fields of that check's `detail` in
the JSON report; the text output does not print them.

## Exit status

| Status | Meaning |
| --- | --- |
| 0 | no check failed; warnings and skipped checks do not fail a deploy |
| 1 | at least one check failed |
| 2 | the command was refused before reporting: a usage error, or a report file, receipt directory or `--apply` precondition |

With status 2 no report is printed and the reason is on stderr, as `deploy-check: …` or as a usage
message. If you named several fixes with `--apply`, one may have been applied before a later one
was refused; look for its receipt in the receipt directory.

## Checks

### `state.schema`

A `fail` means migrations are pending, the database is newer than this code, or no schema version
could be read. This check never warns.

If migrations are pending, back up the state directory, then run `tessera migrate` or use `--apply
migrate --backup-confirmed --receipt-dir DIR`. If the schema is newer than this code, install a
newer release. Otherwise check `--state-dir`.

See [post-migration verification](recovery.md#post-migration-verification) and
[control-plane backup and restore](recovery.md#control-plane-backup-and-restore).

### `backup.cap`

A `fail` means the estimated backup exceeds the size bound, so backup and restore would refuse, or
the bound is not valid or the state could not be measured. A `warn` means the estimate is over 80%
of the bound. No bound above 64 GiB is accepted, so state that needs more must be reduced;
[compacting the database](recovery.md#compacting-the-control-database) can help.

If the estimate is over or close to the bound, pass a larger `--max-backup-bytes N` to `tessera
backup` and `tessera restore`; no setting stores the bound. At the 64 GiB maximum, reduce state.
Otherwise correct what the summary names.

See [control-plane backup and restore](recovery.md#control-plane-backup-and-restore).

### `disk.state`

A `warn` means free space is below the warn threshold or the disk floor, or could not be measured,
on the filesystem that holds the state directory or the one that holds the retention policy's
backup root. This check never fails, so it never blocks a deploy.

Free space on each filesystem that `detail.filesystems` marks `warn` or `floor` before growing
state. If one is `unknown`, check the path its `roles` name: `--state-dir` or the retention
policy's backup root.

See [scheduled backups, retention and disk guard](recovery.md#scheduled-backups-retention-and-disk-guard).

### `state.stored_specs`

A `fail` means this release cannot read the stored spec of at least one campaign that has not
ended, or the stored state could not be read at all. A `warn` means every spec that was read is
fine, but there were more than the check reads.

A person reviews each campaign in `detail.listed`, whose stored spec this release cannot read; at
runtime it is blocked, not failed. With none listed, the summary says what was not read. The check
has no fix.

See [startup checks](deploy-check.md#startup-checks).

### `state.stored_attempts`

A `fail` means this release cannot read the stored guardian final or live receipt of at least one
unsettled Salad attempt, or the stored state could not be read at all. A `warn` means every
attempt that was read is fine, but there were more than the check reads.

A person reviews each attempt in `detail.listed`, whose guardian final or live receipt this
release cannot read. With none listed, the summary says what was not read. The check has no fix.

See [startup checks](deploy-check.md#startup-checks).

### `config.N.keys`

`N` counts the `--executor-config` files first, then the `--live-config` files. A `fail` means the
file could not be read as a strict JSON object, its schema is not one this release knows, or it
names keys that a release removed or that no release defines. This check never warns.

For keys a release removed, use `--apply drop_removed_keys --receipt-dir DIR`. An unknown key, a
wrong schema or an unreadable file is yours to correct in the config.

See [deploy check](deploy-check.md).

### `config.N.source_pin`

A `fail` means the executor config's `source_revision` does not pin the installed source, or the
installed source could not be measured; every route would stop at the live-check start. This check
never warns.

Use `--apply refresh_source_pin --source-commit COMMIT --receipt-dir DIR` with the installed
release's 40-hex commit, or let `tessera deploy-upgrade` re-pin it.

`deploy-upgrade` re-pins after it installed the release. If its smoke failed on this check, resume the
upgrade from `smoke`: the resume re-pins the config first.

See [deploy upgrade](deploy-upgrade.md).

### `config.N.valid`

A `fail` means the config names only known keys, but its values do not validate against the
executor config model. The check is reported only when it fails.

Edit the executor config until every entry in `detail.errors` is resolved, then run the check
again.

### `config.storage_backends`

A `fail` means `storage-backends.json` is refused; the summary says why. A `warn` means the file
is valid, but a profile names credential files that are missing or not private.

Correct `storage-backends.json` in the state directory, or add the credential files its profiles
name as owner-only files.

See [configure bucket profiles](platform-storage.md#configure-bucket-profiles).

### `config.storage_stage_outputs`

A `warn` means stage outputs are placed on a profile whose credential files are missing or not
private. This check never fails.

Add the owner-only credential files for the profile that `artifact_large` is placed on, or change
that placement in `storage-backends.json`.

See [scheduled stage-output placement](platform-storage.md#scheduled-stage-output-placement).

### `config.storage_r2_plugin`

A `warn` means the optional provider is installed but does not load, or storage provider discovery
failed. This check never fails.

Reinstall or remove the optional `cloudflare.r2` provider package; `detail.error_type` names the
error. Core does not need it.

### `config.connector_secrets`

A `fail` means `research-data.json` is refused or not readable. A `warn` means a connector's
secret ref is not set, or its secret file is missing or not usable. The check never reads a
secret's value.

Correct `research-data.json` if the summary refuses it. Otherwise, for each entry in
`detail.problems`, add the missing secret ref to that file or add the secret as an owner-only
file; that connector's ingests are refused until then.

See [configure research data](research-data.md#configure).

### `providers.file`

A `fail` means the providers file does not exist, its path is not absolute, or its content is
refused; the other checks of that file are then not reported. This check never warns.

Correct what the summary names: the `--providers-file` path or the file's content. Register and
update entries through `tessera providers`, which validates each change.

### `providers.audit`

A `fail` means the audit chain of the providers file does not verify, or its audit file could not
be read. This check never warns.

A person compares the providers file with its audit file, from record `detail.broken_at` when it
is given. The check has no fix, and `tessera providers` refuses changes while the chain is broken.

### `providers.trust`

A `fail` means the provider trust file is not valid or could not be read. This check never warns.

Correct the provider trust file named by `--trust-file`; the summary says what was refused.

See [provider trust setting](provider-trust.md) and
[provider trust file in the deploy check](deploy-upgrade.md#provider-trust-file-in-the-deploy-check).

### `providers.frame_verdict_read`

A `fail` means Salad profiles are configured but control cannot read guardian frame verdicts, so
Salad frames do not settle automatically and holds wait for a human charge. This check never
warns.

Upgrade the guardian so its `status` returns `frame_record`, then set `salad_guardian_read` in the
providers file or pass `tessera serve --salad-guardian-read FILE`. `detail.reason` says which part
is missing.

See [deploy check](deploy-check.md).

### `providers.executor_profiles`

A `fail` means a profile that the executor config names is not defined, the profiles file could
not be used, or the executor config itself is refused. This check never warns.

Register the named profile through `tessera providers`, and keep the profiles file an owner-only
absolute JSON file. If the summary refuses the executor config, correct that first.

### `smoke.cpu`

A `fail` means the pinned image is not present locally, Docker could not be queried, or the
synthetic container did not run as expected. This check never warns, and it is skipped without
`--smoke`.

Pull the pinned image in `detail.image` once with `docker pull`, then run the check again with
`--smoke`; the smoke never pulls. If the image is present, read `detail.output`.

### `startup.serve.N`

A `fail` means `tessera serve` would refuse its configuration at startup, or its `--check-config`
timed out, could not be started or did not complete. This check never warns.

Edit the file or `--serve-args` argument the message names. If the check did not complete, run
`tessera serve --check-config` with the same arguments to see why.

See [startup checks](deploy-check.md#startup-checks).

### `startup.salad-executor.N`

A `fail` means the Salad executor would refuse its configuration at startup, or its
`--check-config` timed out, could not be started or did not complete. This check never warns.

Edit the file or `--executor-args` argument the message names. If the check did not complete, run
the executor with `--check-config` and the same arguments to see why.

See [startup checks](deploy-check.md#startup-checks).

### `startup.salad-guardian.N`

A `fail` means the Salad guardian would refuse its configuration at startup, or its
`--check-config` timed out, could not be started or did not complete. This check never warns.

Edit the file or `--guardian-args` argument the message names. If the check did not complete, run
the guardian with `--check-config` and the same arguments to see why.

See [startup checks](deploy-check.md#startup-checks).

### `startup.route_width`

A `fail` means the widths disagree or one is not an integer. A `warn` means a width is unset and
was not compared, or one executor is set wider than a single guardian can serve.

Set control's `salad_max_concurrent_routes` to at most the executors' summed
`max_concurrent_paid_routes`, and that to at most the guardians' summed
`max_open_billable_frames`. Split an executor too wide for one guardian into more pairs.

See [the three widths](operations/salad-width.md#the-three-widths).

### `startup.width_journal_mode`

Reported only when a route width is above 4. A `fail` means the control database does not use the
WAL journal. A `warn` means its journal mode could not be read; the services do not start until it
is WAL.

Stop every service and run `tessera db journal-mode --to wal`, or lower the width to 4 or less. If
the journal mode could not be read, pass `--state-dir`.

See [control database journal mode](recovery.md#control-database-journal-mode-wal-switch) and
[running more than four Salad routes at once](operations/salad-width.md).

### `startup.request_budget`

Reported only when an executor and a guardian are both set above 4 routes. A `fail` means they do
not count their Salad requests together. This check never warns.

Give the guardian a `unix_socket` and set the executor's `guardian_socket` to the same path.

See [running more than four Salad routes at once](operations/salad-width.md).

### `startup.guardian_labels`

Reported only with two or more guardians. A `fail` means guardians share a `group_label` or one
has none. This check never warns.

Set a distinct `group_label` in each guardian config.

See [startup checks](deploy-check.md#startup-checks).

### `startup.guardian_total_cap`

With several guardians, a `fail` means their summed caps exceed the program budget, one sets no
cap, or the budget could not be compared; a `warn` means there is no program budget to compare
with. With one guardian, a cap that is missing or above the budget is only a `warn`.

Set each guardian's `total_cap_cents` so the sum is within the program budget, or raise the
budget; with none there is nothing to compare. If it could not be compared, pass `--serve-args`
and fix the cause in `detail.program_budget`.

See [deploy check](deploy-check.md).

## Unlisted checks

A plugin or a newer release may report a check id that this page does not list. Its next step is
then:

Read this check's summary and detail in the JSON report, then see the deploy check guide.

The guide is [deploy check](deploy-check.md).

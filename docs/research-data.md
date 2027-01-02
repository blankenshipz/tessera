# Research data: connectors, ingests and cuts

This guide is for the person who runs research data on a Tessera instance. It describes v0.153.0
and the large-log, segmented-cut, fold-cut, backup and ingest changes through v0.162.0.
The contract is [ADR 0199](decisions/0199-research-connectors-and-dated-rows.md).

- A **connector** downloads from one source and turns the result into rows.
- A **dated row** records a value, the time it describes (`event_time`) and the earliest time it
  could have been known (`known_at`). A correction adds a new release; nothing is overwritten.
- A **cut** is a fixed file of what was knowable at one instant (`as_of`). A campaign uses a cut
  as a snapshot, so a backtest cannot see later data.

Agents may propose ingests and cuts. **Only the owner runs them.** Nothing runs on a schedule.

## Connectors

| Connector id | Source | Package |
|---|---|---|
| `local.files` | CSV files on disk | built in |
| `sec.edgar.companyfacts`, `edgar.submissions` | SEC EDGAR | `tessera-connector-edgar` |
| `stlouisfed.fred.alfred` | FRED/ALFRED, with vintages | `tessera-connector-fred` |
| `tiingo.news`, `tiingo.eod` | Tiingo news and end-of-day prices | `tessera-connector-tiingo` |

The `tessera-trading-historicaldata` and
`tessera-trading-securitymaster` packages
add connectors for the Trading module. Each package has a README under `packages/` in the source
tree. Licence labels are declarations. They do not check that you
may use the data; you must.

## Configure

Write `research-data.json` in the control state directory, mode 0600:

```json
{
  "data_root": "/srv/tessera-data",
  "daily_cost_cents_max": 0,
  "connectors": {
    "stlouisfed.fred.alfred": {
      "secrets": {"api_key": "credential-ref:fred-api-key"},
      "max_runs_per_day": 2
    }
  }
}
```

- `credential-ref:fred-api-key` means the file `research-data-secrets/fred-api-key` in the state
  directory. The directory must be 0700 and the file 0600, and neither may be a link. Never put a
  key in the JSON.
- A connector declares its own limits (by default 4 runs a day and a 366-day window). Your file can
  lower them, not raise them.
- `daily_cost_cents_max` is 0 by default, so a connector that declares a cost is refused.

`tessera deploy-check` reports the secret files as `config.connector_secrets`, without reading a
value. A missing file is a warning there. At run time it refuses the request with
`connector_secret_unavailable`, before the source is called.

## Run an ingest

Every `tessera data` command needs `--owner-header FILE`, except the three
[local commands](#back-up-check-and-reindex). The default `--control-url` is
`http://127.0.0.1:8765`. The commands below leave both out.

```sh
tessera data connectors                       # ids, limits, request schema, suggested window
tessera data validate CONNECTOR --request-json '{...}' --start 2026-01-01 --end 2026-01-31
tessera data propose-ingest CONNECTOR --request-json '{...}' --start 2026-01-01 --end 2026-01-31
tessera data request REQUEST_ID               # read it and its digest
tessera data run REQUEST_ID --expected-request-digest DIGEST
tessera data journal CONNECTOR                # what was downloaded and written
```

`validate` is optional. It downloads and checks everything but writes no rows and uses no daily
run. It does call the source, so a declared cost still counts towards the daily cost limit. It
keeps the download, so you can `replay` it instead of downloading again.

`suggested_next_window` in the `connectors` output is the window after the last day a succeeded
ingest reached. It is per connector: if you ingest several series or tickers with separate
requests, work out each window yourself.

Failed runs do not count towards your daily run limit. Running and succeeded ones do. The
connector's own declared limit also counts a failed run, unless its report shows that the source
never answered.

**One ingest at a time.** A connector runs one ingest at a time. A second `run` is refused with
`ingest_already_running`, which names the running request; the refused one stays `proposed`.

**Interrupted runs.** Running an ingest or executing a cut first closes requests that a dead
process left `running`: those started at least an hour ago that this service is not executing.
They become `failed` with the error `interrupted`. Rows already written stay, so read the journal.

**Changes outside the value.** By default a row whose value is unchanged adds no release, even if
its attributes changed. A connector class can opt in by naming the attributes that matter:

```python
material_attributes = ("currency", "unit")
```

A change in one of those is then recorded like a changed value. No bundled connector sets this.

## Make a cut

```sh
tessera data propose-cut CONNECTOR --as-of 2026-01-31T00:00:00Z
tessera data execute REQUEST_ID --expected-request-digest DIGEST
tessera data export REQUEST_ID
tessera data availability REQUEST_ID
```

Adopt the exported files, unchanged, as a snapshot ([workspace adoption](workspace-adoption.md)).
For the cuts of a walk-forward plan, use `plan-fold-cuts` (dry run) and then `propose-fold-cuts`
([ADR 0342](decisions/0342-public-fold-cut-builder.md), [Trading fold inputs](trading-fold-inputs.md)).

**Sealed windows.** A locked plan can seal a range of days for named connectors
([ADR 0345](decisions/0345-sealed-window-by-date.md)). A cut that could reveal those days is
refused with `sealed_window_refused`, for the owner too. `tessera data sealed-windows` lists them.
The owner can open one once, after scoring, only by a rule the plan registered
([releasing a sealed window](platform-storage.md#releasing-a-sealed-window)).

**Large cuts.** An inline cut, the default, is limited to 16 MiB. v0.153.0 adds settings to raise
this to at most 256 MiB; see the
[upgrade notes](operations/upgrade-to-0.153.md#new-optional-settings). For more rows, propose a
[segmented cut](#segmented-cuts) instead.

### Fold cuts for several connectors

`POST /data/fold-cuts` and its dry run `/data/fold-cuts/plan` take these optional fields. The CLI
passes them in `--request-json`. A request with neither `mode` nor `connector_ids` gives the same
cuts and `plan_digest` as before.

| Field | Meaning |
|---|---|
| `mode` | `vintages` (every release known by `as_of`) or `latest` (only the newest one) |
| `allow_latest_reason` | Why `latest` is acceptable. Taken only with `latest` |
| `connector_ids` | 1 to 8 connectors. Each cut is proposed once per connector, named `<role>:<lock_id>@<connector_id>` |
| `fields` | With `connector_ids`, keyed by connector and then by role |
| `format` | `segmented` makes every cut of the set a [segmented cut](#segmented-cuts), and gives the set another `plan_digest`. `inline` is the default |

This fragment shows only those fields; the rest of the body is in
[Trading fold inputs](trading-fold-inputs.md#building-the-cuts):

```json
{
  "mode": "vintages",
  "connector_ids": ["example.daily_bars", "example.filings"],
  "fields": {"example.daily_bars": {"train": ["close", "volume"], "test": ["close", "volume"]}}
}
```

`tessera data fold-cuts PLAN_DIGEST` lists cuts with no stored request as `missing`. The set is
not `complete` until there are none. If a connector declares a `coverage_start`, a fold that
trains before that day is refused with `fold_cut_before_coverage_start`.

### Plans with a data contract

A locked plan can declare how its cuts are made, in `data_contract`. **This is not usable yet.**
Core still refuses to build fold cuts for, admit or score such a plan
(`plan_terms_not_enforced`), until a later release turns the contract on. The rules below are
implemented and will apply then:

- The fold-cut request must give `mode`, and `latest` needs an `allow_latest_reason`
  (`fold_cut_mode_required`, `fold_cut_latest_reason_required`).
- If the request leaves out `format`, the plan's `cut_format` decides it.
- `test_lookback_sessions` limits how far back a `test` cut reaches: that many of the fold's own
  sessions before its first test day, or to the fold's first session if there are fewer.
- Admission refuses a fold input whose mode is not the plan's `cut_mode`
  (`cut_mode_not_planned`).
- Admission also refuses one that carries an excluded field, or that does not state its field
  filter when the plan excludes fields of that connector (`cut_fields_not_planned`). An inline cut
  records no filter, so it is refused there.

## Segmented cuts

A **segmented** cut (`tessera-dated-rows-v2`) keeps its rows in files under `data_root/segments/`,
each named by its sha256, and lists them in `dated-rows.json`. It has no inline export: `export`
answers `cut_too_large`.

To make one, send `"format": "segmented"` to `POST /data/cuts`, or to `POST /data/fold-cuts` for a
whole fold-cut set:

```json
{
  "connector_id": "example.daily_bars",
  "as_of": "2026-01-31T00:00:00Z",
  "mode": "vintages",
  "format": "segmented"
}
```

Then run it with `tessera data execute`, like any cut. `tessera data propose-cut` has no option for
`format`; `propose-fold-cuts` passes it in `--request-json`. A log export takes no `format`.

### Adopt them as a snapshot

`POST /data/cuts/adopt` stores 1 to 8 executed segmented cuts as one snapshot. It is for the owner
only and has no `tessera data` command. Send an `Idempotency-Key` header and this body:

```json
{
  "request_ids": ["REQUEST_ID_1", "REQUEST_ID_2"],
  "project_id": "PROJECT_ID"
}
```

- Every cut must be segmented. An inline cut is refused with `cut_member_not_segmented`.
- The cuts must have the same `kind`, `mode`, `as_of`, `recorded_by`, `event_bound` and
  `event_floor`, and each must be of a different connector.
- Every segment is read and checked before anything is stored. The database keeps the merged
  manifest and the hashes; the rows stay in `data_root/segments/`. **The snapshot needs those
  files**, so back up the data root with the control database.
- The sealed-window rule is checked for every connector. One refusal refuses the whole adoption.
- Licensed labels declared by the connectors are recorded on the snapshot. A snapshot composed
  from it inherits them.
- The answer is 201 with the snapshot's `id` and `digest`. Adopting the same cuts into the same
  project again returns the existing snapshot with 200 and `"created": false`.

`GET /data/cuts/{request_id}/availability` (`tessera data availability`) works for a segmented cut
once it has been adopted. Before that it answers `dated_rows_invalid`, because no check of its
segments is on record.

## Large logs and segmented cuts

**The panel log index.** A connector's log is a JSON Lines file, `rows.jsonl`. From 256 MiB it is
read through a derived index beside it, `rows.idx.sqlite`, so it does not have to fit in memory.
There is nothing to configure.

- The JSON Lines file stays the sole authority. The index only finds lines: each line read through
  it is hashed again and compared with the index columns that selected it.
- Opening an indexed log checks only the lines added since it was indexed. An edit in the middle of
  the file, or an index change that hides a line, is not seen on open.
- `verify_log` (`tessera data verify CONNECTOR`) finds both. It reads the whole hash chain and
  compares every index row with its line.
- For an indexed log, an index that does not match its lines is refused as damage. If only the
  index is wrong, rebuild it with the library function `dated_rows_index.rebuild_index(log_path)`,
  which verifies the log from its first line, or run `tessera data reindex CONNECTOR`.

**Segmented cuts storage.** This cut format (`tessera-dated-rows-v2`) splits the rows by event
month into segment files instead of one rows file (see [Segmented cuts](#segmented-cuts) above for
the HTTP routes and adoption flow).

- `write_segmented_cut` writes the segments and then the manifest, `dated-rows.json`. The manifest
  is staged, synced and renamed into place last, so a directory without one holds no cut.
- `verify_segmented_cut` recomputes every claim of the manifest from the segment bytes. The
  segments alone cannot show that a row was left out; pass the source logs (`logs=`) to verify
  their chains, their indexes and the log heads the cut names too.
- Segments are stored once, by sha256, under `segments/` in the data root, so cuts that share a
  month share its file.
- `TESSERA_MAX_SEGMENT_STORE_BYTES` caps that store, in bytes (default 64 GiB). A new segment that
  would pass the cap is refused with `segment_store_full` and is not stored. A value that is not a
  whole number is an error, never "no cap".

## When something goes wrong

| Situation | Do this |
|---|---|
| The rows were refused (`halted`) | No rows were written. The error names the row, its key and the limit. Fix the cause, then run `tessera data replay CONNECTOR` if the download was complete |
| A connector was fixed and you want to apply it to an old download | `tessera data replay CONNECTOR --ingest-id ID`. It never calls the source, costs nothing and uses no daily run |
| A request stays `running` after a crash | The next `run` or `execute` closes it once it is an hour old. To close it without one, use `tessera data clear-stale`. It closes requests running for more than an hour, and never one that is being executed now. Read the journal to see whether the rows were written |
| `storage_sync.ok` is `false` | The rows are safe locally. Run `tessera data resync CONNECTOR`, or add `--cut CUT_ID` for a cut. Do not pay for a second ingest |
| You doubt the log | `tessera data verify CONNECTOR` checks the whole hash chain and, for an indexed log, every index row |
| A log's index is missing or damaged | `tessera data reindex CONNECTOR` checks the log and rebuilds the index from it |

A replay gives rows the times their original ingest would have given them. It halts rather than put
an older value over one from a later download. Downloads made before v0.153.0 are not marked as
complete and cannot be replayed.

`validate`, `replay`, `clear-stale` and `resync` have no MCP tool. Agents cannot call them.

When a `/data/...` API route refuses a request, the body is `{"detail", "code"}`. Use `code` in
programs, not the prose. See [Research API error responses](research-api-errors.md).

## Where the files live

Without a `storage` block everything stays in `data_root`. A control backup does not include that
directory, so [back it up separately](#back-up-check-and-reindex). For a remote copy, see
[storage providers](storage-providers.md) and [platform storage](platform-storage.md).

`storage_sync` in a request shows whether the copy worked:

- `{"ok": true}`: copied.
- `{"ok": true, "skipped": "licensed_local_only"}`: the Cloudflare R2 plugin keeps licensed or
  unclassified data on this host. **There is no remote copy.** Licensed data is copied only after an
  [explicit opt-in](storage-providers.md#licensed-data-and-workers-cloudflare-r2) with a private bucket.
  Whether rented compute may use it is decided by the
  [licence policy](platform-storage.md#licence-policies).
- `{"ok": false, ...}`: not copied; use `resync`.

For a segmented cut that may be copied, the R2 plugin also copies each segment, stored under its sha256.
A segment is sent in one request, so one over 64 MiB fails the copy. Licensed cuts are skipped
without the opt-in, as above.

### Back up, check and reindex

These commands work on this host's files. They make no HTTP call and take no owner header. Run
them as the user that owns the data root.

```sh
tessera data backup --out /srv/backups/data-2026-01-31 --control-db /srv/tessera-state/tessera.sqlite3
tessera data restore-check /srv/backups/data-2026-01-31 --control-db /srv/tessera-state/tessera.sqlite3
tessera data reindex --data-root /srv/tessera-data CONNECTOR
```

- `backup` copies logs, custody, cuts and segments into a new directory outside the data root.
  Anything it did not copy is listed in `not_copied`. On the same filesystem segments are
  hard-linked, not duplicated, so keep a copy on another disk as well.
- `restore-check` re-hashes the files, checks each log's hash chain and checks every segment the
  backed-up cuts use. With `--control-db` it also checks every segment that database's snapshots
  need. Give it the database that belongs with the backup.
- `reindex` checks each log before it rebuilds that log's index. A log that fails is reported and
  its index is left alone. Without a `CONNECTOR` it does every log.

`backup` and `reindex` find `data_root` through `research-data.json` in
`$TESSERA_CONTROL_STATE_DIR` (`backup` also looks beside `--control-db`), or take `--data-root`.
All three exit 0 on success, 1 when the work or a check failed and 2 for unusable arguments.

### Unused segments

With a policy file, the [storage retention](recovery.md) pass also handles unused segments. A dry run lists
them and an apply deletes them; both report under `segment_gc` in the receipt. The timer deletes
only with `auto_apply`, and a `--backups-only` run skips this step.

- A segment is kept while a snapshot's file record (`snapshot_external_files`) or a cut's
  `dated-rows.json` names it, and for an hour after it was written.
- If the database or any cut manifest cannot be read, or a cut is running, **nothing is deleted**.
  The status is `refused`, with the reason.
- An apply works out the list again. The plan and its digest do not cover segments, so it can
  delete segments the dry run did not list.

## What agents can do

With `data:read` an agent can list connectors, requests, journals, cuts and sealed windows. With
`data:propose` it can also propose ingests and cuts, and withdraw its own proposals. The tools are
named `tessera_data_*`.

## Limits

- Availability is declared, not proven: control checks the cut it is given, not the source.
- `data_contract` is not enforced yet.
- There is no scheduled ingest and no delegation for running one.
- Request spacing is shared by the connectors in one process, not between processes.
- The adapters' tests use fake network replies and synthetic data. They do not show that a vendor
  account works.

# Research data: connectors, ingests and cuts

This guide is for the person who runs research data on a Tessera instance. It describes v0.153.0.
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

Every `tessera data` command needs `--owner-header FILE`. The default `--control-url` is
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

Failed runs do not count towards the daily run limit. Running and succeeded ones do.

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

**Large cuts.** A cut must be an inline snapshot, limited to 16 MiB by default. v0.153.0 adds
settings to raise this to at most 256 MiB; see the
[upgrade notes](operations/upgrade-to-0.153.md#new-optional-settings).

## When something goes wrong

| Situation | Do this |
|---|---|
| The rows were refused (`halted`) | No rows were written. The error names the row, its key and the limit. Fix the cause, then run `tessera data replay CONNECTOR` if the download was complete |
| A connector was fixed and you want to apply it to an old download | `tessera data replay CONNECTOR --ingest-id ID`. It never calls the source, costs nothing and uses no daily run |
| A request stays `running` after a crash | `tessera data clear-stale`. It closes requests running for more than an hour, and never one that is being executed now. Read the journal to see whether the rows were written |
| `storage_sync.ok` is `false` | The rows are safe locally. Run `tessera data resync CONNECTOR`, or add `--cut CUT_ID` for a cut. Do not pay for a second ingest |
| You doubt the log | `tessera data verify CONNECTOR` checks the whole hash chain |

A replay gives rows the times their original ingest would have given them. It halts rather than put
an older value over one from a later download. Downloads made before v0.153.0 are not marked as
complete and cannot be replayed.

`validate`, `replay`, `clear-stale` and `resync` have no MCP tool. Agents cannot call them.

## Where the files live

Without a `storage` block everything stays in `data_root`. A control backup does not include that
directory, so back it up yourself. For a remote copy, see
[storage providers](storage-providers.md) and [platform storage](platform-storage.md).

`storage_sync` in a request shows whether the copy worked:

- `{"ok": true}`: copied.
- `{"ok": true, "skipped": "licensed_local_only"}`: the Cloudflare R2 plugin keeps licensed or
  unclassified data on this host. **There is no remote copy.**
- `{"ok": false, ...}`: not copied; use `resync`.

## What agents can do

With `data:read` an agent can list connectors, requests, journals, cuts and sealed windows. With
`data:propose` it can also propose ingests and cuts, and withdraw its own proposals. The tools are
named `tessera_data_*`.

## Limits

- Availability is declared, not proven: control checks the cut it is given, not the source.
- There is no scheduled ingest and no delegation for running one.
- Request spacing is shared by the connectors in one process, not between processes.
- The adapters' tests use fake network replies and synthetic data. They do not show that a vendor
  account works.

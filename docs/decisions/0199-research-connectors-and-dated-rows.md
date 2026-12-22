# 0199 — Research connectors and dated rows

## Status

Numbered 0199 at the replay onto platform main v0.122.0 (it was a placeholder on its branch,
because 0195 to 0198 were taken or reserved then). Platform ADR 0196 is Salad start failure.

Proposed. Implemented on its branch: the dated-row contract and append-only log
(`tessera_control.dated_rows`), the connector kit (`tessera_control.connector_kit`), a
local file adapter for tests and hand-curated files (`tessera_control.connector_fixture`),
admission that derives availability from dated-rows snapshots and checks every campaign
input, a governed data API with MCP tools and an owner CLI, and three optional adapters
shipped as their own distributions: SEC EDGAR company facts
(`packages/tessera-connector-edgar`), FRED/ALFRED (`packages/tessera-connector-fred`) and
Tiingo news and end-of-day prices (`packages/tessera-connector-tiingo`).
One table (`research_data_requests`) is added inside the research-module schema 99
migration (renumbered at merge from 94); no schema version, spec field, receipt field or
published JSON Schema changes. A snapshot with no dated-rows files, in a campaign whose
modules do not require `lookahead_reidentification`, is admitted exactly as before.

Builds on [ADR 0192](0192-research-modules.md), whose `available_at` is one instant per
snapshot. This ADR keeps that declaration and adds per-row times beside it.

## Context

Point-in-time research needs to know, for every value, when it became knowable, and it needs
corrections to be kept rather than written over. Vendors revise history in place, filings are
restated, and a backtest that reads end-of-period data overstates what could have been known.
ADR 0192 can only say "this whole snapshot was knowable at T". That forces either one hand-cut
snapshot per walk-forward fold with no record of how it was cut, or a single snapshot that is
refused for every fold but the last.

The connector side belongs in the domain-neutral Research base. Vendors are adapters: the base
must not know about prices, filings or any vendor's terms, and must not hold keys or data.

## Decision

**The row contract.** A dated row is one value of a key `(entity, field, event_time,
dimension)` with:

- `event_time`: the observed or effective time the value describes;
- `known_at`: the earliest UTC instant it was knowable (the download time, or for a
  `source`-basis connector the source's own publication time);
- `recorded_at`: when the store appended it; `known_at <= recorded_at` always;
- `release`: 1, 2, 3 ... per key in recording order;
- `source` (connector id), `payload_sha256` (the raw bytes it came from), optional
  `retracted` and short `attributes`.

`superseded_at` is derived, never stored: the `known_at` of the next release of the same key
that is visible at the query time. A correction appends a release and thereby closes the old
row; no byte of the log changes. The log is JSON Lines with a sha256 hash chain and per-key
release numbering, verified on open, so an edited, dropped or reordered line is refused.

**Writes.** `DatedRowLog.plan` decides a whole batch before `write` appends it with one
`fsync`:

- an observation equal to what was visible at its `known_at` is unchanged and not written;
- the same `known_at` with a different value is a *revision in place*: re-stamped to the
  ingest time and reported;
- a `known_at` earlier than a recorded release of the key is a *late arrival*. `ingest` keeps
  its source time for a `source`-basis connector (`keep_source`), so it fills in history and
  never replaces a newer release, and re-stamps it for a `retrieved` one (`restamp`, also the
  default of `DatedRowLog.plan`). A caller's explicit `late_arrival` wins;
- with `keep_source`, several values one batch gives a key at one `known_at` are a conflict in
  the source, not a revision over time: all are kept at that time, ordered by attributes (for
  EDGAR the accession number, compared as text) and then payload sha256, and the last is the
  value. A row re-stamped as a revision in place records the source's own time in the
  attribute `source_known_at`; if it would hide a release with a later source time, that
  release is appended again at the same moment;
- `recorded_at` may not go backwards.

**Reads.** `as_of(T)` returns, per key, the latest release with `known_at <= T`, and computes
`superseded_at` only from releases knowable at `T`, so a later correction is invisible even as a
closing time. `recorded_by=R` additionally limits to rows recorded by `R` (a strict replay of
what this store held). `vintages(T)` returns every release knowable at `T`.

**Cuts and admission.** `write_cut(log, dir, as_of=T)` writes `dated-rows.jsonl` and a
`dated-rows.json` manifest (`kind: as_of_cut`, `as_of`, rows digest and count, the log head
digest, contributing connectors). The directory is adopted as an ordinary snapshot. At
admission `availability.snapshot_available_at` reads those two files and re-derives the
availability from the rows: a cut is available at its `as_of`, and is refused with
`dated_rows_invalid` if its digest or count does not match or any row reveals a time after
`as_of`. A full log export (`kind: log`) is available at the latest time any row reveals, so
earlier campaigns must use a cut. When a snapshot also has a `dataset-manifest.json`
`available_at`, the later instant wins. A module requiring `lookahead_reidentification` accepts
the derived instant as declared. One log now yields one reproducible cut per fold.

Availability is *declared, not proven*: the control plane re-derives it from the cut it was
given, but it does not hold the log, so it cannot show that the log behind a cut was not
edited before the cut was written (review 2, H-2a; server-held custody is open, D-5).
`GET /data/cuts/{id}/availability` reports whether the cut's log head is still in the current
log, which catches a rewritten log after the fact on this machine.

**Every input is checked (review 2, H-1, H-2b, L-1).** `check_spec_availability` walks every
stage input of a V1 or V2 spec, not only snapshots:

- `snapshot`: the derived or declared instant must be at or before the spec's `as_of`; in
  strict mode an undeclared snapshot is refused (`input_lineage_undeclared`). Each declared
  value must be a UTC instant (`available_at_invalid`).
- `artifact` (a prior campaign's output): checked through that campaign's own `as_of`,
  recursively in strict mode (depth 16); a later `as_of` is refused in every mode
  (`input_not_yet_available`), and a source with no `as_of` is refused in strict mode.
- `public_artifact` and `receipt_output` carry no knowable time and are refused in strict
  mode (`input_kind_refused`); an unknown kind is refused there too. A stage input within the
  same campaign inherits the campaign's checks.
- The bound plan: in strict mode, when a Trading module's `experiment_ref` resolves to a plan
  with `dates.test_dates`, `as_of` must be at or before the first test day's midnight UTC
  (`as_of_after_plan_test_start`; an unresolvable plan is `plan_unresolvable`). A module
  that declares a split policy is instead bounded by the first day of the plan's sealed
  window (`as_of_after_sealed_window_start`), and its stages with no lock by the first test
  day (`input_after_plan_test_start`); see ADR 0192, item 6b.
- Walk-forward folds: a stage whose gate evidence names a `purged_walk_forward` split lock
  may use only inputs available by that fold's train end (the day after its last train day,
  midnight UTC), in every mode (`as_of_after_fold_train_end`); its declared `test_inputs`
  are capped at the fold's test end instead (`as_of_after_fold_test_end`). There is no date
  exemption for the holdout input: the plan-pinned sealed snapshot is governed by its seal.

No campaign holdout, split-lock, receipt, provider, pre-approval or Salad code changed for
this: the check reads their stored rows.


A cut is available at `as_of`, not at its latest row: the cut asserts that nothing else arrived
by `as_of`, which was not knowable before `as_of`.

**Connectors.** A `Connector` declares `connector_id`, `connector_version`, `licence_label` and
`known_at_basis` (`retrieved` or `source`), implements `fetch` and `normalize`, and exposes a
`public_config` that is digested into provenance (names that look like secrets are refused).
`ingest` stamps every payload from the kit clock, keeps the raw bytes in `RawCustody` (content
addressed, with an append-only index) before parsing, stamps `known_at`, and appends the batch
atomically. Any fetch, normalize or validation failure halts with no rows written and an
`ingests.jsonl` journal entry. Payloads go to custody one by one as they arrive, so those
downloaded before a failure are kept. The EDGAR and FRED adapters make three attempts
(`VENDOR_RETRY`) on transport errors and HTTP 408, 429, 500, 502, 503 and 504, with exponential
backoff and a `Retry-After` up to 60 s (a longer one ends the retries).
`request_with_retry` offers the same bounds to an adapter that does its own spacing (without
408 and the date form of `Retry-After`). `FetchContext.skip` reports an item
the vendor has nothing for (EDGAR company facts answers 404 for a CIK that never filed XBRL)
in the report's `skipped` list without halting. `full_file=True` diffs against what the log shows for that
connector and reports vanished keys and the share of past values that changed;
`revision_incident_threshold` turns a large share into a data incident. Vanished keys are
reported, never retracted automatically. Connectors are discovered from the
`tessera.research_connectors` entry-point group; a broken one is listed, not fatal, and nothing
runs unless a caller asks.

**Licence tags.** `licence_label` is declared vocabulary only, in the licence-label slug form.
It is recorded in provenance and cut manifests (`licence_verification:
declared-not-legally-verified`). It is never applied as a snapshot licence label and never
feeds provider gating, which stays a human action (`license_labels.py`).

**Vendors.** The EDGAR adapter is a separate distribution so a default install has no vendor
code. It requires a User-Agent with a contact email and spaces requests at least 0.1 s apart
(SEC fair access), keeps that User-Agent out of provenance, and takes `known_at` as the next New
York midnight after the filing date (company facts carry only the filing date) or the download
time when earlier. A restating filing becomes a new release. Tests mock the network and use
synthetic facts. No vendor keys, licensed data or licensed-vendor adapters are in this
repository.

The FRED/ALFRED adapter (`stlouisfed.fred.alfred`, licence label `fred-terms-per-series`)
reads `fred/series/observations` with `realtime_start=1776-07-04` and
`realtime_end=9999-12-31`, so each vintage becomes a release of `(fred:<series>, value,
<date>)`. `known_at` is the end of the vintage's New York day, or the download time when
earlier. `realtime_end` (when a value was superseded) is later knowledge and is never stored;
FRED's missing value `.` is a null release. The API key is the secret `api_key`: it is sent
only as a query parameter, never stored in a payload reference, a log, an error or a report,
and a response that echoes it is refused. Errors are fixed text. Requests are spaced at least
0.5 s apart (FRED: 120 per minute) and paged by offset. Some FRED series are copyrighted by
their source; the label says to check each series.

The Tiingo adapters (`tiingo.news` and `tiingo.eod`, licensed label `tiingo-internal-use`)
send the operator's token only in an `Authorization` header and never follow redirects. A
news article is known at the later of its published and crawl times (plus an optional lag); an
end-of-day bar is known at a fixed New York time after its session (06:00 the next day by
default). Neither depends on the download time, so a later vendor edit is re-stamped as a
revision in place; a row not yet known at download is stored by a later run. Every row of a
stale article found by a ticker or tag filter is known only at download, because the filter
reflects the vendor's current tagging. Tests use synthetic data.

**Log writers (review 2, M-8, L-7, L-3, L-2).** `DatedRowLog` takes an exclusive `fcntl` lock
on `<log>.lock` and reloads before it plans and writes, so two processes cannot fork the chain;
a plan made before another writer appended is refused (`planned_head`). An ingest journals a
`started` entry (with the log head before and after) under that lock before it writes, so an
interrupted ingest is visible (`interrupted_ingests`). A failed append is cut back to the size
before it, and `halted_no_rows_written` is reported only once that size is confirmed
(otherwise `append_rollback_failed_log_state_unknown`). Under the writer lock, a last line
without its newline is finished when it verifies and dropped when it is torn; readers leave
the file alone and skip a torn last line. `recover_log`, run by each ingest and before a cut,
then drops the rows of a batch whose writer died part way: the newest `started` entry has no
report, its `log_head_after` is not in the log and every row after `log_head_before` is that
batch's. Repairs are journaled (`torn_tail_repaired`, `partial_batch_rolled_back`). Journal
lines that cannot be read are skipped and reported by each ingest as
`journal_unreadable_lines`; when one follows the newest readable `started` entry it may hide a
newer batch, so nothing is rolled back. Every
other damage, a newline-terminated bad last line included, stays `LogTampered`. `write_cut` needs a new or empty
directory. A dated-rows file listed in a snapshot manifest but not stored inline (chunked,
over 16 MiB) is refused with `dated_rows_invalid`, not read as undeclared.

**Data API, MCP tools and owner CLI.** Agents *propose*; only the instance owner *runs*
(a human session of the owner, or the root owner credential labelled `desktop-owner` or
`tessera-cli:*`). Requests live in `research_data_requests` (`dreq_*`, with a request digest
every decision must name). Agent scopes are `data:read` and `data:propose`.

| Action | API | MCP tool | Owner CLI (`tessera data …`) |
|---|---|---|---|
| list connectors (id, version, licence label, `known_at` basis, request schema, limits, secret *names*) | `GET /data/connectors` | `tessera_data_connectors` | `connectors` |
| list / read requests | `GET /data/requests`, `GET /data/requests/{id}` | `tessera_data_requests`, `tessera_data_request` | `requests`, `request` |
| ingest journal (with interrupted ingests and dry runs) | `GET /data/journal/{connector}` | `tessera_data_journal` | `journal` |
| verify the log chain | `GET /data/logs/{connector}/verify` | `tessera_data_verify_log` | `verify` |
| propose an ingest | `POST /data/ingests` | `tessera_data_propose_ingest` | `propose-ingest` |
| run an ingest (owner) | `POST /data/ingests/{id}/run` | none | `run` |
| validate an ingest, writing no row (owner) | `POST /data/connectors/{connector}/validate` | none | `validate` |
| replay a download from custody (owner) | `POST /data/connectors/{connector}/replay` | none | `replay` |
| copy a connector's log and custody, or one executed cut, to the storage again (owner) | `POST /data/connectors/{connector}/resync` | none | `resync [--cut]` |
| clear stale `running` requests (owner) | `POST /data/requests/clear-stale` | none | `clear-stale` |
| propose a cut | `POST /data/cuts` | `tessera_data_propose_cut` | `propose-cut` |
| execute a cut (owner) | `POST /data/cuts/{id}/execute` | none | `execute` |
| export a cut's files | `GET /data/cuts/{id}/export` | `tessera_data_cut_export` | `export` |
| a cut's derived availability | `GET /data/cuts/{id}/availability` | `tessera_data_cut_availability` | `availability` |
| a snapshot's derived availability | `GET /data/snapshots/{id}/availability` | `tessera_data_snapshot_availability` | none |
| dry-run admission for a spec | `POST /data/availability-check` | `tessera_data_availability_check` | none |
| reject (owner) / withdraw (proposer) | `POST /data/requests/{id}/reject`, `…/withdraw` | `tessera_data_withdraw` | `reject` |

A run is checked against the connector's declared `ConnectorLimits` (runs per UTC day,
window days, cost per run), narrowed by the operator's `research-data.json` (mode 0600 in the
state directory; lists each runnable connector, its settings and limits, a
`daily_cost_cents_max` that defaults to 0, and `secrets: {name: "credential-ref:…"}`). Secret
values live in `research-data-secrets/` (0700/0600), are resolved only at run time, and are
redacted from errors; a request or a payload reference that contains one is refused. Runs per
day are checked twice. The operator's limit counts succeeded and running runs only. The
connector's declared limit protects the vendor, so it also counts failed runs, except one whose
report has `vendor_response_received: false`; `null` (the connector does not count responses)
and older reports count. No SQLite
write transaction is held while a connector downloads or a cut is written. Rows, logs, raw
custody and cuts are files under the operator's `data_root`, behind the small
`DatedDataStorage` interface (`dated_data_store.LocalDatedDataStorage`), so the platform
storage layer can replace them later; nothing here writes to project artifacts or remote
buckets.

**Connector operations.** `validate` runs the fetch, `normalize`, every row check and the
append plan, and writes no row. It makes no request record and spends no daily run, but a
declared cost is recorded in its audit event and counts towards `daily_cost_cents_max`, because
the vendor was called. Its payloads are kept in custody with a `validated` journal entry, so the
same bytes can be written later.

`replay` runs the installed connector's `normalize` over an earlier complete download, from an
ingest or a validation, halted or not. It never calls `fetch`, costs nothing and spends no
daily run. It is recorded as an ingest request whose `request.replay_of` names the download.
Rows keep the `known_at` the download's own ingest would have given them; `recorded_at` is the
replay:

- `late_arrival` defaults by basis, as in `ingest`. For a `source` connector (`keep_source`) a
  late arrival is filed at its source time and never replaces a newer release;
- with `restamp`, a late arrival is judged against the releases recorded before the download and
  re-stamped to the download's `retrieved_at`, so a replay cannot change as-of reads before the
  download. A release recorded after the download does not make a row late: the row keeps its own
  time and fills in history (still reported as a late arrival);
- a value that differs from one recorded for the same `known_at`, or from what this same
  download already recorded, is a revision in place, re-stamped to the replay like any other.

A replay halts rather than put an older value over one a later download recorded. Downloads journaled before this change do
not say they are complete and cannot be replayed.

`resync` never calls the vendor. It first repairs what a killed ingest left in the local log
(`recover_log`), so part of a batch is never copied. With a cut id it publishes the local files of a succeeded cut
whose publication failed, after checking them against the recorded manifest and repeating the
sealed-window check, and records the new `storage_sync` in the cut request.

A cleared run is a failed one: it frees the operator's daily run and still counts towards the
connector's declared limit. `clear-stale`
marks `running` requests older than `max_age_seconds` (an hour by default), or one named request,
`failed` with `cleared_stale_running`, and never one the service is executing.
`suggested_next_window` in the connector list is the inclusive window after the furthest day a
succeeded ingest reached, through today and within the window limit. It is per connector: it
does not know that two requests asked for different series or tickers.

A halted batch names the row (1-based), its key and the actual and allowed lengths. Secret
files are checked before a run is marked or a vendor called (`connector_secret_unavailable`
names the connector and the file), and `deploy-check` reports them as
`config.connector_secrets` without reading a value.

`tessera_control.connector_http` holds the shared request spacing (per host, across the
connectors of one process, not across processes) and the bounded retry of transport errors and
HTTP 408, 429, 500, 502, 503 and 504, with both forms of `Retry-After` capped at 60 seconds
(or, with `stop_beyond_cap`, a longer one ending the retries).

Sealed windows by date ([ADR 0345](0345-sealed-window-by-date.md)) narrow the cut routes: for
a connector a locked plan's sealed window names, proposing, executing, exporting and republishing (`resync --cut`) a cut (and
its availability read) refuse with `sealed_window_refused` unless the cut is an `as_of_cut`
whose `event_bound` is before the window or whose `event_floor` is after it; every
`log_export` of that connector refuses; unreadable windows refuse every cut of every connector
(`plan_seal_unreadable`). `GET /data/sealed-windows` lists the windows.

## Consequences

- ADR 0192's snapshot-level limit is lifted for dated-rows snapshots without a spec field.
  Specs, approvals, receipts, terms and published JSON Schemas are unchanged; the schema 99
  fingerprint changes once, for `research_data_requests`.
- Strict modules now refuse undeclared snapshots, public artifacts and receipt outputs, and a
  bound plan or a walk-forward fold bounds `as_of`. Non-strict campaigns are refused only for
  an input known to be later than `as_of` or the fold's train end.
- Availability is still read only from inline snapshot files: cut smaller or per fold.
- The kit trusts a `source`-basis connector's publication time for a key's first release.
  In-place revisions are re-stamped; late arrivals are too for a `retrieved` connector.
- A log written before late arrivals kept their source time is not rewritten: an older value it
  re-stamped as the newest stays visible. Ingest into a fresh log to correct it.
- A run whose process dies stays `running` and holds its daily run until the owner clears it
  (`clear-stale`). The journal's `started` entry shows whether its rows were written; clearing
  the request changes no row.
- Not built here: server-held log custody (D-5), a delegated rule for running ingests, a
  scheduled ingest runner, a dated entity master, coverage audits, and EDGAR acceptance times
  from the submissions API.

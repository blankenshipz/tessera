# tessera-trading-historicaldata

[HistoricalData.net](https://historicaldata.net) U.S. stock bars for the **Trading**
platform of Tessera. It is a separate distribution; a `tessera-control` install never
includes, imports, lists or runs it.

* `trading.historicaldata.archive`: owner-run ingest of a downloaded library under an
  operator-only `local_root` (`symbols.csv`, `day_by_symbol/`, `day_by_date/`,
  `minute_by_symbol/` and their manifests). Every data file is checked against the
  manifest's byte size and SHA-256 before it is parsed. `configured_csv` remains as a
  fallback for other vendors' bar CSVs.
* `trading.historicaldata.http`: subscription sync through the purchase's download link
  (`credential-ref:` secret `download_link`): the manifest first
  (`day_by_date/last-21-days_manifest.json` or `{collection}/manifest.json`), then each
  selected file, verified before it is kept.

Rules: rows are dated with no lookahead (raw daily bars known at 20:00 New York, settling
quantities after 28 days, corporate actions after 90 days, `adj_*` only at download, minute
bars at bar close); blank cells are never zero; the data class is always `private_derived`.
`dividend_type` is read as `+`-joined tokens (`CD`, `SC`, other 2-3 letter cash codes,
`CUR:XXX`, `ADJ:UNKNOWN`, `ADJ:SPIN:n:d` with `n`, `d` > 0); a cash amount is required
exactly when a cash code is present, so a non-cash spin-off row (`ADJ:SPIN:3:4`) ingests.

**Lifecycle entities (since connector version 3).** Each per-security file's bars are written to
an opaque entity `historicaldata.net:lc:<16 hex>`, the first 16 hex digits of
`sha256("hdnet-lc-v1|SYMBOL|first row date")` (`hdnet.opaque_lifecycle_id`). A listed file
and its later `_delisted_` copy (same symbol, same first row) share one entity, and a reused
ticker with a different first row gets its own. The entity carries `lifecycle.file`,
`lifecycle.symbol` and, for a delisted file, `lifecycle.delisted_at` rows, all known at the
download, so a delisting is only visible from the download that reported it. A day file and
a minute file of one listing whose first rows fall on different dates get different
entities. Join them through the security master only: its edges index maps each lifecycle
to its day entity and, when the library holds the lifecycle's minute file, to its minute
entity (`vendor.price_entity`, dimension `1m`). Never join on `lifecycle.symbol` or the
symbol in a file name: a reused ticker shares it, which would merge two companies. Versions 1-2 wrote bars to
`historicaldata.net:SYMBOL[@delisted:DATE]` (`hdnet.lifecycle_id`); those logs still read,
and `symbols.csv` reference rows keep that form (all known at download). The security
master reads closes from either form without changing any `security_id`; with an edges
index built before the opaque entities (v1-v2) it does not guess them and flags the
security `price_entity_unindexed` (rebuild the index).

> **Warning: never select a universe from entity names.** A legacy entity name such as
> `historicaldata.net:TWTR@delisted:2022-10-31` states a delisting that was not known on
> the dates of its early rows; choosing securities by such a name, or by which file a
> lifecycle sits in today, selects survivors. Select from rows visible `as_of` the decision
> time (for example `lifecycle.delisted_at` and the security master), never from names. The download link, keys and purchased files belong in
the private deployment, never here.

**Provisional stamps.** A settled split is not known until 90 days after its ex-date, so a
strict replay sees the raw price fall with no split. Beside each settled `split`, `dividend`,
`dividend_type`, `volume` and `vwap` row there is now a `<field>.provisional` row: same value,
`known_at` = the bar close, and a `basis` attribute. `provisional_observed` means the file was
downloaded within 36 hours of the close; `provisional_backfilled` means today's value is only
*assumed* to be what was shown then. Settled rows are unchanged. Say which one a study reads.

**Coverage.** The vendor's data starts on 2003-10-01. Both connectors declare it as
`coverage_start`, and a file with an earlier row is refused. A backbone cut at 2004 therefore
has only about 15 months of history behind it: too little for a long trailing window.

**Exchange calendar** (`sessions.py`, standard library only; import it by its full path). It
knows every NYSE/Nasdaq regular session from 2003-10-01 to 2028-12-31, the last year the NYSE
has published. Any query outside that range raises `CalendarRangeError`; it never guesses.

* Holidays: New Year's Day, Martin Luther King, Jr. Day, Washington's Birthday, Good Friday,
  Memorial Day, Juneteenth (from 2022), Independence Day, Labor Day, Thanksgiving, Christmas.
  A Sunday holiday is observed on Monday and a Saturday one on Friday, except that a Saturday
  New Year's Day is not observed at all (2021-12-31 and 2027-12-31 are sessions).
* Special closures: 2004-06-11, 2007-01-02, 2012-10-29 and 2012-10-30, 2018-12-05, 2025-01-09.
* Early closes (13:00 New York) are sessions: July 3, the day after Thanksgiving and December
  24 when they are sessions, and 2003-12-26. Unscheduled halts and late opens are not modelled.
* The rules reproduce the NYSE table for 2026-2028. A closure announced later must be added by
  hand, and the end date moves only when the NYSE publishes more years.

**Priced rows on a closed day are refused (archive only).** A daily file with a priced row (all
four prices) on a weekend, holiday or special closure, or after the calendar's end, halts the
archive ingest with no rows, whatever the window. Unpriced event-only daily rows, minute bars
and `configured_csv` files are not checked. **The HTTP connector (`remote.py`) does not apply
this rule**: a file synced over HTTP can still store such a row.

**Returns and audit** (pure functions; no log is written):

* `total_return(prev_close, close, split, dividend, dividend_type)` is
  `(close * share_multiplier + dividend) / prev_close - 1`; `gross_return` omits the `- 1`. A
  split is `from:to`, so `1:3` triples the shares. It refuses (`ReturnRefused`) `ADJ:UNKNOWN`,
  a `CUR:XXX` dividend and a dividend at or above the prior close. The value of shares received
  in a spin-off is not in the vendor's row and is not included.
* `event_factor` and `audit_factor` reproduce the vendor's adjustment for auditing only. They
  differ from the return on dividend days by design.
* `audit_corporate_actions(price_days(rows))` compares each day's events with the factor implied
  by `adj_close`; `row_exclusion_declaration` turns the result into the stage's declaration.
  `adj_*` is an audit oracle here, never a feature.
  Both `adj_close` values of a pair must come from one download. A log keeps the first download
  time of an unchanged value, so a day added by a later ingest is `ca_basis_mixed` there; to audit
  it, pass the rows the connector reads from the one newest file.
* `require_label_freezable` lets a label younger than 90 days be frozen only when that name and
  day were checked and gave no finding. A report's `known_through` is when the latest row it read
  became known: a clean audit does not cover a label computed before that time.

Design and verification notes: `DESIGN.md` (this package).

## Library in object storage, slices on workers

`library.py` keeps a purchased library in the configured storage instead of on the control host, and
cuts a slice of it on a remote worker. It works with any storage that offers `publish_library`,
`fileset` and `staging_plan`; the optional `tessera-storage-cloudflare-r2` does, and this package
neither imports nor requires it. Licensed data needs that plugin's private-bucket opt-in and the
Trading module enabled; otherwise publishing is an error and nothing is sent.

```python
from tessera_trading_historicaldata.library import plan_slice, publish_library

# storage: see "Load and unload on a worker" in the plugin's README
report = publish_library(storage, "/data/library", never_publish=[download_link])
plan = plan_slice(
    storage,
    report["fileset_id"],
    symbols=["KO"],
    collections=["day_by_symbol"],
    issued_for="worker 12, provider X",
    max_outputs=4,
    max_output_bytes=5 * 10**9,
)
plan.write("plan.json")
```

Then, on the worker:

```sh
python -m tessera_storage_cloudflare_r2.staging run --plan plan.json \
  --scratch-root /scratch --budget-bytes 20000000000 --work-bytes 19000000000 -- \
  python -m tessera_trading_historicaldata.library cut --as-of 2026-12-01T00:00:00Z
```

- **What is published:** the delivery files the manifests list, the manifests and `symbols.csv`. The
  vendor's `update.py`, readmes and anything else in the directory are not. `never_publish` refuses a
  manifest or symbol list that contains the download link; the link is never part of a plan.
- Each file is hashed against the vendor's manifest before it is sent. A listed file that is not on
  disk is an error unless `allow_missing=True`. Nothing local is deleted: free the disk yourself once
  `publish_library` has returned.
- A slice holds every lifecycle of the named symbols, the manifests and `symbols.csv`. Cross-section
  files hold all symbols, so they are included only when no symbol is named.
- **Plan the disk for the cut, not for the slice.** `cut_slice` writes three things into scratch: a raw
  custody copy of the slice, a row log and the cut. The last two are JSON with a row for each value, so
  they are much larger than the CSV. In a test with 300 synthetic minute bars, the log took about 80
  times the CSV and the cut about 60 times. Pass `--work-bytes` of about 150 times the slice, or
  measure a small slice of your own first, and name few symbols at a time. `max_output_bytes` must
  hold the cut (default 1 GiB), and the cut's rows are one file, which R2 accepts up to 5 GiB.
- `issued_for` is required and names the worker and its provider; it is stored in the session's record,
  as is the optional `issued_by`.
- **The worker's cut** runs the archive ingest, which checks every file against its manifest again,
  and writes `cut/dated-rows.json` and `cut/dated-rows.jsonl` as results. Facts known only at
  download are dated by this ingest, so an earlier `--as-of` leaves them out. The cut is a result to
  accept, not a cut request of the control plane, and the worker does not check sealed windows.

## Archive status (read-only)

`status.py` checks a downloaded library without ingesting it: every file each manifest lists
is re-hashed and reported `ok`, `missing` or `digest_mismatch` (expected and actual SHA-256),
files on disk that no manifest lists are `extra`, and a manifest entry reached through a
symlink is `outside_root` and never read. A name outside the strict pattern (letters, digits,
`._-/`, 1-255 characters, relative, no `.`/`..`/empty segment) is `invalid_name` and not
echoed; an entry without `bytes`/`sha256` is `invalid_entry`; an unreadable file or CSV is
`unreadable`; a FIFO or device is `special_file`. Coverage
per dataset gives files, rows, distinct symbols and first/last date. The output holds
relative file names, hashes and counts only, never row content. A missing archive root
(`archive_missing`) or an archive with no manifest (`manifest_missing`) fails closed.

**Coverage by year.** `coverage_by_year` audits the daily files against the exchange calendar.
Minute files are not included. `datasets.day_by_symbol` (per-security files) and
`datasets.day_by_date` (cross-sections, read as one series, so lifecycle counts are null) are
separate because they repeat the same rows. Each gives file counts (`unusable_files`: cannot be
read, or no date or price columns), `undated_rows` and, under `years`:

| Key | Meaning |
|---|---|
| `lifecycles` = `listed_lifecycles` + `delisted_lifecycles` | Lifecycles with a dated row that year. Files with the same symbol and first row date are one lifecycle, delisted if any of them is a `_delisted_` file |
| `priced_rows` | Rows with all four prices; a day held by both files of a lifecycle counts once |
| `missing_sessions` | Sessions between a lifecycle's first and last priced day with no priced row, summed over lifecycles. `missing_days` is the distinct dates |
| `event_only_sessions` | Such sessions that have an unpriced row with an event; not counted as missing |
| `non_session_rows`, `non_session_priced_rows` | Rows dated on a day with no session, and the priced ones among them |
| `declared_missing_days` | Days in the manifests' `trading_days_missing`: `declared_and_missing` + `declared_not_missing` + `declared_not_observable` (not a session, or inside no lifecycle's span) |
| `declared_event_only_days`, `event_only_and_missing` | Days in `event_only_days`, and those some lifecycle misses |
| `missing_not_declared` | Missing days no manifest declares |

Nothing is inferred before a lifecycle's first priced day or after its last, so a delisted file
that stops early is not flagged. The declared lists are per day, not per security, so
`missing_not_declared` includes days on which a single security did not trade. A root manifest's
lists apply to both datasets, a collection manifest's to its own. A malformed list is ignored
and named in `declared_day_problems`. A year with any date outside the calendar is
`calendar_out_of_range` with null counts. None of this changes `state`.

**Manifest conflicts.** `manifest_conflicts` lists each file that manifests list with different
sizes or digests (`path`, and each listing's `manifest`, `sha256`, `bytes`), including one
manifest listing it twice. Any conflict makes `state` `mismatch`, even if one listing verifies;
identical repeats are not conflicts.

* CLI, local: `tessera trading historicaldata-status <archive-path> [--state-dir <dir>]`
  (refuses with `trading_module_disabled` unless the module is enabled for that instance;
  exit 0 all ok, 1 mismatch, 2 module disabled or missing archive or manifest).
* API: `GET /trading/data/historicaldata/archive-status` (`data:read`) and the MCP tool
  `tessera_trading_historicaldata_archive_status`, mounted through the Trading plugin entry
  points. Neither takes a path: they read only the `local_root` the operator set for
  `trading.historicaldata.archive` in `research-data.json`, never echo it, refuse with
  `trading_module_disabled` (the tool is not registered) until the module is enabled, and
  allow one status read at a time per process (`archive_status_busy`).

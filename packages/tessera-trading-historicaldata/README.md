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

**Lifecycle entities (connector version 3).** Each per-security file's bars are written to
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
  day were checked and gave no finding.

Design and verification notes: `DESIGN.md` (this package).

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

* CLI, local: `tessera trading historicaldata-status <archive-path> [--state-dir <dir>]`
  (refuses with `trading_module_disabled` unless the module is enabled for that instance;
  exit 0 all ok, 1 mismatch, 2 module disabled or missing archive or manifest).
* API: `GET /trading/data/historicaldata/archive-status` (`data:read`) and the MCP tool
  `tessera_trading_historicaldata_archive_status`, mounted through the Trading plugin entry
  points. Neither takes a path: they read only the `local_root` the operator set for
  `trading.historicaldata.archive` in `research-data.json`, never echo it, refuse with
  `trading_module_disabled` (the tool is not registered) until the module is enabled, and
  allow one status read at a time per process (`archive_status_busy`).

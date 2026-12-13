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
bars at bar close); each listing lifecycle (`{SYMBOL}_day.csv` vs
`{SYMBOL}_day_delisted_{date}.csv`) is its own entity; blank cells are never zero; the data
class is always `private_derived`. The download link, keys and purchased files belong in
the private deployment, never here.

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

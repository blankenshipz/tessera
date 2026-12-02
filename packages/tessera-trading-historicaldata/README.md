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
the private `tessera-trading-lab` deployment, never here.

Design and verification notes: `DESIGN.md` (this package).

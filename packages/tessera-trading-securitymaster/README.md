# tessera-trading-securitymaster

> **EXPERIMENTAL.** Not fit for research use yet: vendor ticker mixing, a single pattern for
> merger terms and company-level (not security-level) identity are open. It stays behind the
> Trading module gate; do not rely on its universe or final returns for any result.

A dated, cited **security master** for the **Trading** platform of Tessera: listings,
ticker intervals, CIK links, exchange moves, mergers (cash, stock, mixed), spinoffs,
bankruptcies, delistings with a reason class, deregistrations, and a final return for each
delisting under a versioned, digest-pinned policy. It is a separate distribution; a
`tessera-control` install never includes, imports, lists or runs it, and every entry point
refuses (`trading_module_disabled`) unless the Trading research module is enabled.

Inputs (each stored through the connector kit, with raw custody and dated rows):

* `trading.secmaster.vendor`: a vendor `symbols.csv` and the first/last row of each
  `day_by_symbol` file (HistoricalData.net layout), checked against the manifest.
  `symbols.csv` is `high` confidence only when the root manifest vouches for it; with
  `symbols: optional` a library without one builds provisional, `low` confidence lifecycles.
* `trading.secmaster.edgar`: SEC `company_tickers.json`, `submissions/CIK*.json` (and older
  pages), and primary documents for Forms 25, 25-NSE, 15, 8-K items 1.01/1.03/2.01/3.01/5.01,
  DEFM14A, S-4, 10-12B/G, with best-effort term parsing. Polite: a declared User-Agent and
  at most ~8 requests per second.
* `trading.secmaster.review`: owner resolutions and approved policies.
* `trading.secmaster.master`: the materialized master written by a build.

Every fact carries `known_at`, a citation and a confidence or `needs_review` flag. Every
query (`universe(on, as_of)`, `resolve(ticker, on, as_of)`, event history,
`final_return(security, as_of)`) resolves from facts known at `as_of`, so later information
cannot leak.

Defaults are textbook (Shumway 1997; Shumway and Warther 1999; Beaver, McNichols and Price
2007): -30% for performance-related, voluntary and unknown delistings; deal value for known
merger terms. They are configuration, not data. No vendor files, real data or strategy
ship in this package.

**Calibration.** `calibration.py` measures the resolver against a frozen, hand-labelled sample
(`load_sample`, `resolve_sample`, `calibration_report`) and reports pass, fail or not evaluated
for sample size, stratification, terminal-reason accuracy, cash-merger return, unknown share and
ticker reuse, with a digest of the sample and of the report. It only measures: the label stays
`secmaster-experimental` until the owner signs off a reviewed change.

Surfaces: control API routes under `/trading/data/secmaster`, MCP read/propose tools
`tessera_trading_secmaster_*`, the CLI `tessera trading secmaster build|status|universe|
events|final-return|audit|review|policy`, and a static v2 tool manifest
(`manifest.json`). Design notes: `DESIGN.md` (this package) and
`docs/trading-security-master.md`.

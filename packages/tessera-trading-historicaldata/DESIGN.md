# Trading-scoped HistoricalData.net wrappers

Status: part of the Trading module v1 (research and backtest only; no order placement).
Rides on ADR 0199 (connector kit). No core file changed.

The vendor is **HistoricalData.net** (`.net`). An earlier pass looked at `historicaldata.com`,
which does not resolve to a working site, and parsed HistData.com formats as a stand-in.
Those HistData.com parsers have been removed.

## 1. Sources checked (Nov 27, 2026)

| Source | What it gave |
|---|---|
| `https://historicaldata.net/api/docs/stocks/README.md` | Product README sections 1-9: layout, columns, manifest, `symbols.csv`, invariants I1-I15 |
| `https://historicaldata.net/api/docs/LICENSE.txt` (updated 2026-09-14) | Licence: no redistribution, links and credentials only for covered users, attribution for published research |
| `https://historicaldata.net/file/stocks_sample_2022H2.zip` (free sample) | Real bytes: CRLF ASCII, exact headers, root `manifest.json` with path names, TWTR delisted lifecycle |
| `/openapi.json`, `api.html`, `faq.html`, `terms.html` | Public `/api/symbol`, `/api/status`, `/api/catalog` are metadata only, no key. Paid files come through the purchase's **download link**; `update.py` ships with a purchase |
| `update.py`, `minute_by_symbol` docs | `update.py` is not published separately (404 under `/api/docs/`). The minute layout is in README §2 |

## 2. Verified layout implemented (`hdnet.py`)

**Files and names** (§1): `day_by_symbol/{SYMBOL}_day.csv` (listed lifecycle),
`day_by_symbol/{SYMBOL}_day_delisted_{YYYY-MM-DD}.csv` (one per delisted lifecycle),
`day_by_date/{YYYY-MM-DD}_day.csv` (rolling ~25 days), `minute_by_symbol/{SYMBOL}_minute[_delisted_{date}].csv`,
`minute_by_date/{date}_minute.csv`, `*/manifest.json`,
`day_by_date/last-21-days_manifest.json`, `symbols.csv`. The name rule: strip the trailing
`.csv`, split on `_`; a symbol never contains `_` and may contain dots (`AACT.WS`).

**Daily columns (17, fixed order):** `date, open, high, low, close, volume, vwap,
transactions, adj_open, adj_high, adj_low, adj_close, adj_volume, adj_vwap, dividend,
dividend_type, split`. `day_by_date` inserts `symbol` as column 2. The header must match
exactly.

**Minute columns (18):** `timestamp` (`YYYY-MM-DD HH:MM:SS`, New York wall clock, minute
start) + the 16 above + `session` (`pre`/`reg`/`post`/`event`; `event` = a 00:00:00
corporate-action marker with blank prices and quantities).

**Manifest** (§6): `product`, `files_count`, `bytes_total`, `trading_days_missing`,
`corrections[{symbol,date,dividend,dividend_type,split}]`, `files[{name,bytes,sha256,
delisted?}]`; also `event_only_days` (§5) and, in the sample, `first_day`/`last_day`.
Names are relative to the manifest's directory (bare names in collection manifests, paths
in the sample's root manifest).

**`symbols.csv`** (§6): `symbol, symbol_history, name, type, exchange, status
(active|delisted|renamed), delisted_at, cik, figi`. One row per lifecycle. Read by header
name because the README gives no column order and the sample has no `symbols.csv`.

**Row checks (§9):** I2 ascending with no repeats; I3 low ≤ open,close ≤ high; I4 day
prices > 0; I5 volume ≥ 0; I6 priced rows carry volume; I7 adjusted prices all present or
all blank; I10 `from:to[+from:to]` splits; I11 a dividend amount exactly when
`dividend_type` holds a cash code (`+`-joined tokens: `CD`, `SC`, other 2-3 letter codes,
`CUR:XXX`, `ADJ:UNKNOWN`, `ADJ:SPIN:n:d` with n, d > 0; `ADJ:*` and `CUR:*` alone are not
cash, so a non-cash spin-off row ingests); I12 dividend > 0; I13
session values and event markers. A blank cell means "not available" (§3), so it produces
no row and is never stored as zero.

Two checks go beyond §9. A split with a zero side (`1:0`, `0:1`, in any `+` term) and a zero
`adj_open`, `adj_high`, `adj_low` or `adj_close` halt the file: neither can be a real value, and
both break the return arithmetic. The one exception is a minute bar whose raw price is itself
zero, which I4 does not forbid. `adj_volume` and `adj_vwap` may be zero, because a day can have
no volume.

## 3. Point-in-time (`known_at`) rules

| Data | `event_time` | `known_at` | Why |
|---|---|---|---|
| Daily `open/high/low/close` | `{date}T00:00:00Z` (date label) | 20:00 New York on that date | Daily volume counts extended-hours trades, so the day isn't complete at 16:00 |
| `volume`, `vwap`, `transactions` (day and minute) | same | min(download, day end + 28 days) | The feed revises these for about two trading weeks; 15 trading days are refetched nightly (§1) |
| `dividend`, `dividend_type`, `split` | same | min(download, day end + 90 days) | Corrections run for 90 days (§6) |
| `split.provisional`, `dividend.provisional`, `dividend_type.provisional`, `volume.provisional`, `vwap.provisional` | same | bar close | Separate keys beside the settled rows; `basis` is `provisional_observed` (downloaded within 36 h of the close) or `provisional_backfilled` |
| `adj_*` (per-security files) | same | download time | Each row is adjusted for every **later** action (§4); a backtest must not see them early |
| `delivery.covered_range.provisional` (daily per-security files) | first covered day | download time | Which days one download covered (§7, adjustment basis) |
| `adj_*` in `day_by_date` | not stored | n/a | Equal to the raw columns by design (§1) |
| Minute OHLC | minute start (UTC) | minute start + 60 s | Bar close |
| Minute `event` marker | 00:00 New York | rule for event columns | Not a priced observation |
| Manifest metadata, `symbols.csv` | day / 2003-10-01 anchor | download time | Only known once the file is fetched |

A row dated before `COVERAGE_START` (2003-10-01) halts its file, whatever the window.

A bar not finished at download time is never stored early: the archive refuses the ingest,
and HTTP sync drops it by default (`unfinished_bars: refuse` is available).

## 4. Lifecycles: reused tickers are never merged

* Per-security bar files (since connector version 3) map to an opaque entity per lifecycle,
  `historicaldata.net:lc:<16 hex of sha256("hdnet-lc-v1|SYMBOL|first row date")>`. The
  name carries no delisting date or status (no later knowledge on early rows), and a listed
  file later sealed as `_delisted_{date}` keeps its first row and so its entity. Each
  entity carries `lifecycle.file`, `lifecycle.symbol` and, for a delisted file,
  `lifecycle.delisted_at` rows known at download. A day file and a minute file of one
  listing hash their own first rows, so they can get different entities; the security
  master's edges index maps a lifecycle to both (`vendor.price_entity`, dimension `""` for
  day and `1m` for minute). Join the grains through it, never through `lifecycle.symbol`
  (a reused ticker shares the symbol).
* Versions 1-2 used `historicaldata.net:TWTR` (listed) and
  `historicaldata.net:TWTR@delisted:2022-10-31` (`lifecycle_id`); those logs remain
  readable and `symbols.csv` reference rows keep that form (a `renamed` row gets
  `…@renamed:{figi|cik|name-hash}`; two rows for the same lifecycle halt the ingest). The
  security master maps each legacy lifecycle to its opaque entity and reads closes from
  either. Never select a universe from entity names.
* Cross-section rows (`day_by_date`) name the symbol *as of that day*. They go to
  `historicaldata.net:xs:{SYMBOL}` and are not joined to a lifecycle automatically. README
  §7.5 makes that join the user's decision (CIK, FIGI, `symbol_history`).
* Manifest metadata is kept: `trading_day_missing` and `event_only_day` rows on
  `historicaldata.net:manifest:{product}`, `delisted_as_of` on the cross-section entity, and
  `correction.{dividend,dividend_type,split}` (text, `""` = withdrawn), which `price_days`
  applies (§7). The manifest bytes stay in raw custody.

## 5. Wrappers

**Archive** (`trading.historicaldata.archive`, v4). Request:
`{paths: [relative paths], format: historicaldata_net | configured_csv, window?}`.
`local_root` is operator-only and stays out of provenance.

* For each data file, the nearest manifest that lists it is used: the file's own
  directory (`manifest.json`, and `last-21-days_manifest.json` for `day_by_date`), then
  parent directories.
* The file is verified by size and SHA-256 before parsing. An unlisted file or any
  mismatch halts the ingest with no rows.
* `symbols.csv` is checked when a manifest lists it; otherwise it is marked
  `symbols-unlisted` in its reference.
* Path safety: no `..`, no absolute paths, no symlinks anywhere under `local_root`, and a
  1 GiB per-file cap.

**HTTP sync** (`trading.historicaldata.http`, v4). Request:
`{collection: day_by_date | day_by_symbol | minute_by_symbol, symbols, include_symbols_csv, window}`.

* It fetches the manifest (`day_by_date/last-21-days_manifest.json` or
  `{collection}/manifest.json`), selects files (dated files inside the window, or every
  lifecycle file of each requested symbol, max 500), downloads each one and verifies it
  before yielding.
* **Download link.** The link is a bearer capability, so it is a `credential-ref:` secret
  (`download_link`). It is never written into references (which use the logical
  `historicaldata.net:<path>`), the journal, reports, errors, `repr` or `public_config`. A
  response that echoes it is refused. Links without a capability path or query, `http://`
  links and links with userinfo are refused.
* **URL join (unverified).** How a collection path joins onto the link is not published.
  `file_url_template` defaults to `{link}/{path}`; `{link_path}` and `{link_query}` are there
  for signed links. Set it from the `update.py` that ships with the purchase.
* An optional header secret (`api_key` + `auth_header`) is supported, but the vendor
  doesn't document one.
* **Rate and retries.** Requests are spaced by `min_interval_seconds` (floor 0.25 s,
  default 1 s). 429/5xx responses and transport errors are retried with exponential
  backoff; a numeric `Retry-After` is honoured, capped at 60 s, with `max_retries` ≤ 5.
  401/403/404/410 is a fixed "expired link or not entitled" error.
* **Cost.** The wrapper declares `cost_cents_per_run=1`, so core's default
  `daily_cost_cents_max=0` refuses runs until the owner sets the real cost and budget.

## 6. Scope, licence, data class

* Entry points are only in `tessera.trading.connectors`. `discover_trading_connectors()`
  returns nothing, and `from_operator` refuses, unless the `trading` module is enabled.
  Core never imports the package.
* `data_class` is always `private_derived`. `public` and public-sounding licence labels
  are refused. The default label is `historicaldata-net-license`.
* The licence forbids redistribution, including derived outputs that reconstruct the data,
  and requires attribution in published research. Keep the data in the private deployment
  only.
* Public (tessera repo): this package and synthetic tests. Private
  (the private deployment and the instance state directory): the `research-data.json`
  entry, the `credential-ref:historicaldata-net-link` secret file, `local_root` and the
  purchased files.

```json
{"connectors": {
  "trading.historicaldata.http": {
    "secrets": {"download_link": "credential-ref:historicaldata-net-link"},
    "settings": {"file_url_template": "{link}/{path}"}},
  "trading.historicaldata.archive": {"settings": {"local_root": "/srv/historicaldata"}}}}
```

## 7. Returns and the corporate-action audit

`returns.py`: `gross_return = (close * share_multiplier + dividend) / prev_close`;
`event_factor = share_multiplier * prev_close / (prev_close - dividend)`, times `d / n` for
`ADJ:SPIN:n:d`; `audit_factor = event_factor * close / prev_close`, the `adj_close` ratio the
vendor's method implies. For MSFT 2004-11-15 they are 1.01668, 1.11454 and 1.01859.

`integrity.py` (rule `hdnet-ca-integrity-v2`), per lifecycle and consecutive priced days, with
`f_t = (adj_close_t / adj_close_{t-1}) / (close_t / close_{t-1})`:

| Code | When | Excluded |
|---|---|---|
| `ca_unexplained` | `f_t` is more than 2 % from 1 with no split, cash dividend or `ADJ:SPIN` in the pair | yes |
| `ca_ratio_mismatch` | `span_event_factor` is more than 2 % from `f_t` | yes |
| `ca_unverifiable` | an event has no computable factor (`ADJ:UNKNOWN`, `CUR:XXX`, dividend at or above the prior close), so the return functions refuse it too; or a correction could not be applied safely | yes |
| `ca_spin_value_omitted` | the factor matches, but the pair has an `ADJ:SPIN` | yes |
| `ca_unadjusted_drop` | raw return at or below -33 % or at or above +50 %, no event, `f_t` near 1 | no |
| `ca_basis_mixed`, `ca_not_checked` | the two `adj_close` values have different adjustment bases, or one is missing | counted only |
| `ca_event_pending` | an event on an unpriced day after the lifecycle's last close | counted only |

**Events on unpriced days.** A halt or an event-only row has no close, so its events belong to the
next priced day's return. The audit carries them there, and `priced_pairs` returns each pair with
its `carried` days. Label such a pair with `span_total_return(..., carried=pair.carried)`;
`total_return` with only the end day's cells omits them, even though the pair is clean.

The span functions follow one share from the earlier close. In date order each event pays
`shares * dividend` and then multiplies `shares` by its split, so a dividend is per share of its
own day, before that day's split. Cash is held, not reinvested. For the factor, each event is
measured against the earlier close divided by the shares held so far.

An event before the first close has no earlier price and is dropped. An event after the last close
is still open: no return includes it, so it changes no verdict, and `ca_event_pending` counts it
until a later close pairs it. Its own day is never clean.

**Spin-offs.** The vendor's row gives the price factor but not the value of the distributed shares,
so the return is too low by that value. The day is excluded; no value is estimated. Only a checked
pair gets the finding: a spin-off day with a missing or mixed `adj_close` is counted there instead.

**Adjustment basis.** An `adj_close` that did not change is not appended again, so after a daily
re-download its `known_at` is older than today's although one file gave both. Each daily
per-security delivery therefore stores `first/last@download` over the days it wrote.

* A day's basis is the latest visible delivery covering it. A value known later than that delivery
  keeps its own time as its basis, and so does a day no delivery covers (older logs).
* The download time is in the value so that a repeated range is recorded again. One re-download
  adds one row per file even when no bar changed.
* A one-day delivery relates no two days and writes no row. Minute files are not audited and write
  none.
* The field ends in `.provisional` because it is not a settled vendor fact; the settled rows are
  unchanged.
* Not detected: a cell that a later delivery blanks keeps its old value, and downloads ingested out
  of order can leave an older value visible. Both affect only the audit's verdict, never a raw
  close.

**Corrections.** `price_days` applies the manifest's `correction.*` rows it is given, cell by cell,
when the correction became known after the cell's own row; `""` withdraws a cell. Pass
`lifecycle.symbol` rows too, because a correction names a symbol and bars use an opaque entity. It
applies to the one lifecycle with that symbol whose passed days span the date. `xs:` and version
1-2 entities carry the symbol in their name, and each entity kind is resolved on its own.

| Case | Result |
|---|---|
| Two lifecycles of one kind match | cells kept, day `ca_unverifiable` (`correction_ambiguous`) |
| No match, and a lifecycle spanning the date has no symbol row | same (`correction_unmapped`) |
| The corrected cells are not a valid event | same (`correction_malformed`) |
| No match, every passed symbol known | ignored: it concerns a security that was not passed |
| Filed under a symbol the lifecycle no longer uses | ignored, **not detected** |

After a withdrawal the pair can be `ca_unexplained` until the adjusted file is downloaded again.

A label is `settled` when `day + 90 d <= as_of`. Before that it is `provisional` and may be frozen
only on a clean check. Clean means checked with no finding, so a skipped day and a reported
`ca_unadjusted_drop` (which looks exactly like a split not entered yet) both wait.

## 8. Tests and checks

* `tests/test_hdnet_provisional_stamps.py`, `tests/test_hdnet_total_return.py` and
  `tests/test_hdnet_ca_integrity.py` cover provisional rows, returns and the audit.
* `tests/test_hdnet_unpriced_event_days.py` covers carried events, span returns, corrections and
  the ingest refusals; `tests/test_hdnet_spin_off_label.py` the spin-off exclusion;
  `tests/test_hdnet_download_basis.py` the delivery rows and the adjustment basis.

* `tests/test_trading_historicaldata.py`: 53 tests, all mocked (`httpx.MockTransport`,
  synthetic fixtures in the exact published layout, CRLF), with no network.
* Fixtures cover the TWTR listed and delisted lifecycles, SHA-256, size and count
  mismatches, `day_by_symbol`, `day_by_date` and minute parsing, `known_at` rules, the
  download-link redaction, and core isolation.
* Real-data smoke run (not committed) against the free 2022H2 sample:
  * the four daily files verify against the sample manifest and ingest 6,041 rows;
  * the TWTR minute file verifies and ingests (one day: 9,328 rows in 23 s; ten days:
    67,474 rows in 166 s).
* The minute timing shows the core `DatedRowLog` append does not scale to full minute
  histories. That is a platform storage item, not fixed here.

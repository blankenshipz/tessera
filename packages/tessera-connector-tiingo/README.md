# tessera-connector-tiingo

Optional Tessera research connectors for [Tiingo](https://www.tiingo.com) news and end-of-day
prices, for the research connector kit (ADR 0199). This package ships no data and no token:
each operator supplies their own Tiingo API token.

```sh
pip install tessera-control ./packages/tessera-connector-tiingo
```

Installing the package registers two connectors under the `tessera.research_connectors`
entry-point group: `tiingo_news` (`tiingo.news`) and `tiingo_eod` (`tiingo.eod`). Nothing runs
until the owner configures and starts an ingest. `tessera-control` is a peer install: this
package never pins or vendors it, and core never imports this package. Without it, core works
unchanged.

## Operator configuration

The token is a secret named `api_key`. Map it to a credential reference in the private operator
config (`research-data.json`); placeholders only:

```json
{"connectors": {
  "tiingo.news": {"secrets": {"api_key": "credential-ref:tiingo-api-key"}, "settings": {}},
  "tiingo.eod":  {"secrets": {"api_key": "credential-ref:tiingo-api-key"},
                  "settings": {"eod_availability": "next_day_0600_et"}}}}
```

The token travels only in the `Authorization: Token <key>` header, only to the configured
`https` host. It is never put in a query string, a payload reference, a public config, a log,
an error, a report or raw custody. A response that echoes the token is refused before it is
kept. Errors are fixed text (no URL, no exception message, no response body). Redirects are
never followed. Agents never see the token.

Settings (an unknown key is refused):

| Setting | Default | Meaning |
|---|---|---|
| `base_url` | `https://api.tiingo.com` | `https://host[:port]` only: no user, path, query or fragment |
| `min_interval_seconds` | `0.25` | spacing between requests (floor `0.05`) |
| `max_retries` | `3` | retries for transport errors and HTTP 500/502/503/504 (cap 5) |
| `max_requests_per_run` | `40` | request budget per ingest, retries included (cap 5000) |
| `timeout_seconds`, `max_bytes` | `30`, 64 MiB | per request |
| `licence_label` | `tiingo-internal-use` | any licensed slug; a public label is refused |

News policy: `timestamp_errors` (`fallback` \| `halt`), `tagging_basis` (`strict` \|
`trust_vendor`), `tagging_fresh_seconds` (86400), `known_at_lag_seconds` (0, at most 86400),
`page_limit` (1000), `chunk_days` (1, at most 7), `max_pages_per_chunk` (50),
`confirm_short_pages` (`true`), `bad_rows` (`halt` \| `skip_and_flag`).
EOD policy: `eod_availability` (`next_day_0600_et` \| `same_day_2000_et` \|
`same_day_1730_et`), `unfinished_bars` (`drop` \| `refuse`) and `bad_rows` (`halt` \|
`skip_and_flag`). The safe default is the first
value in each list. Every setting except the token is in `public_config`, so it changes the
connector's `config_digest` and shows in every cut manifest.

Changing `eod_availability`, `known_at_lag_seconds`, `tagging_basis` or
`tagging_fresh_seconds` on an existing log changes `known_at` between runs, so a later revision
could be dated wrongly: start a new log instead.

`bad_rows=skip_and_flag` leaves out one bad article or bar instead of halting the run, and writes a
marker row in its place: field `tiingo.news.rejected` or `tiingo.eod.rejected`, the reason code as
its value, and `reason` and `row_sha256` attributes. The marker is known at download. Raw custody
keeps the vendor row. A payload that is broken as a whole still halts, and so does a malformed
timestamp under `timestamp_errors=halt`.

Neither connector ever returns a complete vendor file: do not ingest with `full_file=True`
(every key outside the window would be reported as missing).

## `tiingo.news`: `GET /tiingo/news`

Request: `{"tickers": [...], "sources": [...], "tags": [...], "firehose": false,
"include_description": true}` plus the ingest `window` (`YYYY-MM-DD` days). At least one
filter is required unless `firehose` is `true`; prefer ticker-filtered requests (the firehose
is thousands of articles a day, six or more rows each). Tickers are sent lower-case, at most 25
per call; the window is split into `chunk_days` slices; each slice is paged by `offset` with
`sortBy=crawlDate` until a short page. A short page that is not empty is confirmed by one more
request right after it, which must be empty, so a server that silently caps `limit` halts the
ingest instead of truncating it (`confirm_short_pages=false` skips that request once the limit
is verified live). A page longer than `limit`, or more than `max_pages_per_chunk` pages, halts
the ingest: nothing is silently truncated. The connector is stateless; re-run with a window
that overlaps the previous one by a day.

Rows per article (entity `tiingo.news:<id>`, event time the earlier of `publishedDate` and
`crawlDate`, and once stored never moved by a later crawl):
`news.title`, `news.digest` (sha256 of the vendor object, so any vendor edit is a new release),
`news.description` (optional), `news.tickers`, `news.tags`, and one `news.mention` row on
`tiingo:<TICKER>` per tagged symbol. `tiingo:<TICKER>` is a vendor symbol, not a security.

When a later download shows an article without its description, tickers, tags or a mention it had,
those rows are retracted, known at that download (`basis=removed_on_refresh`). An article that is
missing from a download is left alone. This is connector version 2. Version 1 used `crawlDate` as
the event time, so a re-crawled article counted twice; the first version 2 run that sees such an
article keeps its earliest time and retracts the others.

`known_at` (anti-lookahead):

| Timestamps | `known_at` | `basis` |
|---|---|---|
| `publishedDate` and `crawlDate` valid | the later of the two | `max_published_crawl` |
| both valid, `publishedDate` more than a day after `crawlDate` | `crawlDate` | `crawl_published_implausible` |
| only `crawlDate` valid | `crawlDate` | `crawl_only` |
| only `publishedDate` valid | download time | `retrieved_fallback` |
| neither valid | the ingest halts | n/a |

Then `known_at_lag_seconds` is added (not to the download-time fallback) and the result is
rounded **up** to the second. `known_at` is never capped at the download time: it depends only
on the vendor timestamps, so every run gives an article the same `known_at` and a later edit is
recorded as a revision in place, re-stamped to when it was found. An article whose `known_at`
is still after the download time (a future `publishedDate`, or inside the lag) is skipped that
run and stored by the next overlapping run. Timestamps without an offset are UTC; a timestamp
that cannot be represented (for example in year 9999) is malformed. With
`timestamp_errors=fallback` a malformed timestamp is treated as missing (which only moves
`known_at` later); `halt` stops the ingest. A source that moves `publishedDate` when it edits a
story within a day of the crawl still moves `known_at`; the `news.digest` row records the edit.

A title of `null` is stored as an empty title with `title_missing=true`. A ticker or tag list too
long for one row value is cut between names, with `truncated=true`, `total` and `full_sha256`; the
mention rows are never cut.

Article text never halts the ingest. `news.title` and `news.description` keep newlines and
tabs; `\r\n` and `\r` become `\n`, and any other control character becomes a space, with
`sanitized=true` on the row when anything changed. `source` and `url` attributes lose control
characters (`url_sha256` hashes the original), and a ticker or tag holding one is dropped. The
`news.digest` row and raw custody keep the exact vendor text.

Ticker, tag and mention rows come from Tiingo's tagging, whose timing is undocumented. With
`tagging_basis=strict` they get the article's `known_at` only when the article was downloaded
within `tagging_fresh_seconds` of it, otherwise the download time. Even then a fresh article's
tags can be dated up to `tagging_fresh_seconds` (default 24 hours) before they were observed;
`tagging_fresh_seconds=0` dates every tag at download. A request filtered by `tickers` or
`tags` returns the articles Tiingo tags *now*, so its result is itself tagging: under `strict`
every row of a stale article from such a request (title, digest and description included) is
known at download, with basis `retrieved_filtered_stale_article`. So a historical backfill
cannot feed ticker-level backtests before its download date. A `sources`-only or firehose
request keeps each article's own `known_at` for its text. `trust_vendor` opts in to the
vendor's tags as original.

Every row also carries `custody`, which restates that decision and never changes a `known_at`:

| `custody` | Rows |
|---|---|
| `pit_clean` | every row of a fresh article, and the text rows of a stale article from an unfiltered request |
| `tag_backfill` | the ticker, tag and mention rows of a stale article |
| `filter_backfill` | every row of a stale article from a ticker- or tag-filtered request |
| `vendor_asserted` | every row under `tagging_basis=trust_vendor` |

A row stored before this attribute existed has none; re-ingesting the same value does not add it.
For gate evidence use a text-only corpus: `firehose: true`, no ticker or tag filter, and none of
the three tag fields.

Known limit: Tiingo appears to filter the window on `publishedDate`, so an article backfilled
later (old `publishedDate`, new `crawlDate`) is only found when its old window is requested
again. It can never leak: its `known_at` is at least its `crawlDate`.

### Linking articles to securities

`link(articles, aliases, decision_time)` is a pure function with no network and no model. It
matches whole words of dated aliases in `news.title` and `news.description` and returns
`{article_entity, security_entity, known_at, score, linker_version}` rows. An article or alias
known after `decision_time` is ignored, and a link is known at the later of the two. It never
reads Tiingo's tags. `linker_version` holds the code version and the lexicon's digest. The aliases
must themselves be point-in-time (lifecycle file names, or EDGAR filer names by filing date): a
vendor symbol history is known only at download. Run it inside the fold stage.

## `tiingo.eod`: `GET /tiingo/daily/<ticker>/prices`

Request: `{"tickers": [...], "groups": ["raw", "actions"], "include_meta": false}` plus the
ingest `window`. One call per ticker covers the whole window (no paging, no `resampleFreq`).
Tickers use dashes for share classes (`BRK-A`); a dot is refused. With `include_meta`, one more
call per ticker reads `/tiingo/daily/<ticker>`.

Rows: `(tiingo:<TICKER>, <field>, <date>T00:00:00Z, 1d)` for `open`, `high`, `low`, `close`,
`volume` (`raw`), `div_cash`, `split_factor` (`actions`, written for every bar so a later
removal is recorded) and `adj_*` (`adjusted`). JSON `null` writes no row. Meta rows
(`meta.name`, `meta.exchange_code`, `meta.start_date`, `meta.end_date`,
`meta.description_sha256`, dimension `meta`) are known at download.

`known_at` for a bar dated `D`, downloaded at `R` (New York wall-clock time with daylight
saving; Tiingo's docs say "EST"):

| `eod_availability` | bound |
|---|---|
| `next_day_0600_et` (default) | 06:00 New York on `D+1`: past corrections, evening updates and fund NAVs |
| `same_day_2000_et` | `D` 20:00 New York: exchange-traded US equities and ETFs only |
| `same_day_1730_et` | `D` 17:30 New York: first availability; values may still change |

`known_at = bound`, whatever `R` is. A bar downloaded before its bound (`R < bound`) is not yet
available and is not stored: it is dropped (or halts with `unfinished_bars=refuse`), and the
next run after the bound stores it. So under the default an evening download of day `D` stores
that bar only from a run after 06:00 New York on `D+1`. Because every run gives a bar the same
`known_at`, a value the vendor changes later is a revision in place, re-stamped to when it was
found and reported (`source_revised_history_in_place`), never backdated. Only
`same_day_1730_et` can store a bar before `D` 20:00 New York, and it then carries
`provisional=true`. Adjusted values are rewritten by every later split or dividend, so
they are known only at `R`; the `adjusted` group is off by default (raw plus actions rebuild any
adjustment as of any date). Backfill assumption: a first download of old bars stamps them with
the policy time of their own day, but the values are the vendor's current ones.

Every bar is checked (date at midnight, ascending, inside the window; prices finite and
positive; `low <= open, close <= high`; `volume >= 0`; `splitFactor > 0`; `divCash >= 0`; the
`adj*` values only when `adjusted` is requested). Any failure halts the ingest with no rows, unless
`bad_rows=skip_and_flag`. An
error object instead of a list halts too. Fetching is all or nothing: one failing ticker (for
example HTTP 404 for an unknown symbol) halts a multi-ticker run, and the other tickers'
rows are not stored; what was already downloaded stays in raw custody. Retry without that ticker.

## Usage limits

Tiingo limits usage per hour, per day and by monthly bandwidth and unique symbols (the Starter
plan allows 50 requests an hour and 500 unique symbols a month). HTTP 429 halts the run; it is
retried once only when a numeric `Retry-After` of at most 60 s is given, and that retry shares
the `max_retries` allowance with 5xx retries. `max_requests_per_run` bounds each ingest,
retries included. Before the first request the connector refuses a run whose minimum request
count (EOD: tickers, doubled with `include_meta`; news: ticker batches times window chunks)
exceeds the budget. For news the budget must also cover one confirmation per chunk (unless
`confirm_short_pages=false`) and retries for one request in ten, so with the defaults 40 requests
cover 15 chunks: raise `max_requests_per_run` for more. It also refuses a run whose payload reference would pass the kit's 2048-character limit, so no
request is spent on a run that must halt. The connector cannot count across runs.

## Licence notes

The default label `tiingo-internal-use` is a licensed label: core treats the rows as licensed
data for placement and compute admission.

* Individual (Basic and Power) accounts: internal and personal use only, no redistribution in
  any form.
* Commercial accounts: internal commercial use, no redistribution.
* Redistribution (a presentation, a site, an app, or derived output that reproduces the data)
  needs a separate licence from Tiingo.
* Software that asks each user for their own token and distributes no Tiingo data needs no
  licence. This package is that.
* News: standard plans serve about three months of queryable history (`max_window_days=93`).
* Never commit a real Tiingo response, cut or custody blob. The repository's fixtures are
  synthetic.

## Tests

`tests/test_connector_tiingo.py` mocks the network (`httpx.MockTransport`); nothing calls the
live API in tests. Assumptions about undocumented vendor behaviour (news paging parameters,
the EOD date format, the token format) fail closed and should be checked before a first live
run.

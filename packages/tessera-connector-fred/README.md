# tessera-connector-fred

FRED/ALFRED series observations with every vintage, for the Tessera research connector kit
(ADR 0199). Each ALFRED vintage (`realtime_start`) becomes a release of the dated row,
so an as-of cut shows the value that was published at that time, not today's revision.

* `known_at` is the end of the vintage's US Central (St. Louis) day: the next
  `America/Chicago` midnight, in UTC, or the download time if that is earlier. FRED
  publishes most releases during the day; the day's end bounds every one of them, and
  Chicago's midnight is never earlier than New York's, so the bound is safe whichever of the
  two zones FRED uses. (Connector version 2; version 1 used the New York midnight, one hour
  earlier.)
* `realtime_end` is never stored: it says when a value was superseded, which is later
  knowledge.
* ALFRED refuses a query spanning more than 2,000 vintage dates. With `vintages: true` the
  connector first reads `fred/series/vintagedates` and, for a longer history, requests the
  observations in real-time windows of at most 1,900 vintage dates; each window's response
  is its own payload. Consecutive windows share one boundary vintage date; rows dated at a
  later window's first real-time day are dropped from that window (ALFRED clips earlier
  vintages to the requested start, and the previous window holds them with their true
  dates). An HTTP 400 on a split window names the vintage limit; otherwise it names the
  series id and the API key.
* A vintage dated at the real-time origin (`1776-07-04`) or after the download date is
  implausible and halts the ingest; nothing from it is written.
* A page whose `count` is missing or is not a whole number of at least zero halts the ingest:
  without it a first page could pass for the whole series.
* A request is tried three times on a transport error or HTTP 429, 500, 502, 503 or 504, with
  backoff and a numeric `Retry-After` up to 60 s.
* The FRED API key is a secret named `api_key`. The operator maps it in
  `research-data.json` (`"secrets": {"api_key": "credential-ref:fred"}`); it is sent only as
  a query parameter to the API, never stored in a payload reference, a log, an error or a
  report. Agents never see it. While a request runs, `httpx`/`httpcore` log records are
  redacted, so the request line httpx logs never shows the key.
* Licence: FRED's terms let you use most series, but some are copyrighted by their source.
  The label is `fred-terms-per-series`; check each series' notes before you use it outside
  research, and do not ingest a series whose notes say it is copyrighted without permission.

Tests mock the network (`httpx.MockTransport`); nothing here calls the live API in tests.

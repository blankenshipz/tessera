# tessera-connector-fred

FRED/ALFRED series observations with every vintage, for the Tessera research connector kit
(ADR 0199). Each ALFRED vintage (`realtime_start`) becomes a release of the dated row,
so an as-of cut shows the value that was published at that time, not today's revision.

* `known_at` is the end of the vintage's New York day (the next New York midnight, in UTC),
  or the download time if that is earlier. FRED publishes most releases during the day; the
  day's end bounds every one of them.
* `realtime_end` is never stored: it says when a value was superseded, which is later
  knowledge.
* The FRED API key is a secret named `api_key`. The operator maps it in
  `research-data.json` (`"secrets": {"api_key": "credential-ref:fred"}`); it is sent only as
  a query parameter to the API, never stored in a payload reference, a log, an error or a
  report. Agents never see it.
* Licence: FRED's terms let you use most series, but some are copyrighted by their source.
  The label is `fred-terms-per-series`; check each series' notes before you use it outside
  research, and do not ingest a series whose notes say it is copyrighted without permission.

Tests mock the network (`httpx.MockTransport`); nothing here calls the live API in tests.

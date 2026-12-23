# tessera-connector-edgar

An optional [Tessera](https://github.com/blankenshipz/tessera) research connector for SEC
EDGAR XBRL company facts (`https://data.sec.gov/api/xbrl/companyfacts/CIK##########.json`).
EDGAR data is public US government data. This package ships no data and needs no API key.

```sh
pip install tessera-control ./packages/tessera-connector-edgar
```

```python
from tessera_control.connector_kit import RawCustody, ingest
from tessera_control.dated_rows import DatedRowLog, write_cut
from tessera_connector_edgar import EdgarCompanyFactsConnector

edgar = EdgarCompanyFactsConnector(user_agent="Your Name you@example.com")
log = DatedRowLog("state/edgar/rows.jsonl")
report = ingest(edgar, {"ciks": [320193]}, log=log, custody=RawCustody("state/edgar/raw"))
write_cut(
    log, "cuts/2024-06-28", as_of="2024-06-28T20:00:00Z", sources=[edgar.provenance().cut_source()]
)
```

**SEC fair access.** The SEC requires a User-Agent that names you and gives a contact email,
and at most 10 requests per second. The connector refuses a User-Agent without an email and
spaces requests at least 0.1 s apart (0.12 s by default), shared by every connector in the
process that calls a `sec.gov` host. Transport errors and HTTP 408, 429 and 5xx (500, 502, 503,
504) are retried a few times with backoff; a 403 is not. See
<https://www.sec.gov/os/accessing-edgar-data>.

**Point in time.** Each fact becomes one dated row keyed by
`(sec-cik:##########, taxonomy/Concept/unit, period end, start=period start)`. Its `known_at`
is the start of the day after the filing date in New York time (a conservative bound, since
company facts carry only the filing date), or the download time when that is earlier. A later
filing that restates a value appends a new release; the earlier one is closed, not replaced.
The `accn`, `form`, `fy` and `fp` of the filing are kept as row attributes. The company-facts
`frame` tag is **not** kept (connector version 2): SEC assigns a frame to the one fact per
period that was filed last, so on an early row it would carry knowledge from a later filing.
A company-facts file for another CIK than the one requested halts the run. A period end more than
366 days after its filing date (a mistyped year) is kept as filed, with
`end_after_filed_implausible=true`.

**Failures.** A request is tried three times on a transport error or HTTP 429, 500, 502, 503 or
504, with backoff and a numeric `Retry-After` up to 60 s. HTTP 404 for one CIK means the SEC has
no company-facts file for it: the CIK is listed in the report's `skipped` and the run goes on.
When two filings of one day give a fact different values, the higher accession number (compared
as text) is the value and the report says `source_values_conflict_at_one_time`.

**Filing lists.** `EdgarSubmissionsConnector` (`edgar.submissions`, version 3) writes one
`edgar.filing` row per filing and keeps `acceptanceDateTime` and `reportDate` as the row
attributes `acceptance_datetime` and `report_date`. Operator settings choose the `known_at`:

| `known_at_policy` | `known_at` |
|---|---|
| `filing_day_end` (default) | next New York midnight after the filing date; later only when the acceptance falls after that day |
| `acceptance` | the acceptance read as New York wall-clock time **and** as UTC, the later of the two (and the later reading of an ambiguous DST hour), plus `acceptance_lag_seconds` (default 60, 0-86400); never before the start of the New York filing day; a missing or unparseable acceptance, or one more than five days before the filing day, falls back to the day-end rule |

Both are capped at the download time and recorded in `public_config`. A policy applies to
rows as they are first written: switching an existing log to another policy does not restamp
its rows (a filing whose `known_at` becomes earlier gets a second release at that time beside
the first; one whose `known_at` becomes later is unchanged), so start a fresh log for it. Older submission pages
are never dropped silently: a CIK listing more older pages than the request's
`max_older_pages` (default 20, at most 200) halts the run before any older page is read, and
each main file yields an `edgar.filing_pages` row `{"expected": N, "read": M}` known at
download.

`primary_document` keeps the filing's document name with any extension and its path
(`xslF345X05/primary_doc.xml`), up to 256 characters. A name that cannot be an Archives path
(`..`, an empty segment, other characters, too long) is not stored: the row has
`primary_document_dropped=true` and `primary_document_sha256` instead. An attribute that had to be
cut has `<name>_truncated=true`. Rows of version 2 have neither; a changed attribute alone does
not rewrite a stored row, so start a fresh log to get them for old filings. `iter_filings` gives
the name as `primary_document`; its `document` is still only a single `.htm`, `.html` or `.txt`
name, for readers that download it.

The licence label `us-gov-public` is declared vocabulary only. It is recorded in provenance and
cut manifests; it is never applied as a snapshot licence label or used for provider gating.

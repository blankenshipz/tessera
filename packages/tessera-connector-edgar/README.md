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
spaces requests at least 0.1 s apart (0.12 s by default). See
<https://www.sec.gov/os/accessing-edgar-data>.

**Point in time.** Each fact becomes one dated row keyed by
`(sec-cik:##########, taxonomy/Concept/unit, period end, start=period start)`. Its `known_at`
is the start of the day after the filing date in New York time (a conservative bound, since
company facts carry only the filing date), or the download time when that is earlier. A later
filing that restates a value appends a new release; the earlier one is closed, not replaced.
The `accn`, `form`, `fy`, `fp` and `frame` of the filing are kept as row attributes.

The licence label `us-gov-public` is declared vocabulary only. It is recorded in provenance and
cut manifests; it is never applied as a snapshot licence label or used for provider gating.

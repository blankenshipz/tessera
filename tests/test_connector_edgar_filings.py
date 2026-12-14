"""Public EDGAR submissions reader (change 5). Network mocked; fixtures synthetic."""

from __future__ import annotations

import json
import sys
from pathlib import Path

import httpx
import pytest

EDGAR_SRC = Path(__file__).resolve().parents[1] / "packages" / "tessera-connector-edgar" / "src"
if str(EDGAR_SRC) not in sys.path:
    sys.path.insert(0, str(EDGAR_SRC))

import tessera_connector_edgar  # noqa: E402
from tessera_connector_edgar import (  # noqa: E402
    EdgarCompanyFactsConnector,
    EdgarSubmissionsConnector,
    filing_known_at,
)
from tessera_connector_edgar.filings import (  # noqa: E402
    MAX_PAGES_PER_CIK,
    SubmissionsReader,
    filing_items,
    iter_filings,
    load_json,
    parse_cik,
)

from tessera_control.connector_kit import (  # noqa: E402
    ConnectorError,
    RawCustody,
    RawPayload,
    ingest,
    provenance_of,
)
from tessera_control.dated_rows import DatedRowLog  # noqa: E402

UA = "Example Research admin@example.com"
BASE = "https://data.sec.gov/submissions"


def _table(rows):
    """Column-oriented filings table from (accession, filed, form, items, document) rows."""
    return {
        "accessionNumber": [r[0] for r in rows],
        "filingDate": [r[1] for r in rows],
        "form": [r[2] for r in rows],
        "items": [r[3] for r in rows],
        "primaryDocument": [r[4] for r in rows],
    }


RECENT = [
    ("0000000100-24-000001", "2024-05-02", "8-K", "2.02,9.01", "a8k.htm"),
    ("0000000100-24-000002", "2024-04-01", "8-K", "7.01", "b8k.htm"),
    ("0000000100-24-000003", "2024-03-01", "10-K", "", "annual.htm"),
]
OLDER = [("0000000100-20-000004", "2020-01-10", "8-K", "1.01,5.02", "c8k.htm")]


def _main(cik=100, *, older=True):
    files = [{"name": f"CIK{cik:010d}-submissions-001.json"}] if older else []
    return {
        "cik": str(cik),
        "name": "Example Synthetic Co",
        "filings": {"recent": _table(RECENT), "files": files},
    }


class Clock:
    def __call__(self):
        return "2043-03-20T12:00:00Z"


class Server:
    def __init__(self, bodies):
        self.bodies = bodies
        self.requests: list[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        body = self.bodies.get(str(request.url))
        if body is None:
            return httpx.Response(404)
        return httpx.Response(200, content=json.dumps(body).encode())


def _connector(bodies):
    server = Server(bodies)
    client = httpx.Client(transport=httpx.MockTransport(server))
    connector = EdgarSubmissionsConnector(
        user_agent=UA, client=client, sleep=lambda _: None, monotonic=lambda: 0.0
    )
    return connector, server


def _bodies(cik=100):
    return {
        f"{BASE}/CIK{cik:010d}.json": _main(cik),
        f"{BASE}/CIK{cik:010d}-submissions-001.json": _table(OLDER),
    }


def _ingest(tmp_path, connector, request):
    log = DatedRowLog(tmp_path / "l.jsonl")
    report = ingest(connector, request, log=log, custody=RawCustody(tmp_path / "r"), clock=Clock())
    return report, log


def test_every_filing_and_every_8k_item_becomes_a_public_row(tmp_path):
    connector, server = _connector(_bodies())
    report, log = _ingest(tmp_path, connector, {"ciks": [100]})
    assert report.status == "appended", report.error
    assert [str(r.url) for r in server.requests] == [
        f"{BASE}/CIK0000000100.json",
        f"{BASE}/CIK0000000100-submissions-001.json",
    ]
    rows = {r.dimension: r for r in log.rows()}
    assert set(rows) == {r[0] for r in RECENT + OLDER}
    assert {r.field for r in rows.values()} == {"edgar.filing"}
    assert {r.entity for r in rows.values()} == {"sec-cik:0000000100"}
    first = rows["0000000100-24-000001"]
    assert first.value == "8-K" and first.event_time == "2024-05-02T00:00:00Z"
    # Items the security master's ending filter drops (2.02, 7.01, 5.02) are all kept.
    assert dict(first.attributes)["items"] == "2.02,9.01"
    assert dict(rows["0000000100-24-000002"].attributes)["items"] == "7.01"
    assert dict(rows["0000000100-20-000004"].attributes)["items"] == "1.01,5.02"
    assert "items" not in dict(rows["0000000100-24-000003"].attributes)
    # known_at: the next New York midnight after the filing date (EDT here).
    assert first.known_at == "2024-05-03T04:00:00Z"
    assert first.known_at == filing_known_at("2024-05-02", "2043-03-20T12:00:00Z")
    # The contact email never reaches provenance; the label is the public one.
    provenance = provenance_of(connector)
    assert provenance.licence_label == "us-gov-public"
    assert provenance.connector_id == "edgar.submissions"
    assert "example.com" not in json.dumps(provenance.to_json())


def test_a_download_on_the_filing_day_is_known_from_the_download_time():
    connector, _ = _connector({})
    page = _table([("0000000100-26-000001", "2043-03-20", "8-K", "8.01", "d.htm")])
    payload = RawPayload(
        f"{BASE}/CIK0000000100-submissions-001.json",
        json.dumps(page).encode(),
        "2043-03-20T15:00:00Z",
        "application/json",
    )
    (row,) = connector.normalize(payload)
    assert row.source_known_at == "2043-03-20T15:00:00Z"


def test_a_form_list_narrows_the_rows_and_older_pages_can_be_skipped(tmp_path):
    connector, server = _connector(_bodies())
    report, log = _ingest(
        tmp_path, connector, {"ciks": [100], "forms": ["8-K"], "include_older_pages": False}
    )
    assert report.status == "appended", report.error
    assert len(server.requests) == 1
    assert sorted(r.dimension for r in log.rows()) == [
        "0000000100-24-000001",
        "0000000100-24-000002",
    ]


@pytest.mark.parametrize(
    "request_body",
    [
        {"ciks": []},
        {"ciks": list(range(1, 202))},
        {"ciks": [100], "forms": []},
        {"ciks": [100], "forms": ["8-K,10-K"]},
        {"ciks": [100], "documents": True},
    ],
)
def test_invalid_requests_are_refused_before_any_request(tmp_path, request_body):
    connector, server = _connector(_bodies())
    report, log = _ingest(tmp_path, connector, request_body)
    assert report.status == "halted"
    assert server.requests == [] and len(log) == 0


def test_ragged_tables_and_bad_accessions_halt_with_no_rows(tmp_path):
    ragged = _main(older=False)
    ragged["filings"]["recent"]["form"].append("10-Q")
    connector, _ = _connector({f"{BASE}/CIK0000000100.json": ragged})
    report, log = _ingest(tmp_path / "a", connector, {"ciks": [100]})
    assert report.status == "halted" and "ragged" in report.error and len(log) == 0

    bad = _main(older=False)
    bad["filings"]["recent"]["accessionNumber"][0] = "not-an-accession"
    connector, _ = _connector({f"{BASE}/CIK0000000100.json": bad})
    report, log = _ingest(tmp_path / "b", connector, {"ciks": [100]})
    assert report.status == "halted" and "bad accession" in report.error and len(log) == 0

    other = _main(older=False) | {"cik": "200"}
    connector, _ = _connector({f"{BASE}/CIK0000000100.json": other})
    report, _ = _ingest(tmp_path / "c", connector, {"ciks": [100]})
    assert report.status == "halted" and "another CIK" in report.error


def test_the_generic_helpers():
    assert filing_items(" 9.01,2.02 ,2.02,") == ("2.02", "9.01")
    assert filing_items(None) == ()
    assert parse_cik("CIK0000000100") == 100
    with pytest.raises(ConnectorError):
        parse_cik("0")
    with pytest.raises(ConnectorError, match="not a JSON object"):
        load_json(b"[]", "x")
    rows = list(iter_filings([_table(RECENT)], keep=lambda form, items: "7.01" in items))
    assert [r["accession"] for r in rows] == ["0000000100-24-000002"]
    # A row the filter drops is not validated (the security master relies on this).
    dropped = _table([("bad", "bad", "S-1", "", "")])
    assert list(iter_filings([dropped], keep=lambda form, items: False)) == []


def test_the_reader_caps_older_pages_per_cik():
    main = _main()
    main["filings"]["files"] = [
        {"name": f"CIK0000000100-submissions-{n:03d}.json"} for n in range(1, 30)
    ]
    urls: list[str] = []

    def get(url):
        urls.append(url)
        return json.dumps(main if url.endswith("CIK0000000100.json") else _table([])).encode()

    pages = list(SubmissionsReader("https://data.sec.gov/", get).pages(100))
    assert len(pages) == 1 + MAX_PAGES_PER_CIK == len(urls)

    main["filings"]["files"] = [{"name": "../escape.json"}]
    with pytest.raises(ConnectorError, match="page name"):
        list(SubmissionsReader("https://data.sec.gov", get).pages(100))


def test_the_public_names_stay_backward_compatible():
    assert {"EdgarCompanyFactsConnector", "filing_known_at"} <= set(tessera_connector_edgar.__all__)
    assert issubclass(EdgarSubmissionsConnector, EdgarCompanyFactsConnector)
    assert EdgarSubmissionsConnector.request_model.__name__ == "EdgarSubmissionsRequest"
    # The new module imports no Trading package (run also with TESSERA_TEST_ABSENT_PACKAGES).
    source = (EDGAR_SRC / "tessera_connector_edgar" / "filings.py").read_text()
    assert "tessera_trading" not in source

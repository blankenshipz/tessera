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
    acceptance_instant,
    filing_known_at,
    sic_major_group,
    sic_sector,
    submissions_sic,
)
from tessera_connector_edgar.filings import (  # noqa: E402
    MAX_OLDER_PAGES_LIMIT,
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


def _connector(bodies, **options):
    server = Server(bodies)
    client = httpx.Client(transport=httpx.MockTransport(server))
    connector = EdgarSubmissionsConnector(
        user_agent=UA, client=client, sleep=lambda _: None, monotonic=lambda: 0.0, **options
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
    assert {r.field for r in log.rows()} == {
        "edgar.filer_sic",
        "edgar.filing",
        "edgar.filing_pages",
    }
    rows = {r.dimension: r for r in log.rows() if r.field == "edgar.filing"}
    assert set(rows) == {r[0] for r in RECENT + OLDER}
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
    assert sorted(r.dimension for r in log.rows() if r.field == "edgar.filing") == [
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


def _many_pages(count):
    main = _main()
    main["filings"]["files"] = [
        {"name": f"CIK0000000100-submissions-{n:03d}.json"} for n in range(1, count + 1)
    ]
    bodies = {f"{BASE}/CIK0000000100.json": main}
    for n in range(1, count + 1):
        bodies[f"{BASE}/CIK0000000100-submissions-{n:03d}.json"] = _table(
            [(f"0000000100-{n % 100:02d}-{n:06d}", "2001-01-02", "8-K", "8.01", "p.htm")]
        )
    return main, bodies


def test_the_reader_never_drops_older_pages_silently():
    main, _ = _many_pages(MAX_PAGES_PER_CIK + 9)
    urls: list[str] = []

    def get(url):
        urls.append(url)
        return json.dumps(main if url.endswith("CIK0000000100.json") else _table([])).encode()

    # More listed pages than allowed: halt before reading any older page.
    with pytest.raises(ConnectorError, match="lists 29 older submissions pages"):
        list(SubmissionsReader("https://data.sec.gov/", get).pages(100))
    assert urls == ["https://data.sec.gov/submissions/CIK0000000100.json"]

    # A larger explicit bound reads every page.
    urls.clear()
    reader = SubmissionsReader("https://data.sec.gov/", get)
    pages = list(reader.pages(100, max_older_pages=29))
    assert len(pages) == 30 == len(urls)
    assert (reader.older_pages_listed, reader.older_pages_read) == (29, 29)

    # Truncation only on the caller's explicit request (the security master records
    # pages_expected and so marks the span incomplete).
    urls.clear()
    reader = SubmissionsReader("https://data.sec.gov/", get)
    pages = list(reader.pages(100, truncate=True))
    assert len(pages) == 1 + MAX_PAGES_PER_CIK == len(urls)
    assert (reader.older_pages_listed, reader.older_pages_read) == (29, MAX_PAGES_PER_CIK)

    # Skipping older pages altogether is not a truncation.
    assert (
        len(
            list(
                SubmissionsReader("https://data.sec.gov", get).pages(100, include_older_pages=False)
            )
        )
        == 1
    )

    with pytest.raises(ConnectorError, match="max_older_pages"):
        list(SubmissionsReader("https://data.sec.gov", get).pages(100, max_older_pages=-1))
    with pytest.raises(ConnectorError, match="max_older_pages"):
        list(
            SubmissionsReader("https://data.sec.gov", get).pages(
                100, max_older_pages=MAX_OLDER_PAGES_LIMIT + 1
            )
        )

    main["filings"]["files"] = [{"name": "../escape.json"}]
    with pytest.raises(ConnectorError, match="page name"):
        list(SubmissionsReader("https://data.sec.gov", get).pages(100))


def test_more_than_twenty_older_pages_halt_the_connector_with_no_rows(tmp_path):
    _, bodies = _many_pages(21)
    connector, server = _connector(bodies)
    report, log = _ingest(tmp_path / "a", connector, {"ciks": [100]})
    assert report.status == "halted"
    assert "21 older submissions pages" in report.error and "max_older_pages" in report.error
    assert len(log) == 0
    assert len(server.requests) == 1  # no older page was fetched and then dropped

    # Asking for enough pages reads them all and says so.
    connector, server = _connector(bodies)
    report, log = _ingest(tmp_path / "b", connector, {"ciks": [100], "max_older_pages": 21})
    assert report.status == "appended", report.error
    assert len(server.requests) == 22
    pages = [r for r in log.rows() if r.field == "edgar.filing_pages"]
    assert [(p.value, p.known_at) for p in pages] == [
        ('{"expected":21,"read":21}', "2043-03-20T12:00:00Z")
    ]
    filings = [r for r in log.rows() if r.field == "edgar.filing"]
    assert len(filings) == len(RECENT) + 21

    for bad in (-1, MAX_OLDER_PAGES_LIMIT + 1, True):
        connector, server = _connector(bodies)
        report, _ = _ingest(
            tmp_path / f"c{bad}", connector, {"ciks": [100], "max_older_pages": bad}
        )
        assert report.status == "halted" and server.requests == []


def test_the_filing_pages_row_is_known_at_download(tmp_path):
    connector, _ = _connector(_bodies())
    report, log = _ingest(tmp_path / "a", connector, {"ciks": [100]})
    assert report.status == "appended", report.error
    (pages,) = [r for r in log.rows() if r.field == "edgar.filing_pages"]
    assert pages.entity == "sec-cik:0000000100"
    assert json.loads(pages.value) == {"expected": 1, "read": 1}
    assert pages.known_at == "2043-03-20T12:00:00Z"

    connector, _ = _connector(_bodies())
    report, log = _ingest(
        tmp_path / "b", connector, {"ciks": [100], "forms": ["8-K"], "include_older_pages": False}
    )
    (pages,) = [r for r in log.rows() if r.field == "edgar.filing_pages"]
    assert json.loads(pages.value) == {"expected": 1, "read": 0}

    # A main-file payload stored before the count existed still normalizes, with no count row.
    legacy = RawPayload(
        f"{BASE}/CIK0000000100.json",
        json.dumps(_main()).encode(),
        "2043-03-20T12:00:00Z",
        "application/json",
    )
    rows = list(connector.normalize(legacy))
    assert {r.field for r in rows} == {"edgar.filer_sic", "edgar.filing"}


# -- the filer's SIC code ----------------------------------------------------------------


def _main_payload(document):
    return RawPayload(
        f"{BASE}/CIK0000000100.json",
        json.dumps(document).encode(),
        "2043-03-20T12:00:00Z",
        "application/json",
    )


def test_the_filer_sic_is_one_row_known_at_download(tmp_path):
    bodies = _bodies()
    bodies[f"{BASE}/CIK0000000100.json"] |= {
        "sic": "3571",
        "sicDescription": " Electronic Computers ",
    }
    connector, _ = _connector(bodies)
    # A form list narrows the filings, not the filer's own row; the older page adds none.
    report, log = _ingest(tmp_path, connector, {"ciks": [100], "forms": ["10-K"]})
    assert report.status == "appended", report.error
    (row,) = [r for r in log.rows() if r.field == "edgar.filer_sic"]
    assert (row.entity, row.value, row.dimension) == ("sec-cik:0000000100", "3571", "")
    assert (row.event_time, row.known_at) == ("2043-03-20T00:00:00Z", "2043-03-20T12:00:00Z")
    assert dict(row.attributes) == {
        "sic_description": "Electronic Computers",
        "source": "sec.edgar",
    }
    older = list(connector.normalize(_page_payload(_table(OLDER) | {"sic": "3571"})))
    assert {r.field for r in older} == {"edgar.filing"}


ABSENT = object()


@pytest.mark.parametrize(
    ("sic", "value", "dropped"),
    [
        ("3571", "3571", False),
        (3571, "3571", False),
        ("100", "0100", False),
        (100, "0100", False),
        (" 7372 ", "7372", False),
        (ABSENT, "", False),
        ("", "", False),
        (None, "", False),
        ("35710", "", True),
        ("35A1", "", True),
        ("-571", "", True),
        ("٣٥٧١", "", True),  # digits, but not ASCII
        (-1, "", True),
        (10000, "", True),
        (35.5, "", True),
        (True, "", True),
        (["3571"], "", True),
        ({"code": "3571"}, "", True),
    ],
)
def test_an_odd_sic_is_normalised_or_empty_and_never_breaks_the_filings(sic, value, dropped):
    document = _main(older=False)
    connector, _ = _connector({})
    before = list(connector.normalize(_main_payload(document)))
    if sic is not ABSENT:
        document["sic"] = sic
    assert submissions_sic(document) == (value, "")
    rows = list(connector.normalize(_main_payload(document)))
    (row,) = [r for r in rows if r.field == "edgar.filer_sic"]
    assert row.value == value
    assert ("sic_dropped" in dict(row.attributes)) is dropped
    filings = [r for r in rows if r.field == "edgar.filing"]
    assert len(filings) == len(RECENT)
    assert filings == [r for r in before if r.field == "edgar.filing"]


def test_the_sic_description_is_kept_as_written_within_the_attribute_limit():
    connector, _ = _connector({})
    for raw, text in ((None, ""), (7, ""), ("  ", ""), (" Services-Misc ", "Services-Misc")):
        assert submissions_sic({"sic": "7389", "sicDescription": raw}) == ("7389", text)
    long = _main(older=False) | {"sic": "7389", "sicDescription": "x" * 300}
    assert submissions_sic(long) == ("7389", "x" * 256)
    row = next(r for r in connector.normalize(_main_payload(long)) if r.field == "edgar.filer_sic")
    assert dict(row.attributes)["sic_description"] == "x" * 256
    assert dict(row.attributes)["sic_description_truncated"] == "true"


@pytest.mark.parametrize(
    ("sic", "sector", "group"),
    [
        ("0100", "agriculture_forestry_fishing", "01"),
        ("100", "agriculture_forestry_fishing", "01"),
        ("0999", "agriculture_forestry_fishing", "09"),
        ("1000", "mining", "10"),
        ("1499", "mining", "14"),
        ("1500", "construction", "15"),
        ("1799", "construction", "17"),
        ("2000", "manufacturing", "20"),
        (3571, "manufacturing", "35"),
        ("3999", "manufacturing", "39"),
        ("4000", "transportation_communications_utilities", "40"),
        ("4991", "transportation_communications_utilities", "49"),
        ("5000", "wholesale_trade", "50"),
        ("5199", "wholesale_trade", "51"),
        ("5200", "retail_trade", "52"),
        ("5990", "retail_trade", "59"),
        ("6021", "finance_insurance_real_estate", "60"),
        ("6799", "finance_insurance_real_estate", "67"),
        ("7000", "services", "70"),
        ("8999", "services", "89"),
        ("9100", "public_administration", "91"),
        ("9721", "public_administration", "97"),
        ("9995", "nonclassifiable", "99"),
        ("0000", "unmapped", "unmapped"),
        ("1800", "unmapped", "unmapped"),
        ("1999", "unmapped", "unmapped"),
        ("6800", "unmapped", "unmapped"),
        ("6999", "unmapped", "unmapped"),
        ("9000", "unmapped", "unmapped"),
        ("", "unmapped", "unmapped"),
        (None, "unmapped", "unmapped"),
        ("computers", "unmapped", "unmapped"),
    ],
)
def test_the_sector_mapping_is_fixed_and_explicit_about_gaps(sic, sector, group):
    assert (sic_sector(sic), sic_major_group(sic)) == (sector, group)
    assert (sic_sector(sic), sic_major_group(sic)) == (sector, group)


# -- acceptance timestamps (E-3 / E-4) ---------------------------------------------------


def _accepted_table(rows):
    """``_table`` plus acceptanceDateTime and reportDate columns."""
    table = _table([r[:5] for r in rows])
    table["acceptanceDateTime"] = [r[5] for r in rows]
    table["reportDate"] = [r[6] for r in rows]
    return table


def _page_payload(table, retrieved="2043-03-20T12:00:00Z"):
    return RawPayload(
        f"{BASE}/CIK0000000100-submissions-001.json",
        json.dumps(table).encode(),
        retrieved,
        "application/json",
    )


def test_acceptance_and_report_date_are_kept_without_changing_the_default_known_at():
    connector, _ = _connector({})
    table = _accepted_table(
        [
            (
                "0000000100-24-000001",
                "2024-05-02",
                "8-K",
                "2.02",
                "a.htm",
                "2024-05-02T07:00:00.000Z",
                "2024-05-01",
            ),
            ("0000000100-24-000002", "2024-05-03", "10-Q", "", "q.htm", "", ""),
        ]
    )
    first, second = connector.normalize(_page_payload(table))
    attributes = dict(first.attributes)
    assert attributes["acceptance_datetime"] == "2024-05-02T07:00:00.000Z"
    assert attributes["report_date"] == "2024-05-01"
    # Default policy: still the end of the New York filing day.
    assert first.source_known_at == "2024-05-03T04:00:00Z"
    assert "acceptance_datetime" not in dict(second.attributes)
    assert "report_date" not in dict(second.attributes)
    assert second.source_known_at == "2024-05-04T04:00:00Z"
    config = connector.public_config()
    assert config["known_at_policy"] == "filing_day_end"
    assert config["acceptance_lag_seconds"] == 60
    assert EdgarSubmissionsConnector.connector_version == "4"


def test_an_acceptance_after_the_filing_day_moves_the_default_bound_later():
    # A date adjustment: filingDate 2024-05-02 but accepted the next morning (E-4).
    late = "2024-05-03T09:30:00.000Z"
    assert filing_known_at("2024-05-02", "2043-01-01T00:00:00Z", acceptance=late) == (
        "2024-05-03T13:31:00Z"  # 09:30 New York (EDT) is 13:30Z, plus 60 s
    )
    # ... capped at the download.
    assert filing_known_at("2024-05-02", "2024-05-03T10:00:00Z", acceptance=late) == (
        "2024-05-03T10:00:00Z"
    )
    # An acceptance within the filing day leaves the default unchanged.
    assert filing_known_at(
        "2024-05-02", "2043-01-01T00:00:00Z", acceptance="2024-05-02T21:59:00.000Z"
    ) == ("2024-05-03T04:00:00Z")


def test_the_acceptance_policy_reads_the_later_of_new_york_and_utc():
    connector, _ = _connector({}, known_at_policy="acceptance", acceptance_lag_seconds=30)
    table = _accepted_table(
        [
            # Labelled Z, but the clock is Eastern: New York 07:00 EDT = 11:00Z is the later.
            (
                "0000000100-24-000001",
                "2024-05-02",
                "8-K",
                "8.01",
                "a.htm",
                "2024-05-02T07:00:00.000Z",
                "",
            ),
            # No zone suffix, winter: New York 16:05 EST = 21:05Z.
            (
                "0000000100-24-000002",
                "2024-01-10",
                "8-K",
                "8.01",
                "b.htm",
                "2024-01-10T16:05:12",
                "",
            ),
            # Missing and unparseable acceptances fall back to the day-end rule.
            ("0000000100-24-000003", "2024-05-02", "8-K", "8.01", "c.htm", "", ""),
            ("0000000100-24-000004", "2024-05-02", "8-K", "8.01", "d.htm", "yesterday", ""),
            # Accepted after hours, disseminated on the next filing day: never before it.
            (
                "0000000100-24-000005",
                "2024-05-03",
                "8-K",
                "8.01",
                "e.htm",
                "2024-05-02T18:00:00.000Z",
                "",
            ),
        ]
    )
    rows = {r.dimension: r.source_known_at for r in connector.normalize(_page_payload(table))}
    assert rows == {
        "0000000100-24-000001": "2024-05-02T11:00:30Z",
        "0000000100-24-000002": "2024-01-10T21:05:42Z",
        "0000000100-24-000003": "2024-05-03T04:00:00Z",
        "0000000100-24-000004": "2024-05-03T04:00:00Z",
        "0000000100-24-000005": "2024-05-03T04:00:00Z",
    }
    # Capped at the download time.
    (row, *_) = connector.normalize(_page_payload(table, retrieved="2024-05-02T09:00:00Z"))
    assert row.source_known_at == "2024-05-02T09:00:00Z"
    assert connector.public_config()["known_at_policy"] == "acceptance"


def test_acceptance_instant_and_policy_settings_are_validated():
    # UTC reading later than New York's never happens in practice, but the rule is symmetric:
    # both readings are computed and the later wins.
    instant = acceptance_instant("2024-05-02T07:00:00.000Z")
    assert instant is not None and instant.isoformat() == "2024-05-02T11:00:00+00:00"
    assert acceptance_instant("2024-05-02T07:00:00.000Z", 60).isoformat() == (
        "2024-05-02T11:01:00+00:00"
    )
    # DST: 2024-11-03 01:30 is ambiguous in New York (EDT 05:30Z or EST 06:30Z): the later.
    assert acceptance_instant("2024-11-03T01:30:00") >= acceptance_instant("2024-11-03T01:30:00Z")
    assert acceptance_instant("2024-11-03T01:30:00").isoformat() == "2024-11-03T06:30:00+00:00"
    # The spring gap (02:30 does not exist) also takes the later reading.
    assert acceptance_instant("2024-03-10T02:30:00").isoformat() == "2024-03-10T07:30:00+00:00"
    for bad in (None, "", "2024-13-40T00:00:00Z", "2024-05-02", "2024-05-02T07:00:00+05:00", 7):
        assert acceptance_instant(bad) is None
    with pytest.raises(ConnectorError, match="known_at_policy"):
        EdgarSubmissionsConnector(user_agent=UA, known_at_policy="acceptance_time")
    for lag in (-1, 86401, True, "60"):
        with pytest.raises(ConnectorError, match="acceptance_lag_seconds"):
            EdgarSubmissionsConnector(user_agent=UA, acceptance_lag_seconds=lag)
    with pytest.raises(ConnectorError, match="known_at_policy"):
        filing_known_at("2024-05-02", "2043-01-01T00:00:00Z", policy="other")
    configured = EdgarSubmissionsConnector.from_operator(
        {"user_agent": UA, "known_at_policy": "acceptance", "acceptance_lag_seconds": 5}, {}
    )
    assert (configured.known_at_policy, configured.acceptance_lag_seconds) == ("acceptance", 5.0)
    # The policy is part of the connector's provenance digest.
    default = provenance_of(EdgarSubmissionsConnector(user_agent=UA))
    assert provenance_of(configured).config_digest != default.config_digest


def test_an_implausibly_early_acceptance_falls_back_to_the_day_end_rule():
    now = "2043-01-01T00:00:00Z"
    day_end = "2024-05-04T04:00:00Z"
    for acceptance in ("1990-01-01T00:00:00.000Z", "2024-04-20T10:00:00.000Z"):
        assert filing_known_at("2024-05-03", now, acceptance=acceptance, policy="acceptance") == (
            day_end
        )
    # A plausible after-hours acceptance (the evening before) still opens the filing day.
    assert filing_known_at(
        "2024-05-03", now, acceptance="2024-05-02T18:00:00.000Z", policy="acceptance"
    ) == ("2024-05-03T04:00:00Z")
    # Within the five-day lead the acceptance (never before the filing day's start) holds.
    assert filing_known_at(
        "2024-05-03", now, acceptance="2024-04-29T10:00:00.000Z", policy="acceptance"
    ) == ("2024-05-03T04:00:00Z")
    assert filing_known_at(
        "2024-05-03", now, acceptance="2024-05-03T07:00:00.000Z", policy="acceptance"
    ) == ("2024-05-03T11:01:00Z")


def test_a_ragged_acceptance_column_halts():
    connector, _ = _connector({})
    table = _accepted_table(
        [("0000000100-24-000001", "2024-05-02", "8-K", "8.01", "a.htm", "", "")]
    )
    table["acceptanceDateTime"].append("2024-05-02T07:00:00.000Z")
    with pytest.raises(ConnectorError, match="ragged"):
        list(connector.normalize(_page_payload(table)))


LONGEST_DOCUMENT = "a" * 250 + ".html"  # 255 characters: one path segment


@pytest.mark.parametrize(
    ("document", "kept", "primary_kept"),
    [
        (LONGEST_DOCUMENT, True, True),
        ("a" + LONGEST_DOCUMENT, False, True),  # 256: too long for a web page, kept as primary
        ("aa" + LONGEST_DOCUMENT, False, False),  # 257
        ("../x.htm", False, False),
        ("a/b.htm", False, True),
        ("xslF345X05/primary_doc.xml", False, True),
        (".hidden.htm", False, False),
        ("x.htm\n", False, False),
        ("x.pdf", False, True),
    ],
)
def test_a_document_name_is_kept_whole_or_read_as_empty(document, kept, primary_kept):
    table = _table([("0000000100-24-000001", "2024-05-02", "8-K", "2.02", document)])
    (filing,) = iter_filings([table])
    assert filing["document"] == (document if kept else "")
    connector, _server = _connector({})
    (row,) = [o for o in connector.normalize(_page_payload(table)) if o.field == "edgar.filing"]
    # never truncated, and the filing's row is emitted either way
    attributes = dict(row.attributes)
    assert attributes.get("primary_document") == (document if primary_kept else None)
    if document and not primary_kept:
        assert attributes["primary_document_dropped"] == "true"


def test_the_public_names_stay_backward_compatible():
    assert {"EdgarCompanyFactsConnector", "filing_known_at"} <= set(tessera_connector_edgar.__all__)
    assert issubclass(EdgarSubmissionsConnector, EdgarCompanyFactsConnector)
    assert EdgarSubmissionsConnector.request_model.__name__ == "EdgarSubmissionsRequest"
    # The new module imports no Trading package (run also with TESSERA_TEST_ABSENT_PACKAGES).
    source = (EDGAR_SRC / "tessera_connector_edgar" / "filings.py").read_text()
    assert "tessera_trading" not in source

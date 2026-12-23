"""SEC EDGAR company-facts connector (ADR 0199). Network mocked; fixtures synthetic."""

from __future__ import annotations

import json
import re
import sys
from pathlib import Path

import httpx
import pytest

EDGAR_SRC = Path(__file__).resolve().parents[1] / "packages" / "tessera-connector-edgar" / "src"
if str(EDGAR_SRC) not in sys.path:
    sys.path.insert(0, str(EDGAR_SRC))

from tessera_connector_edgar import (  # noqa: E402
    MAX_CONCEPT_CHARS,
    EdgarCompanyFactsConnector,
    filing_known_at,
)

from tessera_control.connector_kit import ConnectorError, RawCustody, ingest  # noqa: E402
from tessera_control.dated_rows import DatedRowLog, write_cut  # noqa: E402

UA = "Example Research admin@example.com"


def _facts(revenue_rows):
    # A synthetic company; the numbers are made up.
    return {
        "cik": 1234567,
        "entityName": "Example Synthetic Co",
        "facts": {
            "us-gaap": {
                "Revenues": {
                    "label": "Revenues",
                    "units": {"USD": revenue_rows},
                },
                "Assets": {
                    "units": {
                        "USD": [
                            {
                                "end": "2024-03-31",
                                "val": 900,
                                "accn": "0001234567-24-000010",
                                "fy": 2024,
                                "fp": "Q1",
                                "form": "10-Q",
                                "filed": "2024-05-02",
                            }
                        ]
                    }
                },
            }
        },
    }


ORIGINAL = {
    "start": "2024-01-01",
    "end": "2024-03-31",
    "val": 100,
    "accn": "0001234567-24-000010",
    "fy": 2024,
    "fp": "Q1",
    "form": "10-Q",
    "filed": "2024-05-02",
}
# As in SEC company facts, only the last-filed fact for a period carries the ``frame`` tag.
RESTATED = ORIGINAL | {
    "val": 95,
    "accn": "0001234567-24-000020",
    "form": "10-Q/A",
    "filed": "2024-08-15",
    "frame": "CY2024Q1",
}


class Clock:
    def __init__(self, value="2026-11-25T12:00:00Z"):
        self.value = value

    def __call__(self):
        return self.value


class Recorder:
    def __init__(self, body):
        self.body = body
        self.requests: list[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        body = self.body
        match = re.search(r"/companyfacts/CIK([0-9]{10})\.json$", request.url.path)
        if match and isinstance(body, dict) and "cik" in body:
            body = {**body, "cik": int(match.group(1))}
        return httpx.Response(200, content=json.dumps(body).encode())


def _connector(body, **options):
    recorder = Recorder(body)
    client = httpx.Client(transport=httpx.MockTransport(recorder))
    sleeps: list[float] = []
    connector = EdgarCompanyFactsConnector(
        user_agent=UA, client=client, sleep=sleeps.append, monotonic=lambda: 0.0, **options
    )
    return connector, recorder, sleeps


def test_fetch_sends_the_declared_user_agent_and_respects_the_rate_limit(tmp_path):
    connector, recorder, sleeps = _connector(_facts([ORIGINAL]))
    log, custody = DatedRowLog(tmp_path / "l.jsonl"), RawCustody(tmp_path / "raw")
    report = ingest(
        connector, {"ciks": [1234567, "CIK0000000042"]}, log=log, custody=custody, clock=Clock()
    )
    assert report.status == "appended"
    urls = [str(r.url) for r in recorder.requests]
    assert urls == [
        "https://data.sec.gov/api/xbrl/companyfacts/CIK0001234567.json",
        "https://data.sec.gov/api/xbrl/companyfacts/CIK0000000042.json",
    ]
    assert {r.headers["user-agent"] for r in recorder.requests} == {UA}
    # The second request waited out the minimum spacing (monotonic is frozen at 0 here).
    assert sleeps == [pytest.approx(0.12)]
    # The contact email in the User-Agent never reaches provenance.
    assert "example.com" not in json.dumps(custody.ingests()[-1])


def test_fair_access_settings_are_enforced():
    with pytest.raises(ConnectorError, match="contact email"):
        EdgarCompanyFactsConnector(user_agent="anonymous-bot")
    with pytest.raises(ConnectorError, match="10 requests per second"):
        EdgarCompanyFactsConnector(user_agent=UA, min_interval_seconds=0.05)
    with pytest.raises(ConnectorError, match="https"):
        EdgarCompanyFactsConnector(user_agent=UA, base_url="http://data.sec.gov")


def test_facts_become_dated_rows_known_from_the_end_of_the_filing_day(tmp_path):
    connector, _, _ = _connector(_facts([ORIGINAL]))
    log = DatedRowLog(tmp_path / "l.jsonl")
    ingest(
        connector, {"ciks": [1234567]}, log=log, custody=RawCustody(tmp_path / "r"), clock=Clock()
    )
    rows = {r.field: r for r in log.rows()}
    revenue = rows["us-gaap/Revenues/USD"]
    assert revenue.entity == "sec-cik:0001234567"
    assert revenue.event_time == "2024-03-31T00:00:00Z"
    assert revenue.dimension == "start=2024-01-01"
    # 2024-05-02 in New York ends at 04:00Z on 2024-05-03 (EDT).
    assert revenue.known_at == "2024-05-03T04:00:00Z"
    assert dict(revenue.attributes)["form"] == "10-Q"
    assert rows["us-gaap/Assets/USD"].dimension == ""
    assert filing_known_at("2024-01-10", "2026-01-01T00:00:00Z") == "2024-01-11T05:00:00Z"
    # A filing downloaded the same day is known from its download time.
    assert filing_known_at("2026-11-25", "2026-11-25T15:00:00Z") == "2026-11-25T15:00:00Z"


def test_a_restatement_appends_a_release_and_as_of_sees_each_vintage(tmp_path):
    connector, _, _ = _connector(_facts([ORIGINAL, RESTATED]))
    log = DatedRowLog(tmp_path / "l.jsonl")
    ingest(
        connector, {"ciks": [1234567]}, log=log, custody=RawCustody(tmp_path / "r"), clock=Clock()
    )
    key = ("sec-cik:0001234567", "us-gaap/Revenues/USD", "2024-03-31T00:00:00Z", "start=2024-01-01")
    releases = log.releases(key)
    assert [(r.release, r.value) for r in releases] == [(1, 100), (2, 95)]

    def revenue(at):
        views = log.as_of(at, fields=["us-gaap/Revenues/USD"])
        return [v.row.value for v in views]

    assert revenue("2024-05-03T03:59:59Z") == []
    assert revenue("2024-06-30T00:00:00Z") == [100]
    assert revenue("2024-08-16T04:00:00Z") == [95]
    manifest = write_cut(
        log,
        tmp_path / "cut",
        as_of="2024-06-30T00:00:00Z",
        sources=[connector.provenance().cut_source()],
    )
    assert manifest["sources"] == [
        {
            "connector_id": "sec.edgar.companyfacts",
            "known_at_basis": "source",
            "licence_label": "us-gov-public",
        }
    ]


def test_the_frame_tag_never_reaches_a_historical_row(tmp_path):
    # SEC gives ``frame`` to the fact filed last for a period; on the original 2024-05 row it
    # would leak the August restatement. No row carries it, whatever the fact says.
    connector, _, _ = _connector(_facts([ORIGINAL, RESTATED]))
    log = DatedRowLog(tmp_path / "l.jsonl")
    ingest(
        connector, {"ciks": [1234567]}, log=log, custody=RawCustody(tmp_path / "r"), clock=Clock()
    )
    rows = list(log.rows())
    assert rows
    assert all("frame" not in dict(row.attributes) for row in rows)
    assert "CY2024Q1" not in json.dumps([list(row.attributes) for row in rows])
    original = next(r for r in rows if r.value == 100)
    assert dict(original.attributes) == {
        "accn": "0001234567-24-000010",
        "form": "10-Q",
        "fp": "Q1",
        "fy": "2024",
    }
    # An earlier frame-tagged fixture (as SEC data could look on a single fact) is still clean.
    tagged, _, _ = _connector(_facts([ORIGINAL | {"frame": "CY2024Q1"}]))
    log2 = DatedRowLog(tmp_path / "l2.jsonl")
    ingest(
        tagged, {"ciks": [1234567]}, log=log2, custody=RawCustody(tmp_path / "r2"), clock=Clock()
    )
    assert all("frame" not in dict(row.attributes) for row in log2.rows())
    assert EdgarCompanyFactsConnector.connector_version == "2"


def test_http_refusals_and_bad_payloads_halt_with_no_rows(tmp_path):
    client = httpx.Client(transport=httpx.MockTransport(lambda r: httpx.Response(403)))
    connector = EdgarCompanyFactsConnector(user_agent=UA, client=client, sleep=lambda s: None)
    log = DatedRowLog(tmp_path / "l.jsonl")
    report = ingest(
        connector, {"ciks": [1]}, log=log, custody=RawCustody(tmp_path / "r"), clock=Clock()
    )
    assert report.status == "halted" and "fair access" in report.error
    bad, _, _ = _connector(
        {
            "cik": 1,
            "facts": {
                "us-gaap": {
                    "X": {
                        "units": {"USD": [{"end": "2024-13-99x", "val": 1, "filed": "2024-01-01"}]}
                    }
                }
            },
        }
    )
    report = ingest(bad, {"ciks": [1]}, log=log, custody=RawCustody(tmp_path / "r"), clock=Clock())
    assert report.status == "halted" and "bad period" in report.error
    assert len(log) == 0


# A real us-gaap concept name (167 characters); the facts under it here are made up.
LONG_CONCEPT = (
    "QualitativeAndQuantitativeInformationAssetsOrLiabilitiesForTransferorsContinuing"
    "InvolvementInSecuritizationOrAssetbackedFinancingArrangementPrincipalAmountsOutstanding"
)


def _ingest_names(tmp_path, *, taxonomy="us-gaap", concept="Revenues", unit="USD"):
    """Ingest one synthetic fact under the given names; return the report and row fields."""
    body = {"cik": 1234567, "facts": {taxonomy: {concept: {"units": {unit: [ORIGINAL]}}}}}
    connector, _, _ = _connector(body)
    log = DatedRowLog(tmp_path / "l.jsonl")
    report = ingest(
        connector, {"ciks": [1234567]}, log=log, custody=RawCustody(tmp_path / "r"), clock=Clock()
    )
    return report, [row.field for row in log.rows()]


def test_a_real_167_character_concept_name_is_accepted(tmp_path):
    assert len(LONG_CONCEPT) == 167
    report, fields = _ingest_names(tmp_path, concept=LONG_CONCEPT)
    assert report.status == "appended"
    assert fields == [f"us-gaap/{LONG_CONCEPT}/USD"]


def test_name_length_limits(tmp_path):
    assert MAX_CONCEPT_CHARS == 220
    longest = "C" * MAX_CONCEPT_CHARS
    report, fields = _ingest_names(tmp_path / "a", concept=longest)
    assert report.status == "appended" and fields == [f"us-gaap/{longest}/USD"]
    report, fields = _ingest_names(tmp_path / "b", concept=longest + "C")
    assert report.status == "halted" and "unexpected concept" in report.error
    assert fields == []
    # Taxonomy names keep their 128 limit.
    report, fields = _ingest_names(tmp_path / "c", taxonomy="t" * 128)
    assert report.status == "appended" and fields == ["t" * 128 + "/Revenues/USD"]
    report, fields = _ingest_names(tmp_path / "d", taxonomy="t" * 129)
    assert report.status == "halted" and "unexpected taxonomy" in report.error
    assert fields == []


@pytest.mark.parametrize("name", ["", "Net Sales", "Net/Sales", "Net\x01Sales", "Revenues\n"])
def test_invalid_names_halt_with_no_rows(tmp_path, name):
    report, fields = _ingest_names(tmp_path / "concept", concept=name)
    assert report.status == "halted" and "unexpected concept" in report.error
    assert fields == []
    report, fields = _ingest_names(tmp_path / "taxonomy", taxonomy=name)
    assert report.status == "halted" and "unexpected taxonomy" in report.error
    assert fields == []


def test_the_combined_field_is_held_to_the_dated_row_limit(tmp_path):
    unit = "u" * (256 - len(f"us-gaap/{LONG_CONCEPT}/"))
    report, fields = _ingest_names(tmp_path / "a", concept=LONG_CONCEPT, unit=unit)
    assert report.status == "appended"
    assert fields == [f"us-gaap/{LONG_CONCEPT}/{unit}"] and len(fields[0]) == 256
    report, fields = _ingest_names(tmp_path / "b", concept=LONG_CONCEPT, unit=unit + "u")
    assert report.status == "halted" and "longer than 256 characters" in report.error
    assert fields == []


@pytest.mark.parametrize("unit", ["USD/shares", "USD/PartnershipUnit", "pure", "per share é"])
def test_units_have_no_character_rule_beyond_the_dated_row_one(tmp_path, unit):
    report, fields = _ingest_names(tmp_path, unit=unit)
    assert report.status == "appended" and fields == [f"us-gaap/Revenues/{unit}"]


# An empty unit halts: a value with no unit cannot be interpreted, and the real documents
# checked name one even for ratios ("pure").
@pytest.mark.parametrize("unit", ["", "US\x00D", "USD\x7f", "USD\n"])
def test_an_empty_or_control_character_unit_halts_with_no_rows(tmp_path, unit):
    report, fields = _ingest_names(tmp_path, unit=unit)
    assert report.status == "halted" and "unexpected unit" in report.error
    assert fields == []


def test_the_package_is_separate_and_registers_its_public_connectors():
    import tomllib

    package = EDGAR_SRC.parent
    project = tomllib.loads((package / "pyproject.toml").read_text())
    points = project["project"]["entry-points"]["tessera.research_connectors"]
    assert points == {
        "edgar_companyfacts": "tessera_connector_edgar:EdgarCompanyFactsConnector",
        "edgar_submissions": "tessera_connector_edgar:EdgarSubmissionsConnector",
    }
    root = tomllib.loads((package.parents[1] / "pyproject.toml").read_text())
    # Core never depends on, or ships, the EDGAR connector.
    assert "tessera-connector-edgar" not in json.dumps(root["project"])
    assert not (package.parents[1] / "src" / "tessera_connector_edgar").exists()

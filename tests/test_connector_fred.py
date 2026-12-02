"""FRED/ALFRED connector (ADR 0199). Network mocked; series and numbers synthetic."""

from __future__ import annotations

import json
import sys
from pathlib import Path

import httpx
import pytest

FRED_SRC = Path(__file__).resolve().parents[1] / "packages" / "tessera-connector-fred" / "src"
if str(FRED_SRC) not in sys.path:
    sys.path.insert(0, str(FRED_SRC))

from tessera_connector_fred import (  # noqa: E402
    FredAlfredConnector,
    FredRequest,
    vintage_known_at,
)

from tessera_control.connector_kit import ConnectorError, RawCustody, ingest  # noqa: E402
from tessera_control.dated_rows import DatedRowLog  # noqa: E402

KEY = "0123456789abcdef0123456789abcdef"  # synthetic
WINDOW = {"start": "2024-01-01", "end": "2024-06-30"}
VINTAGES = [
    {
        "realtime_start": "2024-01-26",
        "realtime_end": "2024-02-28",
        "date": "2024-01-01",
        "value": "100.0",
    },
    {
        "realtime_start": "2024-02-29",
        "realtime_end": "9999-12-31",
        "date": "2024-01-01",
        "value": "101.5",
    },
    {
        "realtime_start": "2024-04-25",
        "realtime_end": "2024-05-29",
        "date": "2024-04-01",
        "value": ".",
    },
    {
        "realtime_start": "2024-05-30",
        "realtime_end": "9999-12-31",
        "date": "2024-04-01",
        "value": "103.0",
    },
]


class Clock:
    def __call__(self):
        return "2026-11-25T12:00:00Z"


class Pages:
    """Serves ``rows`` in pages of ``size`` by offset, like FRED, and records requests."""

    def __init__(self, rows, size=100_000):
        self.rows, self.size = rows, size
        self.requests: list[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        offset = int(request.url.params.get("offset", "0"))
        body = {
            "count": len(self.rows),
            "offset": offset,
            "observations": self.rows[offset : offset + self.size],
        }
        return httpx.Response(200, content=json.dumps(body).encode())


def _connector(handler, **options):
    sleeps: list[float] = []
    connector = FredAlfredConnector(
        api_key=KEY,
        client=httpx.Client(transport=httpx.MockTransport(handler)),
        sleep=sleeps.append,
        monotonic=lambda: 0.0,
        **options,
    )
    return connector, sleeps


def _ingest(connector, tmp_path, **request):
    log, custody = DatedRowLog(tmp_path / "l.jsonl"), RawCustody(tmp_path / "raw")
    body = {"series_ids": ["SYNTH01"], **request, "window": WINDOW}
    report = ingest(connector, body, log=log, custody=custody, clock=Clock(), redact=(KEY,))
    return report, log, custody


def _no_key_on_disk(root: Path):
    for path in root.rglob("*"):
        if path.is_file():
            assert KEY.encode() not in path.read_bytes(), path


def test_vintages_become_releases_and_as_of_sees_what_was_published(tmp_path):
    pages = Pages(VINTAGES)
    connector, _ = _connector(pages)
    report, log, _custody = _ingest(connector, tmp_path)
    assert report.status == "appended" and report.appended == 4
    params = pages.requests[0].url.params
    assert params["api_key"] == KEY and params["series_id"] == "SYNTH01"
    assert (params["realtime_start"], params["realtime_end"]) == ("1776-07-04", "9999-12-31")
    assert (params["observation_start"], params["observation_end"]) == ("2024-01-01", "2024-06-30")
    key = ("fred:SYNTH01", "value", "2024-01-01T00:00:00Z", "")
    releases = log.releases(key)
    assert [(r.release, r.value) for r in releases] == [(1, 100.0), (2, 101.5)]
    # 2024-01-26 in New York ends at 05:00Z on 2024-01-27 (EST).
    assert releases[0].known_at == "2024-01-27T05:00:00Z"
    assert dict(releases[0].attributes) == {"vintage": "2024-01-26"}

    def values(at):
        return {v.row.event_time[:10]: v.row.value for v in log.as_of(at)}

    assert values("2024-01-27T04:59:59Z") == {}
    assert values("2024-02-15T00:00:00Z") == {"2024-01-01": 100.0}
    assert values("2024-05-01T00:00:00Z") == {"2024-01-01": 101.5, "2024-04-01": None}
    assert values("2024-06-01T00:00:00Z") == {"2024-01-01": 101.5, "2024-04-01": 103.0}
    # realtime_end says when a value was superseded: later knowledge, never stored.
    assert "realtime_end" not in log.path.read_text() and "2024-02-28" not in log.path.read_text()
    assert vintage_known_at("2026-11-25", "2026-11-25T15:00:00Z") == "2026-11-25T15:00:00Z"


def test_the_api_key_never_reaches_custody_the_log_the_report_or_repr(tmp_path):
    connector, _ = _connector(Pages(VINTAGES))
    report, log, custody = _ingest(connector, tmp_path)
    references = [p["reference"] for p in report.to_json()["payloads"]]
    assert references and all("api_key" not in r and KEY not in r for r in references)
    assert KEY not in json.dumps(report.to_json()) and KEY not in json.dumps(custody.journal())
    assert KEY not in repr(connector) and KEY not in json.dumps(connector.public_config())
    _no_key_on_disk(tmp_path)


def test_errors_are_fixed_text_without_the_key(tmp_path):
    def refuse(request):
        return httpx.Response(400, text=f"Bad Request. api_key={KEY} is not registered.")

    report, log, _ = _ingest(_connector(refuse)[0], tmp_path / "a")
    assert report.status == "halted" and "check the series id" in report.error
    assert KEY not in report.error and list(log.rows()) == []

    def unreachable(request):
        raise httpx.ConnectError(f"cannot reach {request.url}", request=request)

    report, _, _ = _ingest(_connector(unreachable)[0], tmp_path / "b")
    assert report.error.endswith("FRED request failed: ConnectError") and KEY not in report.error

    def echo(request):
        body = {"count": 1, "observations": [VINTAGES[0] | {"note": KEY}]}
        return httpx.Response(200, content=json.dumps(body).encode())

    report, _, _ = _ingest(_connector(echo)[0], tmp_path / "c")
    assert report.status == "halted" and "echoed the API key" in report.error
    report, _, _ = _ingest(_connector(lambda r: httpx.Response(429))[0], tmp_path / "d")
    assert "rate limit" in report.error
    _no_key_on_disk(tmp_path)


def test_pages_follow_the_offset_and_requests_are_spaced(tmp_path):
    pages = Pages(VINTAGES, size=3)
    connector, sleeps = _connector(pages)
    report, log, _ = _ingest(connector, tmp_path, series_ids=["SYNTH01", "SYNTH02"])
    assert report.status == "appended" and len(list(log.rows())) == 8
    offsets = [(r.url.params["series_id"], r.url.params["offset"]) for r in pages.requests]
    assert offsets == [("SYNTH01", "0"), ("SYNTH01", "3"), ("SYNTH02", "0"), ("SYNTH02", "3")]
    assert sleeps == [pytest.approx(0.5)] * 3


def test_current_values_only_and_request_validation(tmp_path):
    pages = Pages(VINTAGES[1:2])
    report, _, _ = _ingest(_connector(pages)[0], tmp_path, vintages=False)
    assert report.status == "appended"
    assert "realtime_start" not in pages.requests[0].url.params
    with pytest.raises(ValueError):
        FredRequest.model_validate({"series_ids": ["SYNTH01"], "api_key": KEY})
    with pytest.raises(ValueError):
        FredRequest.model_validate({"series_ids": ["../x"]})
    report, _, _ = _ingest(_connector(pages)[0], tmp_path / "bad", series_ids=["bad id"])
    assert report.status == "halted" and report.error.endswith("the FRED request is invalid")


def test_operator_config_builds_it_and_the_key_is_checked():
    built = FredAlfredConnector.from_operator({}, {"api_key": KEY})
    assert built.public_config()["base_url"] == "https://api.stlouisfed.org"
    assert FredAlfredConnector.runnable() and FredAlfredConnector.secret_names == ("api_key",)
    with pytest.raises(ConnectorError, match="missing or malformed"):
        FredAlfredConnector.from_operator({}, {})
    with pytest.raises(ConnectorError, match="120 requests per minute"):
        FredAlfredConnector(api_key=KEY, min_interval_seconds=0.1)
    with pytest.raises(ConnectorError, match="https"):
        FredAlfredConnector(api_key=KEY, base_url="http://api.stlouisfed.org")

"""P1-04: bounded vendor retries, custody per payload, and which failed runs spend a run."""

from __future__ import annotations

import json
import sys
from pathlib import Path

import httpx
import pytest

for name in ("edgar", "fred", "tiingo"):
    source = Path(__file__).resolve().parents[1] / "packages" / f"tessera-connector-{name}" / "src"
    if str(source) not in sys.path:
        sys.path.insert(0, str(source))

from tessera_connector_edgar import EdgarCompanyFactsConnector  # noqa: E402
from tessera_connector_fred import FredAlfredConnector  # noqa: E402
from tessera_connector_tiingo.eod import TiingoEodConnector  # noqa: E402

from tessera_control.connector_kit import (  # noqa: E402
    ConnectorError,
    RawCustody,
    ingest,
    request_with_retry,
)
from tessera_control.dated_rows import DatedRowLog  # noqa: E402

KEY = "0123456789abcdef0123456789abcdef"  # synthetic gitleaks:allow
NOW = "2026-11-25T12:00:00Z"
FACT = {"end": "2024-03-31", "val": 1, "filed": "2024-05-02", "accn": "a", "form": "10-Q"}


class Script:
    """Answers with each item in turn: a status, (status, headers), an error or a response."""

    def __init__(self, *items):
        self.items, self.requests = list(items), []

    def __call__(self, request):
        self.requests.append(request)
        item = self.items.pop(0)
        if item == "down":
            raise httpx.ConnectError(f"cannot reach {request.url}", request=request)
        if isinstance(item, httpx.Response):
            return item
        status, headers = item if isinstance(item, tuple) else (item, {})
        return httpx.Response(status, headers=headers)


def _client(script):
    return httpx.Client(transport=httpx.MockTransport(script))


def _facts(cik):
    body = {"cik": cik, "facts": {"us-gaap": {"Assets": {"units": {"USD": [FACT]}}}}}
    return httpx.Response(200, content=json.dumps(body).encode())


def _edgar(script):
    sleeps = []
    connector = EdgarCompanyFactsConnector(
        user_agent="Tests tests@example.com",
        client=_client(script),
        sleep=sleeps.append,
        monotonic=iter(range(0, 10_000, 10)).__next__,  # spacing never waits
    )
    return connector, sleeps


def _run(connector, request, tmp_path, **options):
    log, custody = DatedRowLog(tmp_path / "l.jsonl"), RawCustody(tmp_path / "raw")
    report = ingest(connector, request, log=log, custody=custody, clock=lambda: NOW, **options)
    return report, log, custody


# -- the shared helper -----------------------------------------------------------------------


def _retry(*items):
    script, sleeps, seen = Script(*items), [], []
    with _client(script) as client:
        try:
            result = request_with_retry(
                lambda: client.get("https://vendor.example/x"),
                transport_errors=httpx.TransportError,
                on_response=lambda: seen.append(1),
                sleep=sleeps.append,
            ).status_code
        except httpx.HTTPError as error:
            result = type(error).__name__
    return result, len(script.requests), sleeps, len(seen)


@pytest.mark.parametrize("status", [429, 500, 502, 503, 504])
def test_retryable_answers_get_three_attempts_with_exponential_backoff(status):
    assert _retry(status, status, 200) == (200, 3, [1.0, 2.0], 3)
    assert _retry(status, status, status) == (status, 3, [1.0, 2.0], 3)


def test_transport_errors_are_retried_and_the_last_one_raised():
    assert _retry("down", 200) == (200, 2, [1.0], 1)
    assert _retry("down", "down", "down") == ("ConnectError", 3, [1.0, 2.0], 0)


@pytest.mark.parametrize("status", [400, 401, 403, 404, 501])
def test_other_answers_are_not_retried(status):
    assert _retry(status) == (status, 1, [], 1)


def test_a_numeric_retry_after_up_to_a_minute_is_honoured():
    assert _retry((429, {"Retry-After": "17"}), (503, {"Retry-After": "60"}), 200) == (
        200,
        3,
        [17.0, 60.0],
        3,
    )
    # Longer than we may wait: stop at once instead of asking again too early.
    assert _retry((429, {"Retry-After": "61"})) == (429, 1, [], 1)
    # An HTTP date is not read; the normal backoff applies.
    assert _retry((503, {"Retry-After": "Wed, 21 Oct 2026 07:28:00 GMT"}), 200)[2] == [1.0]


# -- EDGAR -----------------------------------------------------------------------------------


def test_edgar_recovers_from_a_passing_failure(tmp_path):
    connector, sleeps = _edgar(Script(503, "down", _facts(1)))
    report, _, _ = _run(connector, {"ciks": [1]}, tmp_path)
    assert report.status == "appended" and sleeps == [1.0, 2.0]


def test_a_cik_without_company_facts_is_skipped_and_reported(tmp_path):
    connector, sleeps = _edgar(Script(_facts(1), 404, _facts(3)))
    report, log, custody = _run(connector, {"ciks": [1, 2, 3]}, tmp_path)
    assert report.status == "appended" and len(log) == 2 and sleeps == []
    skipped = [
        {
            "reason": "no_company_facts",
            "reference": "https://data.sec.gov/api/xbrl/companyfacts/CIK0000000002.json",
        }
    ]
    assert report.skipped == skipped and custody.ingests()[-1]["skipped"] == skipped


def test_a_run_where_no_cik_has_facts_is_unchanged_not_halted(tmp_path):
    report, _, _ = _run(_edgar(Script(404))[0], {"ciks": [2]}, tmp_path)
    assert report.status == "unchanged" and len(report.skipped) == 1
    assert report.vendor_response_received is True


def test_payloads_fetched_before_a_failure_stay_in_custody(tmp_path):
    connector, _ = _edgar(Script(_facts(1), _facts(2), 500, 500, 500))
    report, log, custody = _run(connector, {"ciks": [1, 2, 3]}, tmp_path)
    assert report.status == "halted" and "HTTP 500" in report.error
    assert "halted_no_rows_written" in report.incidents and len(log) == 0
    assert len(report.payloads) == len(custody.index()) == 2
    for payload in report.payloads:
        assert custody.read(payload["sha256"])


# -- FRED ------------------------------------------------------------------------------------

FRED = {
    "series_ids": ["SYNTH01"],
    "vintages": False,
    "window": {"start": "2024-01-01", "end": "2024-06-30"},
}


def _fred(script):
    sleeps = []
    connector = FredAlfredConnector(
        api_key=KEY,
        client=_client(script),
        sleep=sleeps.append,
        monotonic=iter(range(0, 10_000, 10)).__next__,
    )
    return connector, sleeps


def test_fred_retries_and_never_shows_the_key(tmp_path, caplog):
    caplog.set_level("DEBUG")
    row = {"date": "2024-01-01", "realtime_start": "2024-01-26", "value": "1.0"}
    good = httpx.Response(200, content=json.dumps({"count": 1, "observations": [row]}).encode())
    connector, sleeps = _fred(Script((429, {"Retry-After": "5"}), "down", good))
    report, _, _ = _run(connector, FRED, tmp_path / "a")
    assert report.status == "appended" and sleeps == [5.0, 2.0]
    failed, _, _ = _run(_fred(Script("down", "down", "down"))[0], FRED, tmp_path / "b")
    assert failed.error == "ConnectorError: FRED request failed: ConnectError"
    limited, _, _ = _run(_fred(Script(429, 429, 429))[0], FRED, tmp_path / "c")
    assert "rate limit" in limited.error
    assert KEY not in caplog.text and "[redacted]" in caplog.text
    for path in tmp_path.rglob("*"):
        assert not path.is_file() or KEY.encode() not in path.read_bytes()


# -- whether the vendor answered -------------------------------------------------------------


def test_the_report_says_whether_the_vendor_answered(tmp_path):
    down = ("down",) * 3
    runs = {
        "a": (_edgar(Script(*down))[0], {"ciks": [1]}, False),
        "b": (_edgar(Script(403))[0], {"ciks": [1]}, True),
        "c": (_edgar(Script())[0], {"ciks": []}, False),
        "d": (_fred(Script(*down))[0], FRED, False),
        "e": (_fred(Script(500, 500, 500))[0], FRED, True),
    }
    for name, (connector, request, expected) in runs.items():
        report, _, custody = _run(connector, request, tmp_path / name)
        assert report.status == "halted", name
        assert report.vendor_response_received is expected, name
        assert custody.ingests()[-1]["vendor_response_received"] is expected, name


def test_a_reused_connector_reports_only_this_run(tmp_path):
    connector, _ = _edgar(Script(_facts(1), "down", "down", "down"))
    first, _, _ = _run(connector, {"ciks": [1]}, tmp_path)
    second, _, _ = _run(connector, {"ciks": [1]}, tmp_path)
    assert (first.vendor_response_received, second.vendor_response_received) == (True, False)


def test_tiingo_reports_whether_the_vendor_answered():
    for script, expected in ((Script("down", "down", "down", "down"), 0), (Script(401), 1)):
        connector = TiingoEodConnector(
            api_key="a" * 40, client=_client(script), sleep=lambda s: None, monotonic=lambda: 0.0
        )
        assert connector.vendor_responses == 0
        with connector._http.session() as client, pytest.raises(ConnectorError):
            connector._http.get(client, "/x", {})
        assert connector.vendor_responses == expected

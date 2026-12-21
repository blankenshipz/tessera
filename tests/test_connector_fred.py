"""FRED/ALFRED connector (ADR 0199). Network mocked; series and numbers synthetic."""

from __future__ import annotations

import json
import logging
import sys
from datetime import date, timedelta
from pathlib import Path

import httpx
import pytest

FRED_SRC = Path(__file__).resolve().parents[1] / "packages" / "tessera-connector-fred" / "src"
if str(FRED_SRC) not in sys.path:
    sys.path.insert(0, str(FRED_SRC))

from tessera_connector_fred import (  # noqa: E402
    VINTAGE_WINDOW,
    FredAlfredConnector,
    FredRequest,
    vintage_known_at,
    vintage_windows,
)

from tessera_control.connector_kit import (  # noqa: E402
    ConnectorError,
    RawCustody,
    RawPayload,
    RedactSecrets,
    ingest,
)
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


def _is_vintage_dates(request: httpx.Request) -> bool:
    return request.url.path.endswith("/fred/series/vintagedates")


class Pages:
    """Serves ``rows`` in pages of ``size`` by offset, like FRED, and records requests.

    ``fred/series/vintagedates`` answers with the rows' distinct ``realtime_start`` dates."""

    def __init__(self, rows, size=100_000):
        self.rows, self.size = rows, size
        self.requests: list[httpx.Request] = []

    @property
    def observation_requests(self) -> list[httpx.Request]:
        return [r for r in self.requests if not _is_vintage_dates(r)]

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        offset = int(request.url.params.get("offset", "0"))
        if _is_vintage_dates(request):
            dates = sorted({row["realtime_start"] for row in self.rows})
            body = {"count": len(dates), "offset": offset, "vintage_dates": dates[offset:]}
            return httpx.Response(200, content=json.dumps(body).encode())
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
    # The vintage dates are read first; a short history is one full-range window.
    assert _is_vintage_dates(pages.requests[0])
    assert len(pages.observation_requests) == 1
    params = pages.observation_requests[0].url.params
    assert params["api_key"] == KEY and params["series_id"] == "SYNTH01"
    assert (params["realtime_start"], params["realtime_end"]) == ("1776-07-04", "9999-12-31")
    assert (params["observation_start"], params["observation_end"]) == ("2024-01-01", "2024-06-30")
    key = ("fred:SYNTH01", "value", "2024-01-01T00:00:00Z", "")
    releases = log.releases(key)
    assert [(r.release, r.value) for r in releases] == [(1, 100.0), (2, 101.5)]
    # 2024-01-26 in St. Louis (US Central) ends at 06:00Z on 2024-01-27 (CST).
    assert releases[0].known_at == "2024-01-27T06:00:00Z"
    assert dict(releases[0].attributes) == {"vintage": "2024-01-26"}

    def values(at):
        return {v.row.event_time[:10]: v.row.value for v in log.as_of(at)}

    assert values("2024-01-27T04:59:59Z") == {}
    # Not yet at the New York midnight either: the Central day had an hour left.
    assert values("2024-01-27T05:30:00Z") == {}
    assert values("2024-01-27T06:00:00Z") == {"2024-01-01": 100.0}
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
    offsets = [
        (r.url.params["series_id"], r.url.params["offset"]) for r in pages.observation_requests
    ]
    assert offsets == [("SYNTH01", "0"), ("SYNTH01", "3"), ("SYNTH02", "0"), ("SYNTH02", "3")]
    # Two vintage-date reads plus four observation pages, all spaced.
    assert len(pages.requests) == 6
    assert sleeps == [pytest.approx(0.5)] * 5


def test_current_values_only_and_request_validation(tmp_path):
    pages = Pages(VINTAGES[1:2])
    report, _, _ = _ingest(_connector(pages)[0], tmp_path, vintages=False)
    assert report.status == "appended"
    assert len(pages.requests) == 1 and not _is_vintage_dates(pages.requests[0])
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
    assert FredAlfredConnector.connector_version == "2"


def test_vintage_days_end_at_the_us_central_midnight_across_dst():
    far = "2043-01-01T00:00:00Z"
    assert vintage_known_at("2024-01-26", far) == "2024-01-27T06:00:00Z"  # CST
    assert vintage_known_at("2024-07-01", far) == "2024-07-02T05:00:00Z"  # CDT
    # Spring forward (2024-03-10): the next midnight is already CDT.
    assert vintage_known_at("2024-03-09", far) == "2024-03-10T06:00:00Z"
    assert vintage_known_at("2024-03-10", far) == "2024-03-11T05:00:00Z"
    # Fall back (2024-11-03): the next midnight is CST again.
    assert vintage_known_at("2024-11-02", far) == "2024-11-03T05:00:00Z"
    assert vintage_known_at("2024-11-03", far) == "2024-11-04T06:00:00Z"
    with pytest.raises(ConnectorError, match="not YYYY-MM-DD"):
        vintage_known_at("2024-1-1", far)


# -- the 2,000-vintage limit (F-2) -------------------------------------------------------

LONG_DATES = [
    (date(1990, 2, 1) + timedelta(days=i)).isoformat() for i in range(2 * VINTAGE_WINDOW + 200)
]


class Alfred:
    """A synthetic ALFRED: one observation date revised on every vintage date.

    Like the real API it refuses a real-time range over more than 2,000 vintage dates
    (HTTP 400) and clips each row's ``realtime_start``/``realtime_end`` to the requested
    range. Vintage dates are served in pages of ``vintage_page``."""

    def __init__(self, dates, vintage_page=1_500):
        self.dates, self.vintage_page = dates, vintage_page
        self.requests: list[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        params = request.url.params
        offset = int(params.get("offset", "0"))
        if _is_vintage_dates(request):
            page = self.dates[offset : offset + self.vintage_page]
            body = {"count": len(self.dates), "offset": offset, "vintage_dates": page}
            return httpx.Response(200, content=json.dumps(body).encode())
        start, end = params["realtime_start"], params["realtime_end"]
        inside = [d for d in self.dates if start <= d <= end]
        if len(inside) > 2_000:
            return httpx.Response(400, text="Bad Request. Too many vintage dates.")
        rows = []
        for i, vintage in enumerate(self.dates):
            until = (
                "9999-12-31"
                if i + 1 == len(self.dates)
                else (date.fromisoformat(self.dates[i + 1]) - timedelta(days=1)).isoformat()
            )
            if until < start or vintage > end:
                continue
            rows.append(
                {
                    "realtime_start": max(vintage, start),
                    "realtime_end": min(until, end),
                    "date": "1990-01-01",
                    "value": f"{i}.0",
                }
            )
        body = {"count": len(rows), "offset": offset, "observations": rows[offset:]}
        return httpx.Response(200, content=json.dumps(body).encode())


def test_vintage_windows_cover_the_range_with_at_most_1901_dates_each():
    assert vintage_windows([]) == [("1776-07-04", "9999-12-31")]
    assert vintage_windows(LONG_DATES[:VINTAGE_WINDOW]) == [("1776-07-04", "9999-12-31")]
    windows = vintage_windows(LONG_DATES)
    assert windows[0][0] == "1776-07-04" and windows[-1][1] == "9999-12-31"
    for (_, end), (start, _) in zip(windows, windows[1:], strict=False):
        assert end == start  # consecutive windows share one boundary date
    for start, end in windows:
        assert len([d for d in LONG_DATES if start <= d <= end]) <= VINTAGE_WINDOW + 1
    assert len(windows) == 3


def test_a_long_alfred_history_is_read_in_windows_without_truncation(tmp_path):
    alfred = Alfred(LONG_DATES)
    connector, _ = _connector(alfred)
    log, custody = DatedRowLog(tmp_path / "l.jsonl"), RawCustody(tmp_path / "raw")
    body = {"series_ids": ["SYNTH01"], "window": {"start": "1990-01-01", "end": "1990-12-31"}}
    report = ingest(connector, body, log=log, custody=custody, clock=Clock(), redact=(KEY,))
    assert report.status == "appended", report.error
    vintage_reads = [r for r in alfred.requests if _is_vintage_dates(r)]
    windows = [
        (r.url.params["realtime_start"], r.url.params["realtime_end"])
        for r in alfred.requests
        if not _is_vintage_dates(r)
    ]
    assert len(vintage_reads) == 3  # 4,000 vintage dates, paged by 1,500
    assert windows == vintage_windows(LONG_DATES) and len(windows) == 3
    # Each window response is its own payload.
    references = [p["reference"] for p in report.to_json()["payloads"]]
    assert len(references) == 3 and all("realtime_start=" in r for r in references)
    # Every vintage is one release with its true date; no clipped duplicates.
    releases = log.releases(("fred:SYNTH01", "value", "1990-01-01T00:00:00Z", ""))
    assert [r.value for r in releases] == [float(i) for i in range(len(LONG_DATES))]
    assert [dict(r.attributes)["vintage"] for r in releases] == LONG_DATES
    assert all(
        r.known_at == vintage_known_at(dict(r.attributes)["vintage"], "2043-01-01T00:00:00Z")
        for r in releases
    )


def test_an_http_400_names_the_vintage_limit_without_the_key(tmp_path):
    def refuse_observations(request):
        if _is_vintage_dates(request):
            body = {"count": 1, "vintage_dates": ["2024-01-26"]}
            return httpx.Response(200, content=json.dumps(body).encode())
        return httpx.Response(400, text=f"Bad Request. api_key={KEY}: too many vintage dates")

    report, log, _ = _ingest(_connector(refuse_observations)[0], tmp_path)
    # One default window: the limit is possible but so is a bad key, so all causes are named.
    assert report.status == "halted" and "2,000 vintage dates" in report.error
    assert "API key" in report.error and "series id" in report.error
    assert KEY not in report.error and list(log.rows()) == []
    _no_key_on_disk(tmp_path)


def test_an_http_400_on_a_split_window_names_the_vintage_limit(tmp_path):
    def refuse_windows(request):
        if _is_vintage_dates(request):
            body = {"count": len(LONG_DATES), "vintage_dates": LONG_DATES}
            return httpx.Response(200, content=json.dumps(body).encode())
        return httpx.Response(400, text=f"Bad Request. api_key={KEY}: too many vintage dates")

    report, log, _ = _ingest(_connector(refuse_windows)[0], tmp_path)
    assert report.status == "halted" and "2,000" in report.error
    assert "real-time window" in report.error and "API key" not in report.error
    assert KEY not in report.error and list(log.rows()) == []


def test_an_http_400_on_vintagedates_names_the_series_and_key_not_the_limit(tmp_path):
    seen: list[httpx.Request] = []

    def refuse(request):
        seen.append(request)
        return httpx.Response(400, text=f"Bad Request. api_key={KEY} is not registered.")

    report, log, _ = _ingest(_connector(refuse)[0], tmp_path, vintages=True)
    assert len(seen) == 1 and _is_vintage_dates(seen[0])  # the first request of an ALFRED read
    assert report.status == "halted"
    assert "check the series id and the operator's API key" in report.error
    assert "2,000" not in report.error and "real-time window" not in report.error
    assert KEY not in report.error and list(log.rows()) == []
    _no_key_on_disk(tmp_path)


# -- implausible vintage dates (F-4) ------------------------------------------------------


def _payload(rows, retrieved_at="2026-11-25T12:00:00Z", start="1776-07-04"):
    reference = (
        "https://api.stlouisfed.org/fred/series/observations?series_id=SYNTH01"
        f"&realtime_start={start}&realtime_end=9999-12-31"
    )
    body = {"count": len(rows), "observations": rows}
    return RawPayload(reference, json.dumps(body).encode(), retrieved_at, "application/json")


def _row(vintage):
    return {
        "realtime_start": vintage,
        "realtime_end": "9999-12-31",
        "date": "2024-01-01",
        "value": "1.0",
    }


def test_a_vintage_at_the_real_time_origin_or_in_the_future_halts(tmp_path):
    connector, _ = _connector(Pages([]))
    with pytest.raises(ConnectorError, match="real-time origin"):
        list(connector.normalize(_payload([_row("1776-07-04")])))
    with pytest.raises(ConnectorError, match="after the download date"):
        list(connector.normalize(_payload([_row("2026-11-26")])))
    # Same calendar day: allowed, known from the download time.
    (row,) = connector.normalize(_payload([_row("2026-11-25")]))
    assert row.source_known_at == "2026-11-25T12:00:00Z"
    # 03:00Z is still 2026-11-24 in Chicago but already 2026-11-25 in UTC: not refused.
    (row,) = connector.normalize(_payload([_row("2026-11-25")], "2026-11-25T03:00:00Z"))
    assert row.source_known_at == "2026-11-25T03:00:00Z"
    with pytest.raises(ConnectorError, match="after the download date"):
        list(connector.normalize(_payload([_row("2026-11-26")], "2026-11-25T03:00:00Z")))

    def origin(request):
        if _is_vintage_dates(request):
            body = {"count": 1, "vintage_dates": ["2024-01-26"]}
        else:
            body = {"count": 1, "observations": [_row("1776-07-04")]}
        return httpx.Response(200, content=json.dumps(body).encode())

    report, log, _ = _ingest(_connector(origin)[0], tmp_path)
    assert report.status == "halted" and "real-time origin" in report.error
    assert list(log.rows()) == []


def test_a_later_window_drops_rows_clipped_to_its_start():
    connector, _ = _connector(Pages([]))
    rows = [_row("2001-01-01"), _row("2001-01-02")]
    kept = list(connector.normalize(_payload(rows, start="2001-01-01")))
    assert [dict(r.attributes)["vintage"] for r in kept] == ["2001-01-02"]
    # The first (full-range) window keeps everything.
    assert len(list(connector.normalize(_payload(rows)))) == 2


# -- the key in HTTP client logs (F-3) ------------------------------------------------------


def test_the_api_key_never_reaches_debug_logs(tmp_path, caplog):
    caplog.set_level(logging.DEBUG)
    pages = Pages(VINTAGES)
    report, _, _ = _ingest(_connector(pages)[0], tmp_path)
    assert report.status == "appended"
    # httpx did log the request lines (so the check below is meaningful) ...
    assert any(r.name == "httpx" for r in caplog.records)
    assert "[redacted]" in caplog.text
    # ... and the key appears nowhere: not in a message, not in an argument.
    assert KEY not in caplog.text
    for record in caplog.records:
        assert KEY not in record.getMessage()
        assert KEY not in repr(record.args)
    # The filter is attached only for the duration of a request.
    for name in ("httpx", "httpcore", "httpcore.http11", "httpcore.connection"):
        assert not any(isinstance(f, RedactSecrets) for f in logging.getLogger(name).filters)

    caplog.clear()

    def unreachable(request):
        raise httpx.ConnectError(f"cannot reach {request.url}", request=request)

    _ingest(_connector(unreachable)[0], tmp_path / "b")
    assert KEY not in caplog.text


def test_the_redaction_filter_handles_tuple_dict_and_formatted_messages():
    redact = RedactSecrets([KEY])

    def record(msg, args):
        return logging.LogRecord("httpx", logging.DEBUG, __file__, 1, msg, args, None)

    url = httpx.URL(f"https://example.test/x?api_key={KEY}")
    tuple_record = record("HTTP Request: %s %s", ("GET", url))
    assert redact.filter(tuple_record) and KEY not in tuple_record.getMessage()
    assert "[redacted]" in tuple_record.getMessage()
    dict_record = record("request to %(url)s", ({"url": str(url)},))
    assert redact.filter(dict_record) and KEY not in dict_record.getMessage()
    plain = record(f"key {KEY} in the message", None)
    assert redact.filter(plain) and plain.getMessage() == "key [redacted] in the message"
    untouched = record("nothing %d", (5,))
    assert redact.filter(untouched) and untouched.args == (5,)

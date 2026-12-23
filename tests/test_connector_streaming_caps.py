"""Response bodies are read under a running byte cap, at every HTTP connector (P2-09)."""

from __future__ import annotations

import gzip
import json
import sys
from pathlib import Path

import httpx
import pytest

ROOT = Path(__file__).resolve().parents[1]
for name in (
    "tessera-connector-edgar",
    "tessera-connector-fred",
    "tessera-connector-tiingo",
    "tessera-trading-historicaldata",
):
    if str(ROOT / "packages" / name / "src") not in sys.path:
        sys.path.insert(0, str(ROOT / "packages" / name / "src"))

from tessera_connector_edgar import (  # noqa: E402
    EdgarCompanyFactsConnector,
    EdgarSubmissionsConnector,
)
from tessera_connector_fred import FredAlfredConnector  # noqa: E402
from tessera_connector_tiingo import (  # noqa: E402
    TiingoEodConnector,
    TiingoHttpConfig,
    TiingoNewsConnector,
)
from tessera_trading_historicaldata import HistoricalDataHttpConnector  # noqa: E402

from tessera_control.connector_http import (  # noqa: E402
    ResponseTooLarge,
    iter_capped,
    read_capped,
    send_capped,
)
from tessera_control.connector_kit import (  # noqa: E402
    Connector,
    ConnectorError,
    Observation,
    RawCustody,
    RawPayload,
    ingest,
)
from tessera_control.dated_rows import DatedRowLog  # noqa: E402

AT = "2026-11-25T12:00:00Z"
CHUNK, CAP, SENT = 1000, 5000, 1000  # an endless body would be a million bytes


class Body(httpx.SyncByteStream):
    """A body in chunks that counts how many of them were read."""

    def __init__(self, chunks: int = SENT, chunk: bytes = b"x" * CHUNK):
        self.chunks, self.chunk = chunks, chunk
        self.read = 0
        self.closed = False

    def __iter__(self):
        for _ in range(self.chunks):
            self.read += 1
            yield self.chunk

    def close(self):
        self.closed = True


def _client(body, headers=None, status=200):
    return httpx.Client(
        transport=httpx.MockTransport(
            lambda request: httpx.Response(status, headers=headers or {}, stream=body)
        )
    )


# -- the shared helper ------------------------------------------------------------------------


def test_the_running_cap_stops_mid_stream_without_reading_the_rest():
    body = Body()
    response = send_capped(_client(body), "GET", "https://example.com/", max_bytes=CAP)
    assert body.read == CAP // CHUNK + 1 and body.closed
    assert response.status_code == 200 and response.body is None
    with pytest.raises(ResponseTooLarge, match="larger than 5000 bytes"):
        _ = response.content


def test_chunks_are_yielded_as_they_arrive():
    body = Body(chunks=3)
    with _client(body).stream("GET", "https://example.com/") as response:
        chunks = iter_capped(response, CAP)
        assert len(next(chunks)) == CHUNK and body.read == 1
        assert sum(map(len, chunks)) == 2 * CHUNK


def test_a_declared_length_over_the_cap_is_refused_before_reading():
    body = Body()
    for declared in (str(CAP + 1), "9" * 400):
        response = send_capped(
            _client(body, {"content-length": declared}),
            "GET",
            "https://example.com/",
            max_bytes=CAP,
        )
        assert response.body is None and body.read == 0


@pytest.mark.parametrize("declared", [None, "10", "nonsense", "-1"])
def test_a_missing_or_false_length_does_not_get_past_the_cap(declared):
    body = Body()
    headers = {} if declared is None else {"content-length": declared}
    with _client(body, headers).stream("GET", "https://example.com/") as response:
        with pytest.raises(ResponseTooLarge):
            read_capped(response, CAP)
    assert body.read == CAP // CHUNK + 1


def test_a_body_of_exactly_the_cap_is_kept():
    response = send_capped(
        _client(Body(chunks=5), {"content-length": str(CAP)}),
        "GET",
        "https://example.com/",
        max_bytes=CAP,
    )
    assert response.content == b"x" * CAP


def test_a_compressed_body_is_counted_after_decoding():
    packed = gzip.compress(b"0" * 1_000_000)
    assert len(packed) < CAP
    body = Body(chunks=1, chunk=packed)
    response = send_capped(
        _client(body, {"content-encoding": "gzip"}), "GET", "https://example.com/", max_bytes=CAP
    )
    assert response.body is None


def test_the_body_of_an_error_status_is_not_read():
    body = Body()
    response = send_capped(_client(body, status=500), "GET", "https://example.com/", max_bytes=CAP)
    assert response.status_code == 500 and response.content == b"" and body.read == 0


# -- every adapter ----------------------------------------------------------------------------

LINK = "https://dl.example.com/" + "synthetic-link-" + "a" * 32
QUIET = {"sleep": lambda _seconds: None, "monotonic": lambda: 0.0}
TIINGO = {"api_key": "a1" * 20, "http": TiingoHttpConfig(max_bytes=CAP), **QUIET}
DAY = {"window": {"start": "2024-03-01", "end": "2024-03-01"}}
ADAPTERS = {
    "edgar-facts": (
        lambda client: EdgarCompanyFactsConnector(
            user_agent="Example admin@example.com", client=client, max_bytes=CAP, **QUIET
        ),
        {"ciks": [100]},
    ),
    "edgar-submissions": (
        lambda client: EdgarSubmissionsConnector(
            user_agent="Example admin@example.com", client=client, max_bytes=CAP, **QUIET
        ),
        {"ciks": [100]},
    ),
    "fred": (
        lambda client: FredAlfredConnector(api_key="0" * 32, client=client, max_bytes=CAP, **QUIET),
        {"series_ids": ["SYNTH01"], **DAY},
    ),
    "tiingo-eod": (
        lambda client: TiingoEodConnector(client=client, **TIINGO),
        {"tickers": ["SYNA"], **DAY},
    ),
    "tiingo-news": (
        lambda client: TiingoNewsConnector(client=client, **TIINGO),
        {"tickers": ["SYNA"], **DAY},
    ),
    "historicaldata": (
        lambda client: HistoricalDataHttpConnector(
            download_link=LINK, client=client, max_bytes=CAP, **QUIET
        ),
        {"collection": "day_by_date", **DAY},
    ),
}


@pytest.mark.parametrize("declared", [False, True], ids=["running", "content-length"])
@pytest.mark.parametrize("name", sorted(ADAPTERS))
def test_every_adapter_stops_an_oversized_response(tmp_path, name, declared):
    build, request = ADAPTERS[name]
    body = Body()
    client = _client(body, {"content-length": str(CHUNK * SENT)} if declared else {})
    connector = build(client)
    log, custody = DatedRowLog(tmp_path / "l.jsonl"), RawCustody(tmp_path / "raw")
    report = ingest(connector, request, log=log, custody=custody, clock=lambda: AT)
    assert report.status == "halted" and f"{CAP} bytes" in report.error, report.error
    assert LINK not in report.error
    assert body.read == (0 if declared else CAP // CHUNK + 1)
    assert custody.index() == [] and len(log) == 0
    if name != "historicaldata":  # which does not count its responses
        assert connector.vendor_responses == 1  # it was answered, and is not asked again


# -- the kit's download loop ------------------------------------------------------------------


class Three(Connector):
    connector_id = "test.three"
    connector_version = "1"

    def __init__(self, custody, fail_at=None):
        self.custody, self.fail_at = custody, fail_at
        self.kept_before: list[int] = []

    def fetch(self, request, context):
        for number in range(3):
            self.kept_before.append(len(self.custody.index()))
            if number == self.fail_at:
                raise ConnectorError("the vendor went away")
            yield RawPayload(
                f"https://example.com/{number}",
                json.dumps({"n": number}).encode(),
                context.now(),
                "application/json",
            )

    def normalize(self, payload):
        number = json.loads(payload.content)["n"]
        yield Observation(entity="e", field=f"f{number}", event_time=AT, value=number)


def test_each_payload_is_in_custody_before_the_next_is_fetched(tmp_path):
    custody = RawCustody(tmp_path / "raw")
    connector = Three(custody)
    log = DatedRowLog(tmp_path / "l.jsonl")
    report = ingest(connector, {}, log=log, custody=custody, clock=lambda: AT)
    assert report.status == "appended", report.error
    assert connector.kept_before == [0, 1, 2]
    assert sorted(row.value for row in log.rows()) == [0, 1, 2]


def test_a_failure_part_way_keeps_what_was_downloaded(tmp_path):
    custody = RawCustody(tmp_path / "raw")
    log = DatedRowLog(tmp_path / "l.jsonl")
    report = ingest(Three(custody, fail_at=2), {}, log=log, custody=custody, clock=lambda: AT)
    assert report.status == "halted" and len(log) == 0
    assert len(custody.index()) == 2 and len(report.payloads) == 2


def test_payload_bytes_are_not_held_during_the_download(tmp_path, monkeypatch):
    """Normalize reads each payload back from custody, one at a time and hash-checked."""
    custody = RawCustody(tmp_path / "raw")
    events = []
    keep, read = RawCustody.keep, RawCustody.read
    monkeypatch.setattr(
        RawCustody, "keep", lambda self, *a: (events.append("keep"), keep(self, *a))[1]
    )
    monkeypatch.setattr(
        RawCustody, "read", lambda self, *a: (events.append("read"), read(self, *a))[1]
    )
    connector = Three(custody)
    normalize = connector.normalize
    connector.normalize = lambda payload: (events.append("normalize"), normalize(payload))[1]
    log = DatedRowLog(tmp_path / "l.jsonl")
    assert ingest(connector, {}, log=log, custody=custody, clock=lambda: AT).status == "appended"
    assert events == ["keep"] * 3 + ["read", "normalize"] * 3

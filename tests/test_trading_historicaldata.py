"""HistoricalData.net wrappers, Trading platform only.

Fixtures follow the published layout (README sections 1-6 and the free 2022H2 sample):
exact headers, CRLF rows, manifest name/bytes/sha256. All prices are synthetic and there is
no network: HTTP goes through ``httpx.MockTransport``.
"""

from __future__ import annotations

import hashlib
import json
import subprocess
import sys
import tomllib
from pathlib import Path

import httpx
import pytest

ROOT = Path(__file__).resolve().parents[1]
PKG = ROOT / "packages" / "tessera-trading-historicaldata"
if str(PKG / "src") not in sys.path:
    sys.path.insert(0, str(PKG / "src"))

import tessera_trading_historicaldata as hd  # noqa: E402
from tessera_trading_historicaldata import (  # noqa: E402
    HistoricalDataArchiveConnector,
    HistoricalDataHttpConnector,
    discover_trading_connectors,
)
from tessera_trading_historicaldata.hdnet import (  # noqa: E402
    DAY_BY_DATE_COLUMNS,
    DAY_COLUMNS,
    MINUTE_COLUMNS,
    SYMBOLS_COLUMNS,
    dividend_type_has_cash,
    lifecycle_id,
    opaque_lifecycle_id,
    parse_file_name,
)

from tessera_control import research_modules  # noqa: E402
from tessera_control.connector_kit import ConnectorError, RawCustody, ingest  # noqa: E402
from tessera_control.dated_rows import DatedRowLog  # noqa: E402

NOW = "2026-11-25T12:00:00Z"
LINK = "https://dl.vendor.invalid/d/SyntheticCapability0123456789abcdef"  # synthetic secret
LAYOUT = {"columns": {"timestamp": "t", "open": "o", "high": "h", "low": "l", "close": "c"}}


def _csv(header, rows) -> bytes:
    lines = [",".join(header)] + [",".join(row) for row in rows]
    return ("\r\n".join(lines) + "\r\n").encode("ascii")


def _day(date, o, h, low, c, vol, adj=None, dividend="", kind="", split=""):
    adj = adj or (o, h, low, c, vol)
    return [
        date,
        o,
        h,
        low,
        c,
        vol,
        "60.1",
        "1000",
        *adj[:4],
        adj[4],
        "54.0",
        dividend,
        kind,
        split,
    ]


KO_DAY = _csv(
    DAY_COLUMNS,
    [
        _day(
            "2022-09-14",
            "60.0",
            "61.0",
            "59.5",
            "60.5",
            "100",
            ("54.0", "55.0", "53.5", "54.4", "111.2"),
        ),
        _day(
            "2022-09-15",
            "60.4",
            "60.4",
            "59.36",
            "59.53",
            "200",
            ("54.0771", "54.0771", "53.146", "53.2982", "223.4"),
            "0.44",
            "CD",
        ),
    ],
)
TWTR_OLD = _csv(
    DAY_COLUMNS,
    [
        _day("2022-10-26", "52.0", "53.0", "51.0", "52.5", "300"),
        _day("2022-10-27", "53.0", "54.0", "52.0", "53.7", "400"),
    ],
)
TWTR_NEW = _csv(DAY_COLUMNS, [_day("2024-01-02", "10.0", "11.0", "9.0", "10.5", "50")])
DAY_BY_DATE = _csv(
    DAY_BY_DATE_COLUMNS,
    [
        [
            "2022-10-27",
            "KO",
            "60.0",
            "61.0",
            "59.0",
            "60.5",
            "900",
            "60.2",
            "50",
            "60.0",
            "61.0",
            "59.0",
            "60.5",
            "900",
            "60.2",
            "",
            "",
            "",
        ],
        [
            "2022-10-27",
            "TWTR",
            "53.0",
            "54.0",
            "52.0",
            "53.7",
            "400",
            "53.1",
            "70",
            "53.0",
            "54.0",
            "52.0",
            "53.7",
            "400",
            "53.1",
            "",
            "",
            "",
        ],
    ],
)


def _minute(ts, o, h, low, c, vol, session, dividend="", kind=""):
    return [ts, o, h, low, c, vol, "", "5", o, h, low, c, vol, "", dividend, kind, "", session]


KO_MINUTE = _csv(
    MINUTE_COLUMNS,
    [
        ["2022-09-10 00:00:00", *[""] * 13, "0.1", "CD", "", "event"],
        _minute(
            "2022-09-15 04:00:00", "62.41", "62.41", "62.41", "62.41", "605", "pre", "0.44", "CD"
        ),
        _minute("2022-09-15 09:30:00", "62.5", "62.6", "62.4", "62.55", "1000", "reg"),
    ],
)
SYMBOLS = _csv(
    SYMBOLS_COLUMNS,
    [
        [
            "TWTR",
            "",
            "Twitter Inc (synthetic)",
            "CS",
            "XNYS",
            "delisted",
            "2022-10-31",
            "0001418091",
            "BBG000H6HNW3",
        ],
        [
            "TWTR",
            "",
            "Second holder (synthetic)",
            "CS",
            "XNAS",
            "active",
            "",
            "0009999999",
            "BBG00SYNTH01",
        ],
        [
            "META",
            "FB:2012-05-18|META:2022-06-09",
            "Meta (synthetic)",
            "CS",
            "XNAS",
            "active",
            "",
            "0001326801",
            "BBG000MM2P62",
        ],
        ["KO", "", "Coca-Cola (synthetic)", "CS", "XNYS", "active", "", "0000021344", ""],
    ],
)


def _manifest(files: dict[str, bytes], product: str, **extra) -> bytes:
    entries = []
    for name, content in files.items():
        entry = {"name": name, "bytes": len(content), "sha256": hashlib.sha256(content).hexdigest()}
        entry |= extra.pop(f"entry:{name}", {})
        entries.append(entry)
    body = {
        "product": product,
        "files_count": len(entries),
        "bytes_total": sum(e["bytes"] for e in entries),
        "trading_days_missing": [],
        **extra,
        "files": entries,
    }
    return json.dumps(body, indent=1).encode()


BY_SYMBOL = {
    "KO_day.csv": KO_DAY,
    "TWTR_day_delisted_2022-10-31.csv": TWTR_OLD,
    "TWTR_day.csv": TWTR_NEW,
}
DAILY_MANIFEST = _manifest(
    {"2022-10-27_day.csv": DAY_BY_DATE},
    "stock_day_by_date",
    trading_days_missing=["2022-10-25"],
    corrections=[
        {"symbol": "GBDC", "date": "2022-08-16", "dividend": "", "dividend_type": "", "split": ""}
    ],
    **{"entry:2022-10-27_day.csv": {"delisted": ["TWTR"]}},
)


class Clock:
    def __init__(self, now: str = NOW):
        self.now = now

    def __call__(self):
        return self.now


@pytest.fixture
def trading_on(monkeypatch):
    monkeypatch.setattr(research_modules, "module_ids", lambda: ("tessera.trading",))


@pytest.fixture
def trading_off(monkeypatch):
    monkeypatch.setattr(research_modules, "module_ids", lambda: ())


def _run(connector, request, tmp_path, *, clock=None, redact=()):
    log, custody = DatedRowLog(tmp_path / "l.jsonl"), RawCustody(tmp_path / "raw")
    report = ingest(
        connector, request, log=log, custody=custody, clock=clock or Clock(), redact=redact
    )
    return report, log, custody


def _library(tmp_path, *, by_symbol=None, manifest=None, minute=True) -> Path:
    root = tmp_path / "library"
    files = dict(BY_SYMBOL if by_symbol is None else by_symbol)
    (root / "day_by_symbol").mkdir(parents=True)
    for name, content in files.items():
        (root / "day_by_symbol" / name).write_bytes(content)
    (root / "day_by_symbol" / "manifest.json").write_bytes(
        manifest if manifest is not None else _manifest(files, "stock_day_by_symbol")
    )
    (root / "day_by_date").mkdir()
    (root / "day_by_date" / "2022-10-27_day.csv").write_bytes(DAY_BY_DATE)
    (root / "day_by_date" / "last-21-days_manifest.json").write_bytes(DAILY_MANIFEST)
    if minute:
        (root / "minute_by_symbol").mkdir()
        (root / "minute_by_symbol" / "KO_minute.csv").write_bytes(KO_MINUTE)
        (root / "minute_by_symbol" / "manifest.json").write_bytes(
            _manifest({"KO_minute.csv": KO_MINUTE}, "stock_minute_by_symbol")
        )
    (root / "symbols.csv").write_bytes(SYMBOLS)
    return root


def _archive(tmp_path, **kwargs):
    return HistoricalDataArchiveConnector(local_root=_library(tmp_path, **kwargs))


def _rows(log):
    return {(r.entity, r.field, r.event_time): r for r in log.rows()}


# -- file names and lifecycles --------------------------------------------------------------


def test_file_names_follow_the_published_rule():
    assert parse_file_name("A_day.csv").symbol == "A"
    named = parse_file_name("day_by_symbol/AACT.WS_day_delisted_2025-09-25.csv")
    assert (named.symbol, named.grain, named.delisted_at) == ("AACT.WS", "day", "2025-09-25")
    assert named.lifecycle == "historicaldata.net:AACT.WS@delisted:2025-09-25"
    assert parse_file_name("2025-01-02_day.csv").day == "2025-01-02"
    assert parse_file_name("TSLA_minute.csv").grain == "minute"
    for bad in ("A_B_day.csv", "A_day.txt", "A_week.csv", "A_day_delisted_2025-13-01.csv"):
        with pytest.raises(ConnectorError):
            parse_file_name(bad)


# -- archive: day_by_symbol --------------------------------------------------------------------


def test_day_by_symbol_rows_are_point_in_time(tmp_path):
    connector = _archive(tmp_path)
    report, log, _ = _run(connector, {"paths": ["day_by_symbol/KO_day.csv"]}, tmp_path)
    assert report.status == "appended", report.error
    assert [p["reference"].split("?")[0] for p in report.payloads] == [
        "historicaldata-archive:day_by_symbol/manifest.json",
        "historicaldata-archive:day_by_symbol/KO_day.csv",
    ]
    rows = _rows(log)
    ko, day = opaque_lifecycle_id("KO", "2022-09-14"), "2022-09-15T00:00:00Z"
    # Raw prices: known at 20:00 New York on the day (EDT -> 00:00Z next day).
    assert rows[(ko, "close", day)].known_at == "2022-09-16T00:00:00Z"
    assert rows[(ko, "close", day)].value == 59.53 and rows[(ko, "close", day)].dimension == "1d"
    # Quantities settle for ~2 trading weeks: day end + 28 days.
    assert rows[(ko, "volume", day)].known_at == "2022-10-14T00:00:00Z"
    assert rows[(ko, "volume", day)].value == 200
    # Corporate actions can be corrected for 90 days.
    assert rows[(ko, "dividend", day)].known_at == "2022-12-15T00:00:00Z"
    assert rows[(ko, "dividend_type", day)].value == "CD"
    # Adjusted columns use later actions: only known when the file was downloaded.
    assert rows[(ko, "adj_close", day)].known_at == NOW
    # Blank means "not available": no dividend row on the 14th, no split rows at all.
    assert (ko, "dividend", "2022-09-14T00:00:00Z") not in rows
    assert not any(field == "split" for _e, field, _t in rows)
    seen = {(v.row.field, v.row.event_time) for v in log.as_of("2022-09-16T00:00:00Z")}
    assert ("close", day) in seen and ("volume", day) not in seen and ("adj_close", day) not in seen


def test_reused_ticker_keeps_two_separate_lifecycles(tmp_path):
    connector = _archive(tmp_path)
    paths = ["day_by_symbol/TWTR_day_delisted_2022-10-31.csv", "day_by_symbol/TWTR_day.csv"]
    report, log, _ = _run(connector, {"paths": paths}, tmp_path)
    assert report.status == "appended", report.error
    entities = {r.entity for r in log.rows()}
    first, second = (
        opaque_lifecycle_id("TWTR", "2022-10-26"),
        opaque_lifecycle_id("TWTR", "2024-01-02"),
    )
    assert entities == {first, second}
    old = [r for r in log.rows() if r.entity == first]
    assert {r.event_time[:10] for r in old} == {"2022-10-26", "2022-10-27"}
    delisted = [r for r in log.rows() if r.field == "lifecycle.delisted_at"]
    assert [(r.entity, r.value) for r in delisted] == [(first, "2022-10-31")]


def test_symbols_csv_keeps_one_entity_per_lifecycle(tmp_path):
    connector = _archive(tmp_path)
    report, log, _ = _run(connector, {"paths": ["symbols.csv"]}, tmp_path)
    assert report.status == "appended", report.error
    rows = _rows(log)
    anchor = "2003-10-01T00:00:00Z"
    assert (
        rows[("historicaldata.net:TWTR@delisted:2022-10-31", "figi", anchor)].value
        == "BBG000H6HNW3"
    )
    assert rows[("historicaldata.net:TWTR", "figi", anchor)].value == "BBG00SYNTH01"
    assert rows[("historicaldata.net:META", "symbol_history", anchor)].value == (
        "FB:2012-05-18|META:2022-06-09"
    )
    assert rows[("historicaldata.net:TWTR", "status", anchor)].known_at == NOW
    assert ("historicaldata.net:KO", "figi", anchor) not in rows  # blank: not available
    assert "symbols-unlisted" in report.payloads[0]["reference"]


@pytest.mark.parametrize(
    ("row", "message"),
    [
        (["TWTR", "", "Dup", "CS", "XNAS", "active", "", "1", "F"], "second row for lifecycle"),
        (["ZZ", "", "Z", "CS", "XNAS", "gone", "", "", ""], "status must be"),
        (["ZZ", "", "Z", "CS", "XNAS", "delisted", "", "", ""], "needs delisted_at"),
        (["ZZ", "ZZ-2020", "Z", "CS", "XNAS", "active", "", "", ""], "symbol_history"),
    ],
)
def test_bad_symbols_rows_are_refused(tmp_path, row, message):
    root = _library(tmp_path)
    (root / "symbols.csv").write_bytes(SYMBOLS + _csv(SYMBOLS_COLUMNS, [row]).split(b"\r\n", 1)[1])
    connector = HistoricalDataArchiveConnector(local_root=root)
    report, log, _ = _run(connector, {"paths": ["symbols.csv"]}, tmp_path)
    assert report.status == "halted" and message in report.error
    assert list(log.rows()) == []


# -- archive: manifest verification ----------------------------------------------------------


def test_sha256_mismatch_fails_closed(tmp_path):
    tampered = _manifest(BY_SYMBOL, "stock_day_by_symbol").replace(
        hashlib.sha256(KO_DAY).hexdigest().encode(), b"0" * 64
    )
    connector = _archive(tmp_path, manifest=tampered)
    report, log, custody = _run(connector, {"paths": ["day_by_symbol/KO_day.csv"]}, tmp_path)
    assert report.status == "halted" and "SHA-256 does not match" in report.error
    assert list(log.rows()) == [] and custody.index() == []


def test_size_mismatch_and_unlisted_files_fail_closed(tmp_path):
    document = json.loads(_manifest(BY_SYMBOL, "stock_day_by_symbol"))
    document["files"][0]["bytes"] += 1
    document["bytes_total"] += 1
    connector = _archive(tmp_path / "a", manifest=json.dumps(document).encode())
    report, _, _ = _run(connector, {"paths": ["day_by_symbol/KO_day.csv"]}, tmp_path / "a")
    assert report.status == "halted" and "!= manifest" in report.error
    root = _library(tmp_path / "b")
    (root / "day_by_symbol" / "SPY_day.csv").write_bytes(KO_DAY)
    connector = HistoricalDataArchiveConnector(local_root=root)
    report, _, _ = _run(connector, {"paths": ["day_by_symbol/SPY_day.csv"]}, tmp_path / "b")
    assert report.status == "halted" and "no manifest" in report.error


def test_inconsistent_manifest_totals_are_refused(tmp_path):
    document = json.loads(_manifest(BY_SYMBOL, "stock_day_by_symbol"))
    document["files_count"] = 99
    connector = _archive(tmp_path, manifest=json.dumps(document).encode())
    report, _, _ = _run(connector, {"paths": ["day_by_symbol/KO_day.csv"]}, tmp_path)
    assert report.status == "halted" and "files_count" in report.error


# -- archive: day_by_date and minute ---------------------------------------------------------


def test_day_by_date_cross_section_and_manifest_metadata(tmp_path):
    connector = _archive(tmp_path)
    report, log, _ = _run(connector, {"paths": ["day_by_date/2022-10-27_day.csv"]}, tmp_path)
    assert report.status == "appended", report.error
    rows = _rows(log)
    day = "2022-10-27T00:00:00Z"
    twtr = rows[("historicaldata.net:xs:TWTR", "close", day)]
    assert twtr.value == 53.7 and twtr.known_at == "2022-10-28T00:00:00Z"
    # adj_* in a dated file equal the raw columns by design: not stored.
    assert not any(field.startswith("adj_") for _e, field, _t in rows)
    meta = "historicaldata.net:manifest:stock_day_by_date"
    assert rows[(meta, "trading_day_missing", "2022-10-25T00:00:00Z")].value is True
    assert rows[("historicaldata.net:xs:TWTR", "delisted_as_of", day)].value is True
    correction = rows[("historicaldata.net:xs:GBDC", "correction.dividend", "2022-08-16T00:00:00Z")]
    assert correction.value == "" and correction.known_at == NOW


def test_minute_bars_known_at_bar_close_with_sessions_and_event_markers(tmp_path):
    connector = _archive(tmp_path)
    report, log, _ = _run(connector, {"paths": ["minute_by_symbol/KO_minute.csv"]}, tmp_path)
    assert report.status == "appended", report.error
    rows = _rows(log)
    ko = opaque_lifecycle_id("KO", "2022-09-10")  # the event marker is the first row
    reg = rows[(ko, "close", "2022-09-15T13:30:00Z")]  # 09:30 EDT
    assert reg.known_at == "2022-09-15T13:31:00Z" and reg.dimension == "1m"
    assert dict(reg.attributes) == {"session": "reg"}
    assert rows[(ko, "volume", "2022-09-15T13:30:00Z")].known_at == "2022-10-14T00:00:00Z"
    assert not any(field == "vwap" for _e, field, _t in rows)  # blank in every minute row
    event = [r for r in log.rows() if dict(r.attributes) == {"session": "event"}]
    assert rows[(ko, "lifecycle.file", "2022-09-10T00:00:00Z")].value == (
        "minute_by_symbol/KO_minute.csv"
    )
    assert {r.field for r in event} == {"dividend", "dividend_type"}
    assert event[0].event_time == "2022-09-10T04:00:00Z"


def test_window_filters_rows(tmp_path):
    connector = _archive(tmp_path)
    request = {
        "paths": ["day_by_symbol/KO_day.csv"],
        "window": {"start": "2022-09-15", "end": "2022-09-15"},
    }
    report, log, _ = _run(connector, request, tmp_path)
    bars = [r for r in log.rows() if not r.field.startswith("lifecycle.")]
    assert {r.event_time for r in bars} == {"2022-09-15T00:00:00Z"}
    # The entity comes from the file's first row even when the window skips it; the
    # lifecycle rows describe the file (known at download), whatever the window.
    ko = opaque_lifecycle_id("KO", "2022-09-14")
    assert {r.entity for r in log.rows()} == {ko}
    assert {(r.field, r.known_at) for r in log.rows() if r.field.startswith("lifecycle.")} == {
        ("lifecycle.file", NOW),
        ("lifecycle.symbol", NOW),
    }


def test_an_unfinished_day_is_refused_never_stored_early(tmp_path):
    connector = _archive(tmp_path)
    clock = Clock("2022-09-15T21:00:00Z")  # 17:00 EDT: the extended session is still open
    report, log, _ = _run(connector, {"paths": ["day_by_symbol/KO_day.csv"]}, tmp_path, clock=clock)
    assert report.status == "halted" and "unfinished bar" in report.error
    assert list(log.rows()) == []


def _bad_day(**changes):
    row = dict(
        zip(DAY_COLUMNS, _day("2022-09-14", "60.0", "61.0", "59.5", "60.5", "100"), strict=True)
    )
    row |= changes
    return [row[c] for c in DAY_COLUMNS]


@pytest.mark.parametrize(
    ("content", "message"),
    [
        (KO_DAY.replace(b"adj_vwap", b"adjvwap"), "header does not match"),
        (_csv(DAY_COLUMNS, [_bad_day(high="59.0")]), "high/low"),
        (_csv(DAY_COLUMNS, [_bad_day(open="0")]), "not negative"),
        (_csv(DAY_COLUMNS, [_bad_day(volume="-5")]), "not negative"),
        (_csv(DAY_COLUMNS, [_bad_day(volume="")]), "no volume"),
        (_csv(DAY_COLUMNS, [_bad_day(dividend="0.5")]), "disagree"),
        (_csv(DAY_COLUMNS, [_bad_day(split="4-for-1")]), "from:to"),
        (_csv(DAY_COLUMNS, [_bad_day(adj_open="")]), "partly blank"),
        (_csv(DAY_COLUMNS, [_bad_day(date="2022-09-15"), _bad_day()]), "ascending"),
        (_csv(DAY_COLUMNS, [_bad_day()]) + b"2022-09-15,1\r\n", "fields"),
    ],
)
def test_malformed_files_halt_with_no_rows(tmp_path, content, message):
    files = {"KO_day.csv": content}
    connector = _archive(tmp_path, by_symbol=files)
    report, log, custody = _run(connector, {"paths": ["day_by_symbol/KO_day.csv"]}, tmp_path)
    assert report.status == "halted" and message in report.error, report.error
    assert list(log.rows()) == [] and custody.index()  # raw kept for inspection


def test_adj_unknown_tag_and_currency_marker_are_accepted(tmp_path):
    rows = [
        _bad_day(dividend_type="ADJ:UNKNOWN", adj_open="", adj_high="", adj_low="", adj_close=""),
        _bad_day(date="2022-09-15", dividend="0.9", dividend_type="CD+CUR:CAD", split="1:4"),
    ]
    connector = _archive(tmp_path, by_symbol={"KO_day.csv": _csv(DAY_COLUMNS, rows)})
    report, log, _ = _run(connector, {"paths": ["day_by_symbol/KO_day.csv"]}, tmp_path)
    assert report.status == "appended", report.error
    values = {(r.field, r.event_time[:10]): r.value for r in log.rows()}
    assert values[("dividend_type", "2022-09-14")] == "ADJ:UNKNOWN"
    assert values[("split", "2022-09-15")] == "1:4"
    assert ("adj_close", "2022-09-14") not in values


def test_archive_paths_stay_under_local_root(tmp_path):
    root = _library(tmp_path)
    outside = tmp_path / "elsewhere"
    outside.mkdir()
    (root / "day_by_symbol" / "link").symlink_to(outside)
    connector = HistoricalDataArchiveConnector(local_root=root)
    for paths, message in (
        (["../secret.csv"], "invalid"),
        (["/etc/passwd"], "invalid"),
        (["day_by_symbol/link/KO_day.csv"], "symlink"),
    ):
        report, _, _ = _run(connector, {"paths": paths}, tmp_path / message)
        assert report.status == "halted" and message in report.error
    assert str(tmp_path) not in json.dumps(connector.public_config())


def test_configured_csv_fallback_still_works(tmp_path):
    root = tmp_path / "other"
    root.mkdir()
    (root / "bars.csv").write_bytes(b"t,o,h,l,c\n2024-01-02T14:30:00Z,10,11,9.5,10.5\n")
    connector = HistoricalDataArchiveConnector(local_root=root, settings=LAYOUT)
    request = {
        "paths": ["bars.csv"],
        "format": "configured_csv",
        "symbol": "SYNTH",
        "interval": "5m",
    }
    report, log, _ = _run(connector, request, tmp_path)
    assert report.status == "appended" and report.appended == 4
    assert {r.known_at for r in log.rows()} == {"2024-01-02T14:35:00Z"}
    assert {r.entity for r in log.rows()} == {"configured:SYNTH"}


# -- HTTP subscription sync ------------------------------------------------------------------


class Delivery:
    """Serves a synthetic delivery under ``LINK``; scripted failures first."""

    def __init__(self, files: dict[str, bytes], failures=(), echo=False):
        self.files, self.failures, self.echo = files, list(failures), echo
        self.requests: list[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if self.failures:
            failure = self.failures.pop(0)
            if failure == "connect":
                raise httpx.ConnectError(f"boom {request.url}")
            return httpx.Response(failure, headers={"Retry-After": "7"})
        path = str(request.url).removeprefix(LINK + "/")
        if path not in self.files:
            return httpx.Response(404)
        body = self.files[path]
        return httpx.Response(200, content=body + (LINK.encode() if self.echo else b""))


DELIVERY = {
    "day_by_date/last-21-days_manifest.json": DAILY_MANIFEST,
    "day_by_date/2022-10-27_day.csv": DAY_BY_DATE,
    "day_by_symbol/manifest.json": _manifest(BY_SYMBOL, "stock_day_by_symbol"),
    **{f"day_by_symbol/{name}": body for name, body in BY_SYMBOL.items()},
    "symbols.csv": SYMBOLS,
}


def _http(handler, **options):
    sleeps: list[float] = []
    connector = HistoricalDataHttpConnector(
        download_link=LINK,
        client=httpx.Client(transport=httpx.MockTransport(handler)),
        sleep=sleeps.append,
        monotonic=lambda: 0.0,
        **options,
    )
    return connector, sleeps


WINDOW = {"start": "2022-10-01", "end": "2022-10-31"}


def test_daily_sync_fetches_the_subscriber_manifest_then_verified_files(tmp_path):
    delivery = Delivery(DELIVERY)
    connector, sleeps = _http(delivery)
    request = {"collection": "day_by_date", "include_symbols_csv": True, "window": WINDOW}
    report, log, _ = _run(connector, request, tmp_path, redact=(LINK,))
    assert report.status == "appended", report.error
    assert [str(r.url).removeprefix(LINK + "/") for r in delivery.requests] == [
        "day_by_date/last-21-days_manifest.json",
        "day_by_date/2022-10-27_day.csv",
        "symbols.csv",
    ]
    assert sleeps == [1.0, 1.0]
    assert [p["reference"].split("?")[0] for p in report.payloads] == [
        "historicaldata.net:day_by_date/last-21-days_manifest.json",
        "historicaldata.net:day_by_date/2022-10-27_day.csv",
        "historicaldata.net:symbols.csv",
    ]
    assert ("historicaldata.net:xs:KO", "close", "2022-10-27T00:00:00Z") in _rows(log)


def test_per_symbol_sync_fetches_every_lifecycle_separately(tmp_path):
    delivery = Delivery(DELIVERY)
    connector, _ = _http(delivery)
    request = {
        "collection": "day_by_symbol",
        "symbols": ["TWTR"],
        "window": WINDOW | {"start": "2022-01-01", "end": "2024-12-31"},
    }
    report, log, _ = _run(connector, request, tmp_path, redact=(LINK,))
    assert report.status == "appended", report.error
    fetched = [str(r.url).removeprefix(LINK + "/") for r in delivery.requests]
    assert fetched == [
        "day_by_symbol/manifest.json",
        "day_by_symbol/TWTR_day.csv",
        "day_by_symbol/TWTR_day_delisted_2022-10-31.csv",
    ]
    assert {r.entity for r in log.rows()} == {
        opaque_lifecycle_id("TWTR", "2024-01-02"),
        opaque_lifecycle_id("TWTR", "2022-10-26"),
    }


def test_downloaded_file_that_does_not_match_the_manifest_is_refused(tmp_path):
    files = dict(DELIVERY) | {
        "day_by_date/2022-10-27_day.csv": DAY_BY_DATE.replace(b"53.7", b"99.9")
    }
    connector, _ = _http(Delivery(files))
    report, log, custody = _run(connector, {"window": WINDOW}, tmp_path, redact=(LINK,))
    assert report.status == "halted" and "SHA-256 does not match" in report.error
    assert list(log.rows()) == []
    # Payloads are kept one by one (ADR 0199): the manifest stays, the refused file never lands.
    [kept] = custody.index()
    assert kept["reference"].startswith(
        "historicaldata.net:day_by_date/last-21-days_manifest.json?"
    )
    assert custody.read(kept["sha256"]) == DAILY_MANIFEST


def test_retries_with_backoff_then_gives_up_without_rows(tmp_path):
    connector, sleeps = _http(Delivery(DELIVERY, failures=[429, 503, "connect"]), max_retries=3)
    report, _, _ = _run(connector, {"window": WINDOW}, tmp_path / "a", redact=(LINK,))
    assert report.status == "appended", report.error
    assert [s for s in sleeps if s != 1.0] == [7.0, 7.0, 4.0]
    connector, _ = _http(Delivery(DELIVERY, failures=[503, 503, 503]), max_retries=2)
    report, log, _ = _run(connector, {"window": WINDOW}, tmp_path / "b", redact=(LINK,))
    assert report.status == "halted" and "HTTP 503" in report.error and list(log.rows()) == []


def test_expired_link_is_a_fixed_error(tmp_path):
    connector, _ = _http(Delivery({}))
    report, _, _ = _run(connector, {"window": WINDOW}, tmp_path, redact=(LINK,))
    assert report.status == "halted" and "expired link or not entitled" in report.error


def test_the_download_link_never_reaches_references_disk_errors_or_config(tmp_path):
    connector, _ = _http(Delivery(DELIVERY, failures=["connect", "connect"]), max_retries=1)
    report, _, _ = _run(connector, {"window": WINDOW}, tmp_path / "a", redact=(LINK,))
    assert report.status == "halted" and report.error.endswith("(ConnectError)")
    connector, _ = _http(Delivery(DELIVERY))
    report, _, custody = _run(connector, {"window": WINDOW}, tmp_path / "b", redact=(LINK,))
    assert report.status == "appended"
    assert LINK not in json.dumps(report.to_json()) and LINK not in json.dumps(custody.journal())
    assert LINK not in repr(connector) and LINK not in json.dumps(connector.public_config())
    secret_part = LINK.rsplit("/", 1)[1]
    for path in tmp_path.rglob("*"):
        if path.is_file():
            assert secret_part.encode() not in path.read_bytes(), path


def test_a_response_that_echoes_the_link_is_refused(tmp_path):
    connector, _ = _http(Delivery(DELIVERY, echo=True))
    report, log, custody = _run(connector, {"window": WINDOW}, tmp_path, redact=(LINK,))
    assert report.status == "halted" and "echoed a secret" in report.error
    assert custody.index() == [] and list(log.rows()) == []


def test_signed_links_with_a_query_use_the_template():
    seen = []
    signed = "https://dl.vendor.invalid/d/abc?sig=SyntheticSignature0123456789"

    def handler(request):
        seen.append(str(request.url))
        return httpx.Response(404)

    connector = HistoricalDataHttpConnector(
        download_link=signed,
        file_url_template="{link_path}/{path}?{link_query}",
        client=httpx.Client(transport=httpx.MockTransport(handler)),
        sleep=lambda _s: None,
    )
    with pytest.raises(ConnectorError):
        list(connector.fetch({"window": WINDOW}, type("C", (), {"now": lambda self: NOW})()))
    assert seen == [
        "https://dl.vendor.invalid/d/abc/day_by_date/last-21-days_manifest.json"
        "?sig=SyntheticSignature0123456789"
    ]


@pytest.mark.parametrize(
    "options",
    [
        {"download_link": "http://dl.vendor.invalid/d/SyntheticCapability0123"},
        {"download_link": "https://user:pw@dl.vendor.invalid/d/Synthetic0123"},
        {"download_link": "https://x.invalid"},
        {"file_url_template": "https://elsewhere.invalid/{path}"},
        {"file_url_template": "{link}/{path}/{other}"},
        {"min_interval_seconds": 0.1},
        {"max_retries": 9},
        {"max_files": 0},
    ],
)
def test_unsafe_http_configuration_is_refused(options):
    with pytest.raises(ConnectorError):
        HistoricalDataHttpConnector(**({"download_link": LINK} | options))


def test_per_symbol_sync_needs_symbols(tmp_path):
    connector, _ = _http(Delivery(DELIVERY))
    report, _, _ = _run(connector, {"collection": "day_by_symbol", "window": WINDOW}, tmp_path)
    assert report.status == "halted" and "needs symbols" in report.error


# -- licence and data class ----------------------------------------------------------------


def test_data_class_is_always_private_and_licence_never_public(tmp_path):
    connector = _archive(tmp_path)
    config = connector.public_config()
    assert config["data_class"] == "private_derived" and config["module_scope"] == "trading"
    assert connector.provenance().licence_label == "historicaldata-net-license"
    assert HistoricalDataHttpConnector.data_class == "private_derived"
    root = tmp_path / "library"
    with pytest.raises(ConnectorError, match="private_derived"):
        HistoricalDataArchiveConnector(local_root=root, settings={"data_class": "public"})
    from tessera_control.licensed_labels import PUBLIC_LICENCE_LABELS

    for label in (*sorted(PUBLIC_LICENCE_LABELS), "public", "Not A Slug"):
        with pytest.raises(ConnectorError):
            HistoricalDataArchiveConnector(local_root=root, settings={"licence_label": label})
    with pytest.raises(ConnectorError, match="private_derived"):
        HistoricalDataHttpConnector(download_link=LINK, settings={"data_class": "public"})


def test_paid_http_runs_declare_a_cost_so_the_default_budget_refuses_them():
    assert HistoricalDataHttpConnector.limits.cost_cents_per_run > 0
    assert HistoricalDataHttpConnector.secret_names == ("download_link", "api_key")


# -- trading-only scope and core isolation ---------------------------------------------------


def test_from_operator_refuses_outside_the_trading_scope(tmp_path, trading_off):
    with pytest.raises(ConnectorError, match="trading platform scope"):
        HistoricalDataArchiveConnector.from_operator({"local_root": str(tmp_path)}, {})
    with pytest.raises(ConnectorError, match="trading platform scope"):
        HistoricalDataHttpConnector.from_operator({}, {"download_link": LINK})
    assert discover_trading_connectors() == ()


def test_from_operator_builds_inside_the_trading_scope(tmp_path, trading_on, monkeypatch):
    built = HistoricalDataArchiveConnector.from_operator({"local_root": str(tmp_path)}, {})
    assert isinstance(built, HistoricalDataArchiveConnector)
    http = HistoricalDataHttpConnector.from_operator({}, {"download_link": LINK})
    assert HistoricalDataHttpConnector.runnable() and LINK not in repr(http)
    from importlib.metadata import EntryPoint

    from tessera_trading_historicaldata import discovery

    entries = [
        EntryPoint(n, f"tessera_trading_historicaldata:{c}", hd.TRADING_CONNECTOR_GROUP)
        for n, c in (
            ("historicaldata_archive", "HistoricalDataArchiveConnector"),
            ("historicaldata_http", "HistoricalDataHttpConnector"),
        )
    ]
    monkeypatch.setattr(discovery, "_entry_points", lambda group: entries)
    found = discover_trading_connectors()
    assert [f.connector for f in found] == [
        HistoricalDataArchiveConnector,
        HistoricalDataHttpConnector,
    ]


def test_package_registers_only_in_the_trading_group_never_cores():
    meta = tomllib.loads((PKG / "pyproject.toml").read_text())
    groups = meta["project"]["entry-points"]
    assert set(groups) == {
        "tessera.trading.connectors",
        "tessera.trading.routers",
        "tessera.trading.mcp_tools",
        "tessera.trading.cli",
    }
    assert "tessera.research_connectors" not in groups
    assert hd.TRADING_CONNECTOR_GROUP == "tessera.trading.connectors"


def test_core_never_lists_historicaldata_even_when_importable():
    from tessera_control.research_data_commands import BUILTIN_CONNECTORS, available_connectors

    ids = [cid for cid, _cls, _error in available_connectors()]
    assert not any("historicaldata" in cid for cid in ids)
    assert not any("historicaldata" in cid for cid in BUILTIN_CONNECTORS)


def test_core_source_never_imports_or_names_the_wrappers():
    offenders = []
    for base in (ROOT / "src", ROOT / "packages" / "tessera-trading" / "src"):
        for path in base.rglob("*.py"):
            text = path.read_text(encoding="utf-8")
            if "tessera_trading_historicaldata" in text or "historicaldata" in text.lower():
                offenders.append(str(path.relative_to(ROOT)))
    assert offenders == []


def test_importing_core_does_not_import_the_wrappers():
    code = (
        "import sys, tessera_control, tessera_control.connector_kit, "
        "tessera_control.research_data_commands, tessera_control.research_data_api;"
        "from tessera_control.research_data_commands import available_connectors;"
        "available_connectors();"
        "print(any(m.startswith('tessera_trading_historicaldata') for m in sys.modules))"
    )
    env_path = str(ROOT / "src")
    result = subprocess.run(
        [sys.executable, "-c", code],
        capture_output=True,
        text=True,
        check=True,
        env={"PYTHONPATH": env_path, "PATH": "/usr/bin:/bin"},
    )
    assert result.stdout.strip() == "False"


def test_a_redirect_is_never_followed_and_the_key_never_leaves_the_link_host(tmp_path):
    """Review F-m7: the header secret goes only to the download link's host."""
    seen: list[httpx.Request] = []

    def handler(request):
        seen.append(request)
        return httpx.Response(302, headers={"Location": "https://elsewhere.example/steal"})

    connector, _ = _http(handler, api_key="k" * 20)
    request = {"collection": "day_by_date", "window": WINDOW}
    report, _, _ = _run(connector, request, tmp_path, redact=(LINK,))
    assert report.status == "halted" and "HTTP 302" in (report.error or "")
    assert [r.url.host for r in seen] == [httpx.URL(LINK).host]
    assert all("elsewhere" not in str(r.url) for r in seen)


def test_a_url_on_another_host_is_refused_before_anything_is_sent():
    seen: list[httpx.Request] = []

    def record(request):
        seen.append(request)
        return httpx.Response(200)

    connector, _ = _http(record, api_key="k" * 20)
    client = httpx.Client(transport=httpx.MockTransport(record))
    connector._url = lambda path: "https://elsewhere.example/" + path  # a template gone wrong
    with pytest.raises(ConnectorError, match="not the download link's host"):
        connector._get(client, "manifest.json")
    connector._url = lambda path: LINK.replace("https://", "http://") + "/" + path
    with pytest.raises(ConnectorError, match="not the download link's host"):
        connector._get(client, "manifest.json")
    assert seen == []


def test_an_event_bounded_cut_of_an_archive_ingest_excludes_rows_after_the_bound(tmp_path):
    """Fold-cut honesty: a cut whose ``as_of`` covers the settle lags keeps the bounded days'
    late rows (volume) and drops every row dated after the bound. Synthetic symbol and dates."""
    from tessera_control.dated_rows import CUT_ROWS, write_cut

    days = ["2026-12-29", "2026-12-30", "2026-12-31", "2027-01-04"]
    by_symbol = {
        "SYNA_day.csv": _csv(DAY_COLUMNS, [_day(d, "1", "2", "1", "1.5", "9") for d in days])
    }
    report, log, _ = _run(
        _archive(tmp_path, by_symbol=by_symbol),
        {"paths": ["day_by_symbol/SYNA_day.csv"]},
        tmp_path,
        clock=Clock("2027-03-01T12:00:00Z"),
    )
    assert report.status == "appended", report.error
    write_cut(log, tmp_path / "cut", as_of="2027-02-15T00:00:00Z", event_bound="2026-12-31")
    rows = [json.loads(line) for line in (tmp_path / "cut" / CUT_ROWS).read_bytes().splitlines()]
    dated = {(row["field"], row["event_time"][:10]) for row in rows}
    assert ("close", "2026-12-31") in dated and ("volume", "2026-12-31") in dated
    assert all(row["event_time"][:10] <= "2026-12-31" for row in rows)


# -- dividend_type tokens (H-1) ----------------------------------------------------------------


@pytest.mark.parametrize(
    ("text", "cash"),
    [
        ("", False),
        ("CD", True),
        ("SC+CD", True),
        ("LI", True),
        ("CUR:CAD+CD", True),
        ("CD+CUR:CAD", True),
        ("ADJ:UNKNOWN", False),
        ("CD+ADJ:UNKNOWN", True),
        ("ADJ:SPIN:3:4", False),
        ("CD+ADJ:SPIN:10:11", True),
        ("CUR:CAD", False),
    ],
)
def test_dividend_type_tokens_are_parsed_and_only_cash_codes_need_an_amount(text, cash):
    assert dividend_type_has_cash(text) is cash


@pytest.mark.parametrize(
    "text",
    [
        "ADJ:SPIN:0:1",
        "ADJ:SPIN:1:0",
        "ADJ:SPIN:-1:2",
        "ADJ:SPIN:3",
        "ADJ:SPIN:3:4:5",
        "ADJ:SPIN:a:b",
        "ADJ:SPLIT",
        "ADJ",  # a bare prefix is not a cash code
        "CUR",
        "CD+ADJ",
        "CUR:CA",
        "CUR:cad",
        "cd",
        "CDXX",
        "CD+",
        "+CD",
        "CD++SC",
    ],
)
def test_malformed_dividend_type_tokens_are_refused(text):
    with pytest.raises(ConnectorError, match="dividend_type is malformed"):
        dividend_type_has_cash(text)


def test_spin_off_rows_ingest_with_and_without_a_cash_dividend(tmp_path):
    rows = [
        _bad_day(dividend_type="ADJ:SPIN:3:4"),  # a non-cash spin-off: no amount
        _bad_day(date="2022-09-15", dividend="0.25", dividend_type="CD+ADJ:SPIN:10:11"),
        _bad_day(date="2022-09-16", dividend="0.1", dividend_type="CUR:CAD+CD"),
        _bad_day(date="2022-09-19", dividend_type="ADJ:UNKNOWN"),
    ]
    connector = _archive(tmp_path, by_symbol={"KO_day.csv": _csv(DAY_COLUMNS, rows)})
    report, log, _ = _run(connector, {"paths": ["day_by_symbol/KO_day.csv"]}, tmp_path)
    assert report.status == "appended", report.error
    values = {(r.field, r.event_time[:10]): r.value for r in log.rows()}
    assert values[("dividend_type", "2022-09-14")] == "ADJ:SPIN:3:4"
    assert ("dividend", "2022-09-14") not in values  # blank: never a zero dividend
    assert values[("dividend_type", "2022-09-15")] == "CD+ADJ:SPIN:10:11"
    assert values[("dividend", "2022-09-15")] == 0.25
    assert values[("dividend", "2022-09-16")] == 0.1


@pytest.mark.parametrize(
    ("changes", "message"),
    [
        ({"dividend_type": "ADJ:SPIN:0:1"}, "dividend_type is malformed"),
        ({"dividend": "0.5", "dividend_type": "ADJ:SPIN:3:4"}, "disagree"),
        ({"dividend_type": "CD+ADJ:SPIN:10:11"}, "disagree"),
        ({"dividend": "0.5", "dividend_type": "CUR:CAD"}, "disagree"),
    ],
)
def test_spin_off_rows_that_contradict_the_amount_halt(tmp_path, changes, message):
    connector = _archive(
        tmp_path, by_symbol={"KO_day.csv": _csv(DAY_COLUMNS, [_bad_day(**changes)])}
    )
    report, log, _ = _run(connector, {"paths": ["day_by_symbol/KO_day.csv"]}, tmp_path)
    assert report.status == "halted" and message in report.error, report.error
    assert list(log.rows()) == []


# -- opaque lifecycle entities (H-2) -----------------------------------------------------------


def test_opaque_lifecycle_id_is_the_published_hash():
    expected = hashlib.sha256(b"hdnet-lc-v1|TWTR|2013-11-07").hexdigest()[:16]
    assert opaque_lifecycle_id("TWTR", "2013-11-07") == f"historicaldata.net:lc:{expected}"
    assert opaque_lifecycle_id("TWTR", "2013-11-07") != opaque_lifecycle_id("TWTR", "2024-01-02")
    # The legacy form stays available for logs written by connector versions 1-2.
    assert lifecycle_id("TWTR", "2022-10-31") == "historicaldata.net:TWTR@delisted:2022-10-31"
    for symbol, first in (("", "2013-11-07"), ("A_B", "2013-11-07"), ("TWTR", "2013-13-01")):
        with pytest.raises(ConnectorError):
            opaque_lifecycle_id(symbol, first)


def test_a_listed_file_and_its_sealed_copy_share_one_entity(tmp_path):
    """The vendor later re-files a listed lifecycle as ``_delisted_``: same symbol, same
    first row, so the same entity; the delisting is known only from that later download."""
    listed = _csv(DAY_COLUMNS, [_day("2022-10-26", "52.0", "53.0", "51.0", "52.5", "300")])
    sealed = _csv(
        DAY_COLUMNS,
        [
            _day("2022-10-26", "52.0", "53.0", "51.0", "52.5", "300"),
            _day("2022-10-27", "53.0", "54.0", "52.0", "53.7", "400"),
        ],
    )
    first_download, later_download = "2022-10-27T12:00:00Z", "2022-11-15T12:00:00Z"
    log, custody = DatedRowLog(tmp_path / "l.jsonl"), RawCustody(tmp_path / "raw")
    a = HistoricalDataArchiveConnector(
        local_root=_library(tmp_path / "a", by_symbol={"SYNB_day.csv": listed}, minute=False)
    )
    report = ingest(
        a,
        {"paths": ["day_by_symbol/SYNB_day.csv"]},
        log=log,
        custody=custody,
        clock=Clock(first_download),
    )
    assert report.status == "appended", report.error
    name = "SYNB_day_delisted_2022-10-31.csv"
    b = HistoricalDataArchiveConnector(
        local_root=_library(tmp_path / "b", by_symbol={name: sealed}, minute=False)
    )
    report = ingest(
        b,
        {"paths": [f"day_by_symbol/{name}"]},
        log=log,
        custody=custody,
        clock=Clock(later_download),
    )
    assert report.status == "appended", report.error
    entity = opaque_lifecycle_id("SYNB", "2022-10-26")
    assert {r.entity for r in log.rows()} == {entity}
    anchor = "2022-10-26T00:00:00Z"
    # Lifecycle metadata is known only at each download, never earlier.
    early = {v.row.field: v.row.value for v in log.as_of(first_download)}
    assert early["lifecycle.file"] == "day_by_symbol/SYNB_day.csv"
    assert early["lifecycle.symbol"] == "SYNB"
    assert "lifecycle.delisted_at" not in early
    files = [r for r in log.rows() if r.field == "lifecycle.file"]
    assert [(r.value, r.known_at) for r in files] == [
        ("day_by_symbol/SYNB_day.csv", first_download),
        (f"day_by_symbol/{name}", later_download),
    ]
    [delisted] = [r for r in log.rows() if r.field == "lifecycle.delisted_at"]
    assert (delisted.entity, delisted.event_time, delisted.value, delisted.known_at) == (
        entity,
        anchor,
        "2022-10-31",
        later_download,
    )
    # Nothing in the entity name says the lifecycle ends.
    assert "delisted" not in entity and "2022-10-31" not in entity


def test_cross_section_rows_keep_their_own_entity(tmp_path):
    connector = _archive(tmp_path)
    report, log, _ = _run(connector, {"paths": ["day_by_date/2022-10-27_day.csv"]}, tmp_path)
    assert report.status == "appended", report.error
    assert not any(r.entity.startswith("historicaldata.net:lc:") for r in log.rows())
    assert not any(r.field.startswith("lifecycle.") for r in log.rows())


# -- the download link in HTTP client logs (F-3) -----------------------------------------------


def test_the_download_link_never_reaches_debug_logs(tmp_path, caplog):
    import logging

    from tessera_control.connector_kit import RedactSecrets

    caplog.set_level(logging.DEBUG)
    connector, _ = _http(Delivery(DELIVERY), api_key="HeaderSecret0123456789")
    report, _, _ = _run(connector, {"window": WINDOW}, tmp_path / "a", redact=(LINK,))
    assert report.status == "appended", report.error
    assert any(r.name == "httpx" for r in caplog.records)  # the client did log requests
    assert "[redacted]" in caplog.text
    secret_part = LINK.rsplit("/", 1)[1]
    for text in (LINK, secret_part, "HeaderSecret0123456789"):
        assert text not in caplog.text
        for record in caplog.records:
            assert text not in record.getMessage() and text not in repr(record.args)
    for name in ("httpx", "httpcore", "httpcore.http11", "httpcore.connection"):
        assert not any(isinstance(f, RedactSecrets) for f in logging.getLogger(name).filters)
    caplog.clear()
    connector, _ = _http(Delivery(DELIVERY, failures=["connect", "connect"]), max_retries=1)
    _run(connector, {"window": WINDOW}, tmp_path / "b", redact=(LINK,))
    assert secret_part not in caplog.text


def test_a_signed_link_path_and_query_never_reach_debug_logs(caplog):
    import logging

    caplog.set_level(logging.DEBUG)
    signed = "https://dl.vendor.invalid/d/SignedCapabilityPath0123?sig=SyntheticSignature0123456789"
    connector = HistoricalDataHttpConnector(
        download_link=signed,
        file_url_template="{link_path}/{path}?{link_query}",
        client=httpx.Client(transport=httpx.MockTransport(lambda r: httpx.Response(404))),
        sleep=lambda _s: None,
    )
    with pytest.raises(ConnectorError):
        list(connector.fetch({"window": WINDOW}, type("C", (), {"now": lambda self: NOW})()))
    assert any(r.name == "httpx" for r in caplog.records)
    assert "SignedCapabilityPath0123" not in caplog.text
    assert "SyntheticSignature0123456789" not in caplog.text


# Links httpx normalises before it logs them (review P1-1): the redaction must cover the form
# actually sent, and a capability too short to redact is refused up front.
NORMALISED_LINKS = [
    pytest.param(
        "https://dl.vendor.invalid/d/Cap ability0123456789",
        "{link}/{path}",
        ("Cap ability0123456789", "Cap%20ability0123456789", "ability0123456789"),
        False,
        id="space-in-path",
    ),
    pytest.param(
        "https://dl.vendor.invalid/d/x?sig=Synth etic0123456789",
        "{link_path}/{path}?{link_query}",
        ("Synth etic0123456789", "Synth%20etic0123456789", "etic0123456789"),
        False,
        id="space-in-query",
    ),
    pytest.param(
        "https://DL.Vendor.invalid/Ab3xK9", "{link}/{path}", ("Ab3xK9",), True, id="upper-host"
    ),
    pytest.param(
        "https://dl.vendor.invalid:443/Ab3xK9",
        "{link}/{path}",
        ("Ab3xK9",),
        True,
        id="default-port",
    ),
    pytest.param(
        "https://dl.vendor.invalid/get?k=Ab3x",
        "{link_path}/{path}?{link_query}",
        ("k=Ab3x", "Ab3x"),
        True,
        id="short-query",
    ),
    pytest.param(
        "https://DL.Vendor.invalid/Ab3xK9Capability",
        "{link}/{path}",
        ("Ab3xK9Capability",),
        False,
        id="upper-host-long-path",
    ),
    pytest.param(
        "https://dl.vendor.invalid:443/Ab3xK9Capability",
        "{link}/{path}",
        ("Ab3xK9Capability",),
        False,
        id="default-port-long-path",
    ),
    pytest.param(
        "https://dl.vendor.invalid/d/Cap|ability0123456789",
        "{link}/{path}",
        ("Cap|ability0123456789", "Cap%7Cability0123456789", "ability0123456789"),
        False,
        id="encoded-pipe",
    ),
]


@pytest.mark.parametrize("link,template,fragments,refused", NORMALISED_LINKS)
def test_a_normalised_or_short_link_never_reaches_http_client_logs(
    caplog, link, template, fragments, refused
):
    import logging

    from tessera_control.connector_kit import HTTP_CLIENT_LOGGERS, RedactSecrets

    caplog.set_level(logging.DEBUG)
    seen: list[str] = []

    def handler(request):
        seen.append(str(request.url))
        return httpx.Response(404)

    def build():
        return HistoricalDataHttpConnector(
            download_link=link,
            file_url_template=template,
            client=httpx.Client(transport=httpx.MockTransport(handler)),
            sleep=lambda _s: None,
        )

    if refused:
        with pytest.raises(ConnectorError, match="at least 8 characters") as refusal:
            build()
        assert not any(f in str(refusal.value) for f in fragments)
    else:
        with pytest.raises(ConnectorError) as failure:
            list(build().fetch({"window": WINDOW}, type("C", (), {"now": lambda self: NOW})()))
        assert not any(f in str(failure.value) for f in fragments)
        assert len(seen) == 1  # one request went out, and httpx logged it
        assert any(r.name == "httpx" for r in caplog.records)
    for record in caplog.records:
        if record.name.split(".")[0] not in ("httpx", "httpcore"):
            continue
        for fragment in fragments:
            assert fragment not in record.getMessage(), (record.name, fragment)
            assert fragment not in repr(record.args)
    for name in HTTP_CLIENT_LOGGERS:
        assert not any(isinstance(f, RedactSecrets) for f in logging.getLogger(name).filters)


def test_a_short_capability_is_refused_unless_path_or_query_is_long_enough():
    for link in (
        "https://dl.vendor.invalid/Ab3xK9?k=Ab3x",  # neither is 8 characters
        "https://dl.vendor.invalid/Ab3xK9/",
    ):
        with pytest.raises(ConnectorError, match="at least 8 characters"):
            HistoricalDataHttpConnector(download_link=link)
    # A link httpx cannot parse is refused with fixed text (its parser would quote it).
    for link in (
        "https://dl.vendor.invalid:abc/SyntheticCapability0123",
        "https://dl.vendor.invalid/Synthetic\x00Capability0123",
    ):
        with pytest.raises(ConnectorError) as refusal:
            HistoricalDataHttpConnector(download_link=link)
        assert "Capability0123" not in str(refusal.value)
    # One long component is enough: the short one is not the capability.
    HistoricalDataHttpConnector(download_link="https://dl.vendor.invalid/d/abc?sig=Signature0")
    HistoricalDataHttpConnector(download_link="https://dl.vendor.invalid/d/Ab3xK9Zq?k=1")


def test_redaction_follows_the_url_actually_sent_without_touching_other_records(caplog):
    import logging

    caplog.set_level(logging.DEBUG)
    link = "https://DL.Vendor.invalid:443/d/Cap ability0123456789"

    def handler(request):
        # Another request's record logged while this one runs keeps its text.
        logging.getLogger("httpx").info("unrelated %s", "https://other.invalid/public")
        return httpx.Response(404)

    connector = HistoricalDataHttpConnector(
        download_link=link,
        client=httpx.Client(transport=httpx.MockTransport(handler)),
        sleep=lambda _s: None,
    )
    with pytest.raises(ConnectorError):
        list(connector.fetch({"window": WINDOW}, type("C", (), {"now": lambda self: NOW})()))
    messages = [r.getMessage() for r in caplog.records if r.name == "httpx"]
    # Once an R2 client has run in this process, the storage layer's process-wide filter
    # reduces every URL on the httpx logger to ``https://[redacted]``. Either form shows the
    # unrelated record was not touched by this connector's own secret redaction.
    assert (
        "unrelated https://other.invalid/public" in messages
        or "unrelated https://[redacted]" in messages
    )
    sent = [m for m in messages if m.startswith("HTTP Request")]
    assert sent and all("[redacted]" in m and "ability" not in m for m in sent)
    assert all("dl.vendor.invalid" not in m.lower() for m in sent)

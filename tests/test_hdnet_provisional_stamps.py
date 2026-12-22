"""HistoricalData.net provisional stamps (WS-E): extra rows known at the bar close beside the
settled rows, which keep their exact bytes. Synthetic prices only."""

from __future__ import annotations

import hashlib
import json
import sys
from pathlib import Path

import pytest

SRC = Path(__file__).resolve().parents[1] / "packages" / "tessera-trading-historicaldata" / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from tessera_trading_historicaldata import (  # noqa: E402
    COVERAGE_START,
    HistoricalDataArchiveConnector,
    HistoricalDataHttpConnector,
)
from tessera_trading_historicaldata.hdnet import (  # noqa: E402
    DAY_COLUMNS,
    MINUTE_COLUMNS,
    PROVISIONAL,
    bar_observations,
)
from test_trading_historicaldata import KO_DAY, _csv, _day  # noqa: E402

from tessera_control.connector_kit import ConnectorError  # noqa: E402

PATH = "day_by_symbol/KO_day.csv"
LATE = "2026-11-25T12:00:00Z"
SPLIT_DAY = _csv(
    DAY_COLUMNS,
    [_day("2022-09-15", "60", "61", "59", "60.5", "100", dividend="0.44", kind="CD", split="1:3")],
)
# sha256 of the settled rows of KO_DAY downloaded at LATE, from release v0.152.1's parser.
SETTLED_SHA256 = "038cffa6eb612f9eda0482e928c0c708e21fd7227b440a4fca4d85c4cb201e2e"


def _observe(content=SPLIT_DAY, retrieved_at=LATE, path=PATH, **kwargs):
    return list(bar_observations(content, path=path, retrieved_at=retrieved_at, **kwargs))


def _split(rows):
    provisional = [r for r in rows if r.field.endswith(".provisional")]
    return [r for r in rows if r not in provisional], provisional


def _digest(rows) -> str:
    body = [
        [r.entity, r.field, r.event_time, r.value, r.dimension, r.source_known_at, r.attributes]
        for r in rows
    ]
    return hashlib.sha256(json.dumps(body, separators=(",", ":")).encode()).hexdigest()


def test_settled_rows_are_byte_identical_to_the_previous_release():
    settled, provisional = _split(_observe(KO_DAY))
    assert _digest(settled) == SETTLED_SHA256
    assert provisional


def test_every_provisional_row_copies_its_settled_row_and_is_known_at_the_close():
    settled, provisional = _split(_observe())
    assert {r.field for r in provisional} == {f"{name}.provisional" for name in PROVISIONAL}
    by_field = {r.field: r for r in settled}
    for row in provisional:
        twin = by_field[row.field.removesuffix(".provisional")]
        assert (row.entity, row.event_time, row.dimension, row.value) == (
            twin.entity,
            twin.event_time,
            twin.dimension,
            twin.value,
        )
        assert row.source_known_at == "2022-09-16T00:00:00Z"  # 20:00 EDT
        assert twin.source_known_at > row.source_known_at
        assert "basis" not in dict(twin.attributes)


def test_the_close_follows_new_york_winter_time():
    content = _csv(DAY_COLUMNS, [_day("2023-01-10", "60", "61", "59", "60.5", "100")])
    _, provisional = _split(_observe(content))
    assert {r.source_known_at for r in provisional} == {"2023-01-11T01:00:00Z"}


@pytest.mark.parametrize(
    ("retrieved_at", "basis"),
    [
        ("2022-09-16T00:00:00Z", "provisional_observed"),
        ("2022-09-17T12:00:00Z", "provisional_observed"),  # exactly 36 hours
        ("2022-09-17T12:00:01Z", "provisional_backfilled"),
        (LATE, "provisional_backfilled"),
    ],
)
def test_the_basis_follows_the_download_age(retrieved_at, basis):
    _, provisional = _split(_observe(retrieved_at=retrieved_at))
    assert {dict(r.attributes)["basis"] for r in provisional} == {basis}
    assert {r.source_known_at for r in provisional} == {"2022-09-16T00:00:00Z"}


def test_a_blank_cell_gives_no_provisional_row():
    content = _csv(DAY_COLUMNS, [_day("2022-09-15", "60", "61", "59", "60.5", "100")])
    _, provisional = _split(_observe(content))
    assert {r.field for r in provisional} == {"volume.provisional", "vwap.provisional"}


def test_a_minute_row_keeps_its_session_and_uses_its_own_close():
    row = ["2022-09-15 09:30:00", "60", "61", "59", "60.5", "9", "60.1", "3"]
    content = _csv(MINUTE_COLUMNS, [[*row, *[""] * 9, "reg"]])
    _, provisional = _split(_observe(content, path="minute_by_symbol/KO_minute.csv"))
    assert {r.source_known_at for r in provisional} == {"2022-09-15T13:31:00Z"}
    assert dict(provisional[0].attributes) == {"basis": "provisional_backfilled", "session": "reg"}
    assert provisional[0].attributes == tuple(sorted(provisional[0].attributes))


def test_a_row_before_the_coverage_start_is_refused():
    def content(day):
        return _csv(DAY_COLUMNS, [_day(day, "60", "61", "59", "60.5", "100")])

    with pytest.raises(ConnectorError, match="before the coverage start 2003-10-01"):
        _observe(content("2003-09-30"))
    # The window hides no bad row: the file itself is wrong.
    with pytest.raises(ConnectorError, match="coverage start"):
        _observe(content("2003-09-30"), window=("2004-01-01", "2004-12-31"))
    assert _observe(content("2003-10-01"))


def test_both_connectors_declare_the_coverage_start():
    assert HistoricalDataArchiveConnector.coverage_start == COVERAGE_START == "2003-10-01"
    assert HistoricalDataHttpConnector.coverage_start == COVERAGE_START

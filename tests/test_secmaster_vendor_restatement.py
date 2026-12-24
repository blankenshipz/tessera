"""A later vendor file replaces what an earlier one said about a lifecycle (S44).

``symbols.csv`` is normalized into a dated log twice; the resolver must answer from the latest
row of each lifecycle, blanks included, and an earlier ``as_of`` from the earlier one.
Synthetic rows only; no network.
"""

from __future__ import annotations

import json

import pytest
from secmaster_fixture import FILERS, _csv  # noqa: F401 - puts the packages on sys.path
from tessera_trading_historicaldata.hdnet import SYMBOLS_COLUMNS
from tessera_trading_securitymaster import security_id
from tessera_trading_securitymaster.master import SecurityMaster
from tessera_trading_securitymaster.vendor import symbols_facts

from tessera_control.connector_kit import ConnectorError
from tessera_control.dated_rows import DatedRowLog, NewObservation

FIRST, SECOND, THIRD = (f"2026-11-{day}T23:00:00Z" for day in (20, 21, 22))
BASE = {
    "symbol": "NEWN",
    "symbol_history": "OLDN:2004-01-02|NEWN:2012-06-01",
    "name": "Renamed Co",
    "type": "CS",
    "exchange": "NASDAQ",
    "status": "active",
    "cik": "3000004",
    "figi": "BBG000000004",
}
SID = security_id("OLDN:2004-01-02")


@pytest.fixture
def vendor(tmp_path):
    return DatedRowLog(tmp_path / "vendor.jsonl")


def _load(log, at, *, legacy=False, verified=False, **changes):
    """Ingest one download of a one-row file; ``legacy``: as connector version 3 wrote it."""
    row = BASE | changes
    content = _csv(SYMBOLS_COLUMNS, [[row.get(c, "") for c in SYMBOLS_COLUMNS]])
    facts = [
        f
        for f in symbols_facts(content, at, verified=verified)
        if not (legacy and f.field == "vendor.snapshot")
    ]
    log.append(
        [
            NewObservation(
                f.entity,
                f.field,
                f.event_time,
                f.source_known_at,
                "trading.secmaster.vendor",
                "0" * 64,
                value=f.value,
                dimension=f.dimension,
                attributes=f.attributes,
            )
            for f in facts
        ],
        recorded_at=at,
        late_arrival="keep_source",
    )


def _only(log, as_of=None):
    (security,) = SecurityMaster.from_logs(vendor=log, as_of=as_of).securities.values()
    return security


def _changes(security):
    return [(e.day, e.details) for e in security.events if e.kind == "ticker_change"]


def _tickers(security):
    return [(t.symbol, t.start, t.end) for t in security.tickers]


@pytest.mark.parametrize("legacy", [False, True])
def test_a_corrected_change_date_replaces_the_old_one(vendor, legacy):
    _load(vendor, FIRST, legacy=legacy)
    _load(vendor, SECOND, symbol_history="OLDN:2004-01-02|NEWN:2012-07-02")
    now = _only(vendor)
    change = {"from": "OLDN", "to": "NEWN"}
    assert _changes(now) == [("2012-07-02", change)]
    assert _tickers(now) == [("OLDN", "2004-01-02", "2012-07-01"), ("NEWN", "2012-07-02", None)]
    before = _only(vendor, as_of=FIRST)
    assert _changes(before) == [("2012-06-01", change)]
    assert now.security_id == before.security_id == SID


def test_a_blanked_cell_withdraws_the_fact(vendor):
    _load(vendor, FIRST)
    _load(vendor, SECOND, cik="", name="", figi="")
    now, before = _only(vendor), _only(vendor, as_of=FIRST)
    assert now.cik is None and now.name == "" and now.last.figi == ""
    assert before.cik.value == "0003000004" and before.name == "Renamed Co"


def test_a_withdrawn_history_leaves_no_ticker_change(vendor):
    _load(vendor, FIRST)
    _load(vendor, SECOND, symbol_history="")
    now = _only(vendor)
    assert _changes(now) == [] and [t.symbol for t in now.tickers] == ["NEWN"]
    assert now.security_id == SID


def test_a_start_corrected_to_a_later_day_moves_no_security_id(vendor):
    _load(vendor, FIRST)
    _load(vendor, SECOND, symbol_history="OLDX:2004-03-01|NEWN:2012-06-01", name="Renamed Corp")
    now = _only(vendor)
    assert now.security_id == SID and now.anchor == "OLDN:2004-01-02"
    assert _tickers(now)[0] == ("OLDX", "2004-03-01", "2012-05-31")
    assert now.start == "2004-03-01" and now.name == "Renamed Corp"


@pytest.mark.parametrize("first", ["OLDN:2003-12-01", "OLDX:2004-01-02"])
def test_an_earlier_start_or_another_first_symbol_that_day_moves_the_id(vendor, first):
    """The limit DESIGN.md states: the anchor is the earliest-dated row still visible."""
    _load(vendor, FIRST)
    _load(vendor, SECOND, symbol_history=f"{first}|NEWN:2012-06-01")
    assert _only(vendor).security_id == security_id(first) != SID
    assert _only(vendor, as_of=FIRST).security_id == SID


def test_a_value_that_comes_back_is_the_latest_again(vendor):
    _load(vendor, FIRST)
    _load(vendor, SECOND, cik="3000005")
    _load(vendor, THIRD)
    assert _only(vendor, as_of=SECOND).cik.value == "0003000005"
    assert _only(vendor).cik.value == "0003000004"


def test_a_log_without_snapshots_still_reads(vendor):
    _load(vendor, FIRST, legacy=True)
    security = _only(vendor)
    assert security.security_id == SID and security.cik.value == "0003000004"
    assert len(_changes(security)) == 1


def test_one_snapshot_key_per_lifecycle_and_no_new_row_for_an_equal_file(vendor):
    _load(vendor, FIRST)
    _load(vendor, SECOND)
    rows = [row for row in vendor.rows() if row.field == "vendor.snapshot"]
    assert len(rows) == 1 and json.loads(rows[0].value)["cik"] == "0003000004"
    _load(vendor, THIRD, symbol_history="OLDN:2003-12-01|NEWN:2012-06-01")
    rows = [row for row in vendor.rows() if row.field == "vendor.snapshot"]
    assert len({row.key for row in rows}) == 1 and len(rows) == 2


def test_an_unverified_restatement_is_not_high_confidence(vendor):
    _load(vendor, FIRST, verified=True)
    assert _only(vendor).vendor_confidence == "high"
    _load(vendor, SECOND, cik="")
    assert _only(vendor).vendor_confidence == "medium"


def test_a_row_too_long_for_one_value_is_refused(vendor):
    with pytest.raises(ConnectorError, match="longer than one stored value"):
        _load(vendor, FIRST, name="x" * 4090)


def test_the_length_limit_counts_characters_not_escapes():
    name = "\u00e9" * 2000
    content = _csv(SYMBOLS_COLUMNS, [[BASE.get(c, "") for c in SYMBOLS_COLUMNS]])
    content = content.replace(b"Renamed Co", name.encode())
    (snapshot,) = [f for f in symbols_facts(content, FIRST) if f.field == "vendor.snapshot"]
    assert json.loads(snapshot.value)["name"] == name

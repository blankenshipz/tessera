"""The adjustment basis: which download a day's ``adj_close`` belongs to, when a value that did not
change keeps the time it was first stored. Synthetic prices only."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

SRC = Path(__file__).resolve().parents[1] / "packages" / "tessera-trading-historicaldata" / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from tessera_trading_historicaldata import (  # noqa: E402
    HistoricalDataArchiveConnector,
    HistoricalDataHttpConnector,
    audit_corporate_actions,
    price_days,
    require_label_freezable,
)
from tessera_trading_historicaldata.hdnet import (  # noqa: E402
    DAY_COLUMNS,
    DELIVERY_FIELD,
    MINUTE_COLUMNS,
    bar_observations,
    opaque_lifecycle_id,
    parse_delivery,
)
from test_trading_historicaldata import Clock, _csv, _day, _library, _run  # noqa: E402

from tessera_control.connector_kit import ConnectorError, Observation  # noqa: E402

D1, D2, D3, D4 = "2026-06-01", "2026-06-02", "2026-06-03", "2026-06-04"
FIRST, SECOND, THIRD = (f"2026-06-0{n}T12:00:00Z" for n in (3, 4, 5))
KO = opaque_lifecycle_id("KO", D1)


def _bar(day, close="100", adj="100", **event):
    return _day(day, close, close, close, close, "9", (adj, adj, adj, adj, "9"), **event)


def _observe(*bars, at=FIRST, **options):
    content = _csv(DAY_COLUMNS, bars)
    return list(bar_observations(content, path="KO_day.csv", retrieved_at=at, **options))


def _delivery(rows):
    return [(r.event_time[:10], r.value, r.source_known_at) for r in rows if "delivery" in r.field]


def _sync(tmp_path, *deliveries):
    """Ingest each ``(download time, bars, window)`` into one log, as daily syncs do."""
    for number, (at, bars, window) in enumerate(deliveries):
        files = {"KO_day.csv": _csv(DAY_COLUMNS, bars)}
        root = _library(tmp_path / str(number), by_symbol=files, minute=False)
        request = {"paths": ["day_by_symbol/KO_day.csv"]}
        if window:
            request["window"] = {"start": window[0], "end": window[1]}
        connector = HistoricalDataArchiveConnector(local_root=root)
        report, log, _ = _run(connector, request, tmp_path, clock=Clock(at))
        assert report.status == "appended", report.error
    return log


def _bases(log, at):
    return {d.day: d.adj_download for d in price_days(log.as_of(at)) if d.lifecycle == KO}


# -- the row ---------------------------------------------------------------------------------


def test_a_daily_file_records_the_days_it_covered():
    [row] = _delivery(_observe(_bar(D1), _bar(D2), _bar(D3), at=SECOND))
    assert row == (D1, f"{D1}/{D3}@{SECOND}", SECOND)
    assert parse_delivery(row[1]) == (D1, D3, SECOND)


def test_the_range_is_what_was_stored_not_what_the_file_holds():
    bars = [_bar(D1), _bar(D2), _bar(D3), _bar(D4)]
    [row] = _delivery(_observe(*bars, at=THIRD, window=(D2, D3)))
    assert row[:2] == (D2, f"{D2}/{D3}@{THIRD}")
    # The unfinished last day is dropped, so it is not covered.
    [row] = _delivery(_observe(*bars, at=SECOND, unfinished="drop"))
    assert row[1] == f"{D1}/{D3}@{SECOND}"


def test_a_file_with_no_pair_of_days_or_of_minutes_writes_no_delivery_row():
    assert _delivery(_observe(_bar(D1))) == []
    minutes = [
        [f"{day} 09:30:00", "60", "61", "59", "60.5", "9", "60.1", "3", *[""] * 9, "reg"]
        for day in (D1, D2)
    ]
    content = _csv(MINUTE_COLUMNS, minutes)
    rows = bar_observations(content, path="KO_minute.csv", retrieved_at=FIRST)
    assert _delivery(rows) == []


@pytest.mark.parametrize(
    "value", [None, "", D1, f"{D1}/{D2}", f"{D1}/2026-13-01@{FIRST}", f"{D1}/{D2}@{D3}Z"]
)
def test_a_malformed_delivery_value_is_refused(value):
    row = Observation(KO, DELIVERY_FIELD, f"{D1}T00:00:00Z", value, "1d", FIRST)
    with pytest.raises((ConnectorError, ValueError)):
        price_days([row])


# -- the basis -------------------------------------------------------------------------------


def test_a_daily_re_download_makes_yesterday_and_today_comparable(tmp_path):
    log = _sync(
        tmp_path,
        (FIRST, [_bar(D1), _bar(D2)], None),
        (SECOND, [_bar(D1), _bar(D2), _bar(D3)], None),
    )
    stored = {r.event_time[:10]: r.known_at for r in log.rows() if r.field == "adj_close"}
    assert stored == {D1: FIRST, D2: FIRST, D3: SECOND}  # unchanged values are not re-appended
    assert _bases(log, SECOND) == dict.fromkeys((D1, D2, D3), SECOND)
    report = audit_corporate_actions(price_days(log.as_of(SECOND)))
    assert report.counts["ca_basis_mixed"] == 0 and report.is_clean(KO, D3)
    assert require_label_freezable(report, KO, D3, "2026-06-10") == "provisional"


def test_a_delivery_is_not_visible_before_its_download(tmp_path):
    log = _sync(
        tmp_path,
        (FIRST, [_bar(D1), _bar(D2)], None),
        (SECOND, [_bar(D1), _bar(D2), _bar(D3)], None),
    )
    assert _bases(log, FIRST) == {D1: FIRST, D2: FIRST}
    # At the close of D3 its price is public but its adjusted value is not.
    assert _bases(log, "2026-06-04T00:00:00Z") == {D1: FIRST, D2: FIRST, D3: None}


def test_a_windowed_sync_only_relates_the_days_it_covered(tmp_path):
    log = _sync(
        tmp_path,
        (FIRST, [_bar(D1), _bar(D2)], None),
        (THIRD, [_bar(D1), _bar(D2), _bar(D3), _bar(D4)], (D3, D4)),
    )
    assert _bases(log, THIRD) == {D1: FIRST, D2: FIRST, D3: THIRD, D4: THIRD}
    report = audit_corporate_actions(price_days(log.as_of(THIRD)))
    assert report.counts["ca_basis_mixed"] == 1  # D2 to D3
    assert report.is_clean(KO, D2) and report.is_clean(KO, D4) and not report.is_clean(KO, D3)


def test_a_repeated_range_with_new_values_is_a_new_basis(tmp_path):
    # The second download corrects only the earlier value: one key, the same range.
    log = _sync(
        tmp_path,
        (FIRST, [_bar(D1), _bar(D2, "50", "50", split="1:2")], None),
        (SECOND, [_bar(D1, "100", "50"), _bar(D2, "50", "50", split="1:2")], None),
    )
    assert _bases(log, FIRST) == {D1: FIRST, D2: FIRST}
    assert not audit_corporate_actions(price_days(log.as_of(FIRST))).is_clean(KO, D2)
    assert _bases(log, SECOND) == {D1: SECOND, D2: SECOND}
    assert audit_corporate_actions(price_days(log.as_of(SECOND))).is_clean(KO, D2)


def test_a_value_newer_than_the_covering_delivery_has_its_own_basis():
    # A one-day delivery leaves no row, but the value it changed says so itself.
    rows = [
        r for r in _observe(_bar(D1), _bar(D2)) if (r.event_time[:10], r.field) != (D2, "adj_close")
    ]
    rows += [
        r
        for r in _observe(_bar(D1), _bar(D2, adj="90"), at=THIRD, window=(D2, D2))
        if r.field == "adj_close"
    ]
    days = price_days(rows)
    assert [d.adj_download for d in days] == [FIRST, THIRD]
    assert audit_corporate_actions(days).counts["ca_basis_mixed"] == 1


def test_without_a_delivery_row_the_values_own_time_is_the_basis():
    rows = [r for r in _observe(_bar(D1), _bar(D2)) if r.field != DELIVERY_FIELD]
    assert [d.adj_download for d in price_days(rows)] == [FIRST, FIRST]


def test_both_connectors_say_that_their_rows_changed():
    # Version 4: delivery rows, and refusals that version 3 did not make.
    assert HistoricalDataArchiveConnector.connector_version == "4"
    assert HistoricalDataHttpConnector.connector_version == "4"

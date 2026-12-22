"""HistoricalData.net edge cases: delisted lifecycles, and when splits and dividends are known.

Synthetic rows in the published layout; helpers come from ``test_trading_historicaldata``.
"""

from __future__ import annotations

import json

import pytest
import test_trading_historicaldata as base
from tessera_trading_historicaldata.hdnet import (
    bar_observations,
    manifest_observations,
    opaque_lifecycle_id,
    parse_manifest,
)

from tessera_control.connector_kit import ConnectorError

DELISTED = "day_by_symbol/SYNC_day_delisted_2022-10-31.csv"


def _file(*rows):
    return base._csv(base.DAY_COLUMNS, rows)


def _bar(day, **changes):
    return base._day(day, "10.0", "11.0", "9.0", "10.5", "100", **changes)


def _observe(content, path="day_by_symbol/SYNC_day.csv", at="2023-06-01T00:00:00Z", **options):
    return list(bar_observations(content, path=path, retrieved_at=at, **options))


def _known(observations, day):
    return {
        o.field: o.source_known_at
        for o in observations
        if o.event_time == f"{day}T00:00:00Z" and not o.field.startswith("lifecycle.")
    }


# -- delisted lifecycles ----------------------------------------------------------------------


def test_a_delisting_is_stamped_on_the_first_row_and_known_only_at_download():
    rows = _observe(_file(_bar("2022-10-26"), _bar("2022-10-27")), DELISTED)
    [delisted] = [o for o in rows if o.field == "lifecycle.delisted_at"]
    assert delisted.value == "2022-10-31"
    assert delisted.event_time == "2022-10-26T00:00:00Z"
    assert delisted.source_known_at == "2023-06-01T00:00:00Z"
    # The prices themselves keep their own day: only the delisting is later knowledge.
    assert _known(rows, "2022-10-26")["close"] == "2022-10-27T00:00:00Z"


def test_a_delisting_date_after_the_last_bar_makes_no_bar():
    rows = _observe(_file(_bar("2022-10-27")), DELISTED)
    assert {o.event_time for o in rows} == {"2022-10-27T00:00:00Z"}


def test_a_listed_file_has_no_delisting_row():
    assert not [o for o in _observe(_file(_bar("2022-10-27"))) if "delisted" in o.field]


def test_a_file_sealed_later_keeps_its_entity_and_its_known_times():
    content = _file(_bar("2022-10-26"), _bar("2022-10-27"))
    listed, sealed = _observe(content), _observe(content, DELISTED)
    assert {o.entity for o in listed + sealed} == {opaque_lifecycle_id("SYNC", "2022-10-26")}
    bars = [[o for o in rows if not o.field.startswith("lifecycle.")] for rows in (listed, sealed)]
    assert bars[0] == bars[1]


def test_a_window_past_the_first_row_does_not_change_the_entity_or_lose_the_delisting():
    content = _file(_bar("2022-10-26"), _bar("2022-10-27"))
    rows = _observe(content, DELISTED, window=("2022-10-27", "2022-10-27"))
    assert {o.entity for o in rows} == {opaque_lifecycle_id("SYNC", "2022-10-26")}
    assert "lifecycle.delisted_at" in {o.field for o in rows}
    assert not _known(rows, "2022-10-26")


def test_a_reused_ticker_is_never_merged(tmp_path):
    files = {
        "SYNC_day_delisted_2015-03-31.csv": _file(_bar("2010-01-04"), _bar("2015-03-30")),
        "SYNC_day_delisted_2022-10-31.csv": _file(_bar("2018-06-01"), _bar("2022-10-28")),
        "SYNC_day.csv": _file(_bar("2024-01-02")),
    }
    connector = base._archive(tmp_path, by_symbol=files, minute=False)
    request = {"paths": [f"day_by_symbol/{name}" for name in files]}
    report, log, _ = base._run(connector, request, tmp_path)
    assert report.status == "appended", report.error
    closes = {}
    for row in log.rows():
        if row.field == "close":
            closes.setdefault(row.entity, []).append(row.event_time[:10])
    assert closes == {
        opaque_lifecycle_id("SYNC", "2010-01-04"): ["2010-01-04", "2015-03-30"],
        opaque_lifecycle_id("SYNC", "2018-06-01"): ["2018-06-01", "2022-10-28"],
        opaque_lifecycle_id("SYNC", "2024-01-02"): ["2024-01-02"],
    }
    ended = {r.entity: r.value for r in log.rows() if r.field == "lifecycle.delisted_at"}
    assert ended == {
        opaque_lifecycle_id("SYNC", "2010-01-04"): "2015-03-31",
        opaque_lifecycle_id("SYNC", "2018-06-01"): "2022-10-31",
    }


def _manifest(name, delisted):
    raw = base._manifest({name: b"x"}, "synthetic", **{f"entry:{name}": {"delisted": delisted}})
    return parse_manifest(raw, "day_by_date/manifest.json")


def test_a_manifests_delisted_list_is_known_at_download_on_the_cross_section_entity():
    rows = list(manifest_observations(_manifest("2022-10-27_day.csv", ["AAA", "B.WS"]), base.NOW))
    assert {(o.entity, o.field, o.event_time, o.source_known_at) for o in rows} == {
        (f"historicaldata.net:xs:{s}", "delisted_as_of", "2022-10-27T00:00:00Z", base.NOW)
        for s in ("AAA", "B.WS")
    }


def test_a_delisted_list_on_a_file_without_a_date_makes_no_row():
    assert not list(manifest_observations(_manifest("SYNC_day.csv", ["AAA"]), base.NOW))


@pytest.mark.parametrize("bad", ["AAA", ["A_B"], [""], [1], {"AAA": 1}])
def test_a_malformed_delisted_list_is_refused(bad):
    with pytest.raises(ConnectorError, match="malformed delisted list"):
        _manifest("2022-10-27_day.csv", bad)


# -- when splits and dividends are known ------------------------------------------------------


EVENT_DAY = "2022-09-15"  # EDT: the day ends at 00:00Z on the 16th
EVENT = _file(_bar(EVENT_DAY, dividend="0.44", kind="CD", split="1:4"))


def test_the_raw_price_is_known_at_day_end_while_the_split_is_not(tmp_path):
    connector = base._archive(tmp_path, by_symbol={"SYNC_day.csv": EVENT}, minute=False)
    report, log, _ = base._run(connector, {"paths": ["day_by_symbol/SYNC_day.csv"]}, tmp_path)
    assert report.status == "appended", report.error
    at_day_end = {v.row.field for v in log.as_of("2022-09-16T00:00:00Z")}
    assert {"open", "high", "low", "close"} <= at_day_end
    assert not at_day_end & {"split", "dividend", "dividend_type", "adj_close", "volume"}
    assert "close" not in {v.row.field for v in log.as_of("2022-09-15T23:59:59Z")}
    before = {v.row.field for v in log.as_of("2022-12-14T23:59:59Z")}
    after = {v.row.field for v in log.as_of("2022-12-15T00:00:00Z")}
    assert after - before == {"split", "dividend", "dividend_type"}


@pytest.mark.parametrize(
    ("downloaded", "event_known"),
    [
        ("2022-09-16T00:00:00Z", "2022-09-16T00:00:00Z"),  # exactly day end
        ("2022-10-01T12:00:00Z", "2022-10-01T12:00:00Z"),  # inside the 90 days: the download
        ("2022-12-14T23:59:59Z", "2022-12-14T23:59:59Z"),  # one second before they end
        ("2022-12-15T00:00:00Z", "2022-12-15T00:00:00Z"),
        ("2026-01-01T00:00:00Z", "2022-12-15T00:00:00Z"),  # later: day end + 90 days
    ],
)
def test_events_are_known_at_the_earlier_of_download_and_ninety_days(downloaded, event_known):
    known = _known(_observe(EVENT, at=downloaded), EVENT_DAY)
    assert {known[f] for f in ("split", "dividend", "dividend_type")} == {event_known}
    assert known["close"] == "2022-09-16T00:00:00Z"
    assert known["adj_close"] == downloaded
    assert min(known.values()) == "2022-09-16T00:00:00Z"  # nothing before the day ends


def test_a_download_before_day_end_never_yields_an_event():
    with pytest.raises(ConnectorError, match="unfinished bar"):
        _observe(EVENT, at="2022-09-15T23:59:59Z")
    dropped = _observe(EVENT, at="2022-09-15T23:59:59Z", unfinished="drop")
    assert not _known(dropped, EVENT_DAY)


@pytest.mark.parametrize(
    ("day", "ends"),
    [
        ("2022-03-11", "2022-03-12T01:00:00Z"),  # the last EST session before the change
        ("2022-03-14", "2022-03-15T00:00:00Z"),  # the first EDT session
        ("2022-11-04", "2022-11-05T00:00:00Z"),  # the last EDT session
        ("2022-11-07", "2022-11-08T01:00:00Z"),  # the first EST session
    ],
)
def test_the_day_ends_at_eight_in_new_york_across_clock_changes(day, ends):
    assert _known(_observe(_file(_bar(day))), day)["close"] == ends


def test_the_ninety_days_are_elapsed_time_across_a_clock_change():
    # Day end is 00:00Z (EDT); 90 days later New York is on EST and the instant is still 00:00Z.
    known = _known(_observe(EVENT, at="2026-01-01T00:00:00Z"), EVENT_DAY)
    assert known["split"] == "2022-12-15T00:00:00Z"


def test_blank_cells_make_no_row_and_zero_volume_does():
    rows = _observe(_file(base._day("2022-09-15", "1.0", "1.0", "1.0", "1.0", "0")))
    known = _known(rows, "2022-09-15")
    assert not known.keys() & {"dividend", "dividend_type", "split"}
    assert [o.value for o in rows if o.field == "volume"] == [0]


def test_an_event_on_a_day_without_a_trade_keeps_the_event_and_no_price():
    blank = ["2022-09-15", *[""] * 13, "0.44", "CD", "1:4"]
    known = _known(_observe(_file(blank), at="2026-01-01T00:00:00Z"), "2022-09-15")
    events = ("dividend", "dividend_type", "split")
    confirmed = dict.fromkeys(events, "2022-12-15T00:00:00Z")  # day end + 90 days
    provisional = dict.fromkeys((f"{f}.provisional" for f in events), "2022-09-16T00:00:00Z")
    assert not known.keys() & {"open", "high", "low", "close", "vwap", "vwap.provisional"}
    assert not [f for f in known if f.startswith("adj_")]
    assert known == confirmed | provisional  # exactly these: no price or quantity row


@pytest.mark.parametrize(
    ("changes", "message"),
    [
        ({"dividend": "0.44"}, "disagree"),
        ({"kind": "CD"}, "disagree"),
        ({"dividend": "0.44", "kind": "ADJ:UNKNOWN"}, "disagree"),
        ({"dividend": "0", "kind": "CD"}, "finite and not negative"),
        ({"split": "4"}, "split must be from:to"),
        ({"split": "1:4+"}, "split must be from:to"),
    ],
)
def test_inconsistent_event_cells_are_refused(changes, message):
    with pytest.raises(ConnectorError, match=message):
        _observe(_file(_bar("2022-09-15", **changes)))


# -- the price-only delisting rule at its boundary ---------------------------------------------


@pytest.mark.parametrize("sessions", [1, 5, 260])
def test_a_series_is_a_disappearance_from_exactly_missing_sessions(sessions):
    from tessera_trading.delisting import PriceOnlyDelistingPolicy, load_price_only_policy

    policy = PriceOnlyDelistingPolicy(
        policy_id="synthetic", disappearance_return=-1.0, missing_sessions=sessions
    )
    assert policy.final_return(0) is None  # still trading on the last session
    assert policy.final_return(sessions - 1) is None
    assert policy.final_return(sessions) == -1.0
    assert load_price_only_policy(policy.canonical_bytes()) == policy
    assert json.loads(policy.canonical_bytes())["missing_sessions"] == sessions


@pytest.mark.parametrize("change", [{"missing_sessions": 261}, {"disappearance_return": -1.01}])
def test_price_only_bounds_are_closed(change):
    from tessera_trading.delisting import PriceOnlyDelistingPolicy

    values = {"policy_id": "synthetic", "disappearance_return": 0.0, "missing_sessions": 260}
    assert PriceOnlyDelistingPolicy(**values).final_return(260) == 0.0
    with pytest.raises(ValueError):
        PriceOnlyDelistingPolicy(**(values | change))

"""The market state: definitions, point-in-time reads and missing values. All data is made up."""

from __future__ import annotations

import json
import math
import random
import statistics
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta

import pytest
from tessera_trading_marketstate import (
    FEATURES,
    MARKET_FEATURES,
    REASONS,
    MarketStateRefused,
    NormalisationRule,
    OverlapRule,
    ReturnTable,
    SeriesRule,
    StateConfig,
    average_correlation,
    build_state,
    build_states,
    compare_windows,
    normalise_states,
)
from tessera_trading_panel import SessionStamp, SynthSpec, session_return, synthesize

SERIES = {
    "fred:DGS10": 4.0,
    "fred:DGS2": 3.0,
    "fred:VIXCLS": 15.0,
    "fred:VXVCLS": 17.0,
    "fred:BAA10Y": 2.0,
}
NAMES = [f"N{number}" for number in range(8)]


def weekdays(count, start=date(2024, 1, 2)):
    days = []
    while len(days) < count:
        if start.weekday() < 5:
            days.append(start)
        start += timedelta(days=1)
    return days


def close_known(day):
    """01:00 UTC on the next day."""
    return datetime.combine(day, datetime.min.time(), UTC) + timedelta(hours=25)


def macro(entity, day, value, known=None):
    """A row in the FRED connector's shape; by default it is known at 06:00 UTC the next day."""
    known = known or datetime.combine(day, datetime.min.time(), UTC) + timedelta(hours=30)
    return {
        "entity": entity,
        "field": "value",
        "event_time": f"{day}T00:00:00Z",
        "value": value,
        "known_at": known.isoformat().replace("+00:00", "Z"),
    }


def ret(name, day, value, known=None):
    known = known or close_known(day)
    return {
        "entity": name,
        "field": "return",
        "event_time": f"{day}T00:00:00Z",
        "value": value,
        "known_at": known.isoformat().replace("+00:00", "Z"),
    }


DAYS = weekdays(90)


def make_table(days=DAYS, names=NAMES, extra=(), drop=(), **options):
    rng = random.Random(5)
    rows = []
    for day in days:
        shared = rng.gauss(0, 0.01)
        for name in names:
            value = shared + rng.gauss(0, 0.01)
            if (name, day) not in drop:
                rows.append(ret(name, day, value))
    stamps = tuple(SessionStamp(str(day), close_known(day)) for day in days)
    return ReturnTable(stamps, (*rows, *extra), **options)


def make_macro(days=DAYS, without=()):
    rng = random.Random(9)
    return [
        macro(entity, day, round(level + rng.gauss(0, 0.1), 2))
        for entity, level in SERIES.items()
        if entity not in without
        for day in days
    ]


TABLE, MACRO = make_table(), make_macro()
NOW = close_known(DAYS[79])


def item(state, feature):
    return next(found for found in state.features if found.feature == feature)


# -- definitions -----------------------------------------------------------------------------


def test_every_feature_matches_its_definition():
    state = build_state(TABLE, MACRO, as_of=NOW)
    assert state.session == str(DAYS[79]) and state.available == FEATURES
    window = [str(day) for day in DAYS[20:80]]
    by_name = {name: [] for name in NAMES}
    for row in TABLE.rows:
        if row.event_time[:10] in window:
            by_name[row.entity].append(row.value)
    market = [statistics.fmean(day) for day in zip(*by_name.values(), strict=True)]
    values = state.values
    close = pytest.approx
    assert values["market_volatility_20"] == close(statistics.stdev(market[-20:]))
    assert values["market_volatility_60"] == close(statistics.stdev(market))
    assert values["return_dispersion"] == close(
        statistics.stdev([row[-1] for row in by_name.values()])
    )
    assert values["market_return_60"] == close(math.prod(1 + r for r in market) - 1)
    assert values["momentum_return_60"] == close(
        statistics.fmean(math.prod(1 + r for r in row) - 1 for row in by_name.values())
    )
    # The rows for the session's own day are published after its decision, so the day before.
    published = {(row["entity"], row["event_time"][:10]): row["value"] for row in MACRO}
    before = str(DAYS[78])
    assert values["treasury_10y"] == published["fred:DGS10", before]
    assert values["treasury_slope_10y_2y"] == (
        published["fred:DGS10", before] - published["fred:DGS2", before]
    )
    assert (
        values["vix_slope"] == published["fred:VXVCLS", before] - published["fred:VIXCLS", before]
    )


def test_average_correlation_equals_the_mean_over_pairs():
    rng = random.Random(1)
    rows = [[rng.gauss(0, 1) + 0.1 * t for t in range(30)] for _ in range(6)]
    pairs = [statistics.correlation(rows[i], rows[j]) for i in range(6) for j in range(i + 1, 6)]
    assert average_correlation(rows) == pytest.approx(statistics.fmean(pairs), abs=1e-12)
    assert average_correlation([*rows, [0.1] * 30]) == average_correlation(rows)
    assert average_correlation([rows[0], [0.1] * 30]) is None


def test_a_given_market_series_replaces_the_equal_weight_mean():
    extra = [ret("market", day, 0.001) for day in DAYS]
    state = build_state(make_table(extra=extra, market_entity="market"), as_of=NOW)
    assert state.values["market_volatility_60"] == pytest.approx(0, abs=1e-15)
    assert state.values["market_return_60"] == pytest.approx(1.001**60 - 1)
    assert state.names == len(NAMES)
    plain = build_state(TABLE, as_of=NOW)
    assert state.values["return_dispersion"] == plain.values["return_dispersion"]


def test_features_and_series_are_configurable():
    config = StateConfig(features=("treasury_10y",), treasury_10y=SeriesRule("x:TEN"))
    state = build_state(TABLE, [macro("x:TEN", DAYS[78], 7)], as_of=NOW, config=config)
    assert state.values == {"treasury_10y": 7.0}
    assert state.config_digest != StateConfig().digest


# -- no lookahead ----------------------------------------------------------------------------


def test_future_macro_rows_and_revisions_change_nothing():
    known = [row for row in MACRO if row["known_at"] <= NOW.isoformat().replace("+00:00", "Z")]
    before = build_state(TABLE, known, as_of=NOW)
    later = NOW + timedelta(seconds=1)
    revised = [macro(entity, day, 99.0, later) for entity in SERIES for day in DAYS[:80]]
    after = build_state(TABLE, [*MACRO, *revised], as_of=NOW)
    assert after.canonical_bytes() == before.canonical_bytes()
    # The revision counts from its own known_at on.
    assert build_state(TABLE, [*MACRO, *revised], as_of=later).values["treasury_10y"] == 99.0


def test_a_series_first_published_later_does_not_even_change_the_reason():
    without = [row for row in MACRO if row["entity"] != "fred:VIXCLS"]
    future = macro("fred:VIXCLS", DAYS[78], 15.0, NOW + timedelta(days=1))
    before = build_state(TABLE, without, as_of=NOW)
    assert before.missing["vix_level"] == "absent"
    after = build_state(TABLE, [*without, future], as_of=NOW)
    assert after.canonical_bytes() == before.canonical_bytes()


def test_a_known_revision_is_used_and_a_retraction_removes_the_value():
    day, known = DAYS[78], NOW - timedelta(hours=1)
    revised = build_state(TABLE, [*MACRO, macro("fred:DGS10", day, 5.5, known)], as_of=NOW)
    assert revised.values["treasury_10y"] == 5.5
    gone = {**macro("fred:DGS10", day, None, known), "retracted": True}
    state = build_state(TABLE, [*MACRO, gone], as_of=NOW)
    assert item(state, "treasury_10y").sources[0].observed == str(DAYS[77])


def test_future_and_revised_returns_in_a_table_change_nothing():
    before = build_state(make_table(DAYS[:80]), as_of=NOW)
    later = NOW + timedelta(seconds=1)
    revised = [ret(name, day, 0.5, later) for name in NAMES for day in DAYS[:80]]
    table = make_table(extra=revised)
    assert build_state(table, as_of=NOW).canonical_bytes() == before.canonical_bytes()
    assert build_state(table, as_of=later).values["market_return_60"] > 1


@pytest.fixture(scope="module")
def panel():
    return synthesize(SynthSpec(seed=3, sessions=100, names=16, start="2024-01-02"))


def test_future_panel_rows_change_nothing(panel):
    session = panel.sessions[75]
    moment = panel.decision_time(session)
    before = build_state(panel.truncated(session), MACRO, as_of=moment)
    assert build_state(panel, MACRO, as_of=moment) == before
    assert set(before.available) == set(FEATURES)
    # Restate every past close just after the decision.
    restated = [
        {**row.to_json(), "value": row.value * 3, "release": 9, "known_at": _after(moment)}
        for row in panel.rows
        if row.field == "close" and row.event_time[:10] <= session
    ]
    changed = panel.with_rows(restated[::2])
    assert build_state(changed, MACRO, as_of=moment).canonical_bytes() == before.canonical_bytes()
    later = build_state(changed, MACRO, as_of=moment + timedelta(seconds=1))
    assert later.values["return_dispersion"] != before.values["return_dispersion"]


def _after(moment):
    return (moment + timedelta(seconds=1)).isoformat().replace("+00:00", "Z")


def test_panel_returns_are_the_panels_total_returns(panel):
    session = panel.sessions[75]
    state = build_state(panel, as_of=panel.decision_time(session))
    view = panel.view(session)
    found = [session_return(view, name) for name in view.rows.entities("close", session)]
    values = [r.value for r in found if r is not None and r.adjacent]
    assert state.names == len(values)
    assert state.values["return_dispersion"] == pytest.approx(statistics.stdev(values))
    assert state.data_label == "synthetic"
    assert dict(state.skipped_returns)["spans_halt"] == 1


def test_unsettled_events_are_reported_and_not_used_as_returns():
    strict = synthesize(SynthSpec(seed=3, sessions=80, names=16, replay_policy="strict_settled"))
    state = build_state(strict, as_of=strict.stamps[-1].decision_time)
    assert dict(state.skipped_returns)["events_unsettled"] > 0
    assert state.names == 0 and state.missing["return_dispersion"] == "not_yet_known"


# -- missing and stale values ----------------------------------------------------------------


@pytest.mark.parametrize(
    ("series", "features"),
    [
        ("fred:VIXCLS", {"vix_level", "vix_slope"}),
        ("fred:VXVCLS", {"vix_slope"}),
        ("fred:BAA10Y", {"credit_spread"}),
        ("fred:DGS2", {"treasury_2y", "treasury_slope_10y_2y"}),
    ],
)
def test_a_missing_series_is_reported_and_never_filled(series, features):
    state = build_state(TABLE, make_macro(without=(series,)), as_of=NOW)
    assert state.missing == dict.fromkeys(features, "absent")
    assert state.missing_series == {series: "absent"}
    assert all(state.values[name] is None for name in features)
    assert set(state.available) == set(FEATURES) - features
    text = json.loads(state.canonical_bytes())
    assert text["missing_series"] == {series: "absent"}
    assert text["missing"] == dict.fromkeys(features, "absent")


def test_a_stale_series_is_reported_with_its_age_and_not_carried_forward():
    old = [r for r in MACRO if r["entity"] != "fred:DGS10" or r["event_time"] < str(DAYS[60])]
    state = build_state(TABLE, old, as_of=NOW)
    found = item(state, "treasury_10y")
    assert (found.value, found.reason, found.optional) == (None, "stale", False)
    assert found.sources[0].observed == str(DAYS[59]) and found.sources[0].age_days > 10
    assert state.missing["treasury_slope_10y_2y"] == "stale"
    assert "treasury_2y" in state.available
    patient = StateConfig(treasury_10y=SeriesRule("fred:DGS10", 60))
    assert build_state(TABLE, old, as_of=NOW, config=patient).values["treasury_10y"] is not None


def test_the_age_limit_is_inclusive_and_counts_from_the_observed_day():
    config = StateConfig(features=("vix_level",), vix=SeriesRule("fred:VIXCLS", 3))
    row = [macro("fred:VIXCLS", date(2024, 4, 1), 20.0)]
    edge = datetime(2024, 4, 4, tzinfo=UTC)
    table = make_table()
    assert build_state(table, row, as_of=edge, config=config).values == {"vix_level": 20.0}
    late = build_state(table, row, as_of=edge + timedelta(seconds=1), config=config)
    assert late.missing == {"vix_level": "stale"}


def test_fred_missing_marks_are_skipped_within_the_age_limit_only():
    config = StateConfig(features=("vix_level",))
    marks = [macro("fred:VIXCLS", day, None) for day in DAYS[:79]]
    state = build_state(TABLE, marks, as_of=NOW, config=config)
    assert state.missing == {"vix_level": "absent"}
    day = DAYS[77]
    rows = [*(m for m in marks if m["event_time"][:10] != str(day)), macro("fred:VIXCLS", day, 20)]
    found = item(build_state(TABLE, rows, as_of=NOW, config=config), "vix_level")
    assert found.value == 20 and found.sources[0].observed == str(day)


def test_a_slope_never_mixes_two_days():
    rows = [
        macro("fred:DGS10", DAYS[78], 5.0),
        macro("fred:DGS10", DAYS[77], 4.0),
        macro("fred:DGS2", DAYS[77], 3.0),
    ]
    state = build_state(TABLE, rows, as_of=NOW)
    assert state.values["treasury_10y"] == 5.0
    assert state.values["treasury_slope_10y_2y"] == 1.0
    apart = build_state(TABLE, [rows[0], rows[2]], as_of=NOW)
    assert apart.missing["treasury_slope_10y_2y"] == "no_common_day"
    assert "fred:DGS10" not in apart.missing_series


def test_a_stale_common_day_does_not_make_a_fresh_series_stale():
    # Each series has a number for one of the last two days; the day they share is long past.
    rows = [
        macro("fred:DGS10", DAYS[78], 5.0),
        macro("fred:DGS2", DAYS[77], 3.0),
        *(macro(name, DAYS[50], 4.0) for name in ("fred:DGS10", "fred:DGS2")),
    ]
    state = build_state(TABLE, rows, as_of=NOW)
    assert state.values["treasury_10y"] == 5.0 and state.values["treasury_2y"] == 3.0
    slope = item(state, "treasury_slope_10y_2y")
    assert (slope.value, slope.reason) == (None, "common_day_stale")
    assert slope.reason in REASONS
    assert [use.reason for use in slope.sources] == [None, None]
    assert [use.observed for use in slope.sources] == [str(DAYS[78]), str(DAYS[77])]
    assert not {"fred:DGS10", "fred:DGS2"} & set(state.missing_series)


def test_no_macro_rows_at_all_leaves_the_market_features():
    state = build_state(TABLE, as_of=NOW)
    assert state.available == MARKET_FEATURES
    assert set(state.missing_series) == set(SERIES)


# -- market edge cases -----------------------------------------------------------------------


def test_a_short_window_is_missing_and_not_computed_from_fewer_sessions():
    state = build_state(TABLE, as_of=close_known(DAYS[19]))
    assert state.values["market_volatility_20"] is not None
    long = ("market_volatility_60", "average_correlation_60", "market_return_60")
    assert {state.missing[name] for name in long} == {"insufficient_history"}
    assert item(state, "market_return_60").sources[0].count == 20
    earlier = build_state(TABLE, as_of=close_known(DAYS[18]))
    assert earlier.missing["market_volatility_20"] == "insufficient_history"


def test_unknown_sparse_and_missing_sessions_have_their_own_reasons():
    last = {(name, DAYS[79]) for name in NAMES}
    state = build_state(make_table(drop=last), as_of=NOW)
    assert {state.missing[name] for name in MARKET_FEATURES} == {"not_yet_known"}
    few = build_state(make_table(drop=set(sorted(last)[2:])), as_of=NOW)
    assert {few.missing[name] for name in MARKET_FEATURES} == {"too_few_names"}
    hole = build_state(make_table(drop={(name, DAYS[70]) for name in NAMES}), as_of=NOW)
    assert hole.missing["market_volatility_20"] == "gap"
    assert hole.values["return_dispersion"] is not None


def test_a_supplied_market_series_has_its_own_reasons():
    def missing(market):
        table = make_table(extra=[ret("market", *row) for row in market], market_entity="market")
        state = build_state(table, as_of=NOW)
        assert state.values["return_dispersion"] is not None
        names = ("market_volatility_20", "market_volatility_60", "market_return_60")
        return {state.missing.get(name) for name in names}

    full = [(day, 0.001) for day in DAYS[:80]]
    late = (DAYS[79], 0.001, NOW + timedelta(seconds=1))
    assert missing(full[:-1]) == {"not_yet_known"}
    assert missing([*full[:-1], late]) == {"not_yet_known"}
    # Known, but only before the window.
    assert missing(full[:5]) == {"not_yet_known"}
    assert missing([]) == {"absent"}
    assert missing([late]) == {"absent"}  # saying more would disclose the future row
    assert missing([(day, None) for day in DAYS[:80]]) == {"absent"}
    assert missing(full[:70] + full[71:]) == {"gap"}


@pytest.mark.parametrize("name", ["N3", "market"])
def test_a_second_return_for_a_name_and_day_is_refused_in_either_order(name):
    # The dimension differs, so neither row revises the other.
    first = ret(name, DAYS[79], 0.01)
    second = {**first, "value": 0.02, "dimension": "1d"}
    for pair in ([first, second], [second, first]):
        table = make_table(drop={(name, DAYS[79])}, extra=pair, market_entity="market")
        with pytest.raises(MarketStateRefused, match=f"{name} has two rows") as refused:
            build_state(table, as_of=NOW)
        assert refused.value.code == "return_ambiguous"
    # A second row that is not known yet is not disclosed.
    later = {**second, "known_at": _after(NOW)}
    table = make_table(drop={(name, DAYS[79])}, extra=[first, later], market_entity="market")
    assert build_state(table, as_of=NOW).values["return_dispersion"] is not None


def test_a_return_on_a_day_missing_from_the_calendar_is_counted():
    # The window is the 60 sessions from DAYS[19] (DAYS[70] is not a session) to DAYS[79].
    calendar = [day for day in DAYS if day != DAYS[70]]
    plain = build_state(make_table(calendar), as_of=NOW)
    assert plain.skipped_returns == ()
    inside = [ret("N0", DAYS[70], 0.5), ret("market", DAYS[70], 0.5)]
    ignored = [
        ret("N1", DAYS[70], None),
        ret("N2", DAYS[70], 0.5, NOW + timedelta(seconds=1)),
        ret("N0", DAYS[18] - timedelta(days=30), 0.5),
        ret("N0", DAYS[79] + timedelta(days=1), 0.5, NOW),
    ]
    assert build_state(make_table(calendar, extra=ignored), as_of=NOW) == plain
    table = make_table(calendar, extra=[*inside, *ignored])
    state = build_state(table, as_of=NOW)
    assert state.skipped_returns == (("session_unknown", 2),)
    assert state.values == plain.values
    assert json.loads(state.canonical_bytes())["skipped_returns"] == {"session_unknown": 2}
    # It is still counted when the market's own return is given.
    named = make_table(calendar, extra=inside, market_entity="market")
    assert build_state(named, as_of=NOW).skipped_returns == (("session_unknown", 2),)


@pytest.mark.parametrize("name", ["N3", "market"])
def test_a_return_that_is_not_at_midnight_is_refused(name):
    row = {**ret(name, DAYS[79], 0.01), "event_time": f"{DAYS[79]}T21:00:00Z"}
    with pytest.raises(MarketStateRefused) as refused:
        make_table(drop={(name, DAYS[79])}, extra=[row], market_entity="market")
    assert refused.value.code == "return_time_invalid"


def test_constant_names_do_not_count_towards_an_average_correlation():
    flat = NAMES[4:]
    rows = [
        ret(row.entity, date.fromisoformat(row.event_time[:10]), row.value)
        if row.entity not in flat
        else ret(row.entity, date.fromisoformat(row.event_time[:10]), 0.0)
        for row in TABLE.rows
    ]
    table = ReturnTable(TABLE.stamps, tuple(rows))
    found = item(build_state(table, as_of=NOW), "average_correlation_60")
    assert (found.value, found.reason, found.sources[0].count) == (None, "too_few_names", 4)
    fewer = build_state(table, as_of=NOW, config=StateConfig(min_names=4))
    assert item(fewer, "average_correlation_60").value is not None
    assert item(fewer, "average_correlation_60").sources[0].count == 4
    assert item(fewer, "momentum_return_60").sources[0].count == len(NAMES)


@pytest.mark.parametrize("size", [1e200, 1e10, 10**400])
def test_returns_too_large_to_compute_with_are_refused(size):
    # Squares overflow with 1e200, and sixty compounded sessions of 1e10 are infinite.
    rows = tuple(ret(n, day, size if i % 2 else 0) for i, n in enumerate(NAMES) for day in DAYS)
    with pytest.raises(MarketStateRefused) as refused:
        build_state(ReturnTable(TABLE.stamps, rows), as_of=NOW)
    assert refused.value.code == "value_invalid"


def test_macro_values_too_large_to_compute_with_are_refused():
    rows = [macro("fred:DGS10", DAYS[78], 1.7e308), macro("fred:DGS2", DAYS[78], -1.7e308)]
    with pytest.raises(MarketStateRefused, match="value_invalid"):
        build_state(TABLE, rows, as_of=NOW)
    config = StateConfig(features=("treasury_10y",))
    rows = [macro("fred:DGS10", day, 1e200 * (i % 3)) for i, day in enumerate(DAYS)]
    wild = build_states(TABLE, rows, config=config)
    with pytest.raises(MarketStateRefused, match="value_invalid"):
        normalise_states(wild, NormalisationRule(min_observations=5))


def test_market_features_go_stale_when_the_sessions_end():
    state = build_state(TABLE, as_of=close_known(DAYS[-1]) + timedelta(days=8))
    assert {state.missing[name] for name in MARKET_FEATURES} == {"stale"}


def test_constant_returns():
    rows = tuple(ret(name, day, 0.01) for name in NAMES for day in DAYS)
    state = build_state(ReturnTable(TABLE.stamps, rows), as_of=NOW)
    assert state.values["return_dispersion"] == pytest.approx(0, abs=1e-15)
    assert state.missing["average_correlation_60"] == "too_few_names"


def test_refusals_carry_codes():
    cases = {
        "no_session": lambda: build_state(TABLE, as_of="2020-01-01T00:00:00Z"),
        "time_malformed": lambda: build_state(TABLE, as_of="2024-04-01"),
        "time_naive": lambda: build_state(TABLE, as_of=datetime(2024, 4, 1)),
        "session_unknown": lambda: build_states(TABLE, sessions=["2024-01-06"]),
        "parameter_invalid": lambda: StateConfig(features=("gold",)),
        "sessions_unordered": lambda: ReturnTable(TABLE.stamps[::-1], ()),
        "return_invalid": lambda: build_state(
            make_table(extra=[ret("Z", DAYS[79], -1.5)]), as_of=NOW
        ),
        "value_invalid": lambda: build_state(TABLE, [macro("fred:DGS2", DAYS[78], "4")], as_of=NOW),
        "release_ambiguous": lambda: build_state(
            TABLE, [*MACRO, macro("fred:DGS10", DAYS[78], 1.0)], as_of=NOW
        ),
        "series_ambiguous": lambda: build_state(
            TABLE, [*MACRO, {**macro("fred:DGS10", DAYS[78], 1.0), "dimension": "1d"}], as_of=NOW
        ),
    }
    for code, call in cases.items():
        with pytest.raises(MarketStateRefused) as refused:
            call()
        assert refused.value.code == code


@pytest.mark.parametrize("name", ["treasury_10y", "treasury_2y", "vix", "vix_3m", "credit_spread"])
@pytest.mark.parametrize("value", ["fred:VIXCLS", None, ("fred:VIXCLS", 10)])
def test_a_series_setting_of_the_wrong_type_is_refused(name, value):
    with pytest.raises(MarketStateRefused, match=f"{name} must be a SeriesRule") as refused:
        StateConfig(**{name: value})
    assert refused.value.code == "parameter_invalid"


@pytest.mark.parametrize("count", [1, 2])
def test_stamps_of_the_wrong_type_are_refused(count):
    for stamps in ([str(day) for day in DAYS[:count]], [*TABLE.stamps[:count], str(DAYS[count])]):
        with pytest.raises(MarketStateRefused) as refused:
            ReturnTable(tuple(stamps), ())
        assert refused.value.code == "parameter_invalid"


# -- series of states ------------------------------------------------------------------------


@pytest.fixture(scope="module")
def states():
    return build_states(TABLE, MACRO)


def test_states_are_deterministic_and_independent_of_row_order(states):
    rng = random.Random(2)
    rows, series = list(TABLE.rows), list(MACRO)
    rng.shuffle(rows)
    rng.shuffle(series)
    again = build_states(ReturnTable(TABLE.stamps, tuple(rows)), iter(series))
    assert [s.canonical_bytes() for s in again] == [s.canonical_bytes() for s in states]
    assert states[79] == build_state(TABLE, MACRO, as_of=NOW)
    assert len({state.digest for state in states}) == len(states)


@pytest.mark.parametrize("window", [None, 12])
def test_normalisation_reads_earlier_states_only(states, window):
    rule = NormalisationRule(window=window, min_observations=10)
    full = normalise_states(states, rule)
    assert normalise_states(states[:80], rule) == full[:80]
    past = [s.values["treasury_10y"] for s in states[:79]]
    past = [value for value in past if value is not None][-(window or 1000) :]
    expected = (states[79].values["treasury_10y"] - statistics.fmean(past)) / statistics.stdev(past)
    assert full[79].values["treasury_10y"] == pytest.approx(expected)
    json.loads(full[79].canonical_bytes())


def test_normalisation_reports_what_it_cannot_scale():
    flat = [macro("fred:DGS10", day, 4.1) for day in DAYS]
    found = normalise_states(build_states(TABLE, flat), NormalisationRule(min_observations=10))
    assert found[5].missing["treasury_10y"] == "insufficient_history"
    assert found[50].missing["treasury_10y"] == "constant"
    assert found[50].missing["vix_level"] == "absent"
    assert found[50].values["treasury_10y"] is None


def test_normalisation_refuses_unordered_and_mixed_states(states):
    with pytest.raises(MarketStateRefused, match="states_unordered"):
        normalise_states(states[::-1])
    other = build_state(TABLE, as_of=NOW, config=StateConfig(min_names=3))
    with pytest.raises(MarketStateRefused, match="config_mismatch"):
        normalise_states([states[70], other])
    named = make_table(extra=[ret("m", day, 0.0) for day in DAYS], market_entity="m")
    with pytest.raises(MarketStateRefused, match="config_mismatch"):
        normalise_states([states[70], build_state(named, as_of=NOW)])
    labelled = build_state(make_table(label="synthetic"), as_of=NOW)
    with pytest.raises(MarketStateRefused, match="label_mismatch"):
        normalise_states([states[70], labelled])


def renamed_table(name):
    """``TABLE`` with its returns under another field."""
    return ReturnTable(
        TABLE.stamps, tuple(replace(row, field=name) for row in TABLE.rows), field=name
    )


def panel_under(policy):
    return synthesize(SynthSpec(seed=3, sessions=80, names=14, replay_policy=policy))


@pytest.mark.parametrize(
    ("first", "second", "definitions"),
    [
        (
            lambda: TABLE,
            lambda: renamed_table("excess_return"),
            ("table:return", "table:excess_return"),
        ),
        (
            lambda: panel_under("provisional_all"),
            lambda: panel_under("strict_settled"),
            ("panel:provisional_all", "panel:strict_settled"),
        ),
    ],
    ids=["field", "replay_policy"],
)
def test_states_of_different_kinds_of_returns_are_refused(first, second, definitions):
    sources = first(), second()
    days = [stamp.session for stamp in sources[0].stamps[:30]]
    assert days == [stamp.session for stamp in sources[1].stamps[:30]]
    raw = [build_states(source, sessions=days) for source in sources]
    rule = NormalisationRule(min_observations=5)
    scaled = [normalise_states(states, rule) for states in raw]
    for one, other in (raw, scaled):
        # Only the kind of returns differs.
        assert one[-1].config_digest == other[-1].config_digest
        assert one[-1].data_label == other[-1].data_label
        assert (one[-1].returns_definition, other[-1].returns_definition) == definitions
        assert json.loads(one[-1].canonical_bytes())["returns_definition"] == definitions[0]
        assert one[-1].definition_digest != other[-1].definition_digest
        mixed = [*one[:20], *other[20:]]
        with pytest.raises(MarketStateRefused) as refused:
            compare_windows(mixed, OverlapRule(10, 0.95))
        assert refused.value.code == "config_mismatch"
    with pytest.raises(MarketStateRefused, match="config_mismatch"):
        normalise_states([*raw[0][:20], *raw[1][20:]])


def test_a_panel_and_a_table_are_different_kinds_of_returns():
    panel = panel_under("provisional_all")
    table = ReturnTable(panel.stamps, (), label=panel.label)
    states = [
        build_state(source, as_of=panel.stamps[-1].decision_time) for source in (panel, table)
    ]
    assert states[0].definition_digest != states[1].definition_digest


def test_a_normalised_state_says_how_it_was_defined():
    raw = build_states(make_table(label="synthetic"), MACRO, sessions=[str(d) for d in DAYS[60:]])
    rule = NormalisationRule(window=20, min_observations=10)
    scaled = normalise_states(raw, rule)[-1]
    assert (scaled.data_label, scaled.config_digest) == ("synthetic", raw[-1].config_digest)
    payload = json.loads(scaled.canonical_bytes())
    assert payload["normalisation"] == {"window": 20, "min_observations": 10}
    assert payload["data_label"] == "synthetic"
    assert payload["config_digest"] == raw[-1].config_digest
    other = normalise_states(raw, NormalisationRule(min_observations=10))[-1]
    digests = {raw[-1].definition_digest, scaled.definition_digest, other.definition_digest}
    assert len(digests) == 3


def test_a_macro_row_not_dated_midnight_is_refused():
    odd = {**macro("fred:DGS10", DAYS[78], 5.0), "event_time": f"{DAYS[78]}T12:00:00Z"}
    with pytest.raises(MarketStateRefused) as refused:
        build_state(TABLE, [*MACRO, odd], as_of=NOW)
    assert refused.value.code == "series_time_invalid"


def test_a_second_macro_value_for_one_day_is_refused():
    other = {**macro("fred:DGS10", DAYS[78], 5.0), "dimension": "other"}
    with pytest.raises(MarketStateRefused) as refused:
        build_state(TABLE, [*MACRO, other], as_of=NOW)
    assert refused.value.code == "series_ambiguous"

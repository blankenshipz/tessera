"""The feature table joining the S19 panel to S20's feature rows. Synthetic rows only."""

from __future__ import annotations

import math
import re
import sys
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

_PACKAGES = Path(__file__).resolve().parents[1] / "packages"
for _name in ("panel", "historicaldata", "forecast", "strategy"):
    _src = str(_PACKAGES / f"tessera-trading-{_name}" / "src")
    if _src not in sys.path:
        sys.path.insert(0, _src)

from tessera_trading_forecast.baselines import (  # noqa: E402
    FEATURE_HISTORY,
    PRICE_FEATURES,
    training_rows,
)
from tessera_trading_panel import (  # noqa: E402
    PitRow,
    SynthSpec,
    build_labels,
    synthesize,
    universe_at,
    with_future_events,
)
from tessera_trading_strategy import feature_table  # noqa: E402
from tessera_trading_strategy.errors import StrategyError  # noqa: E402
from tessera_trading_strategy.feature_table import build_feature_table, fixed_utc  # noqa: E402

COUNT = 270
FIRST = 258  # the first decision session of the shared table
FIXED = re.compile(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z")
SECOND = timedelta(seconds=1)


@pytest.fixture(scope="module")
def panel():
    spec = SynthSpec(seed=7, start="2010-01-04", sessions=COUNT, names=14, universe_size=14)
    return synthesize(spec)


@pytest.fixture(scope="module")
def decisions(panel):
    return panel.sessions[FIRST:]


@pytest.fixture(scope="module")
def table(panel, decisions):
    return build_feature_table(panel, decisions)


def _features(table, as_of):
    return {row.instrument: row.features for row in table.rows if row.as_of == as_of}


def _entity(panel, kind, **match):
    for event in panel.truth["events"]:
        if event["kind"] == kind and all(event[k] == v for k, v in match.items()):
            return event["entity"]
    raise AssertionError(f"no planted {kind}")


def _restate(panel, entity, field, index, known_index, value):
    day = f"{panel.sessions[index]}T00:00:00Z"
    held = max(r.release for r in panel.rows if r.key == (entity, field, day, "1d"))
    known = panel.stamps[known_index].decision_time
    return panel.with_rows([PitRow(entity, field, day, known, value, "1d", held + 1)])


def test_every_row_has_exactly_the_20_price_features(table):
    assert len(PRICE_FEATURES) == 20
    assert table.rows
    assert all(set(row.features) == set(PRICE_FEATURES) for row in table.rows)
    keys = [(row.as_of, row.instrument) for row in table.rows]
    assert keys == sorted(set(keys))


def test_features_are_those_of_the_raw_prices_across_a_split(panel, decisions, table):
    entity, session = _entity(panel, "split", split="1:2"), decisions[0]
    view = panel.view(session)

    def raw(field, index):
        return view.number(entity, field, panel.sessions[index])

    row = _features(table, fixed_utc(view.decision_time))[entity]
    close = raw("close", FIRST)
    assert row["ret_1"] == pytest.approx(close / raw("close", FIRST - 1) - 1)
    assert row["ret_252"] == pytest.approx(2 * close / raw("close", FIRST - 252) - 1)
    assert row["range_1"] == pytest.approx((raw("high", FIRST) - raw("low", FIRST)) / close)
    dollars = [raw("close", i) * raw("volume.provisional", i) for i in range(FIRST - 20, FIRST + 1)]
    assert row["rel_volume_1_21"] == pytest.approx(dollars[-1] / math.fsum(dollars) * 21)


def test_a_label_trains_only_from_its_available_at(panel, decisions, table):
    session = decisions[0]
    as_of = fixed_utc(panel.decision_time(session))
    labels = {label.entity: label for label in build_labels(panel, session).labels}
    rows = [row for row in table.rows if row.as_of == as_of and row.label is not None]
    assert rows
    for row in rows:
        label = labels[row.instrument]
        assert row.label == label.value
        assert row.label_known_at == fixed_utc(label.available_at)
        assert row not in training_rows(table.rows, fixed_utc(label.available_at - SECOND))
        assert row in training_rows(table.rows, row.label_known_at)


def test_times_have_one_fixed_width(table):
    times = [row.as_of for row in table.rows]
    times += [row.label_known_at for row in table.rows if row.label_known_at is not None]
    assert all(FIXED.fullmatch(text) for text in times)


def test_fixed_utc_refuses_what_it_would_have_to_round():
    moment = datetime(2010, 1, 5, 1, tzinfo=UTC)
    assert fixed_utc(moment) == "2010-01-05T01:00:00Z"
    for bad in (moment + timedelta(microseconds=1), moment.replace(tzinfo=None)):
        with pytest.raises(StrategyError) as error:
            fixed_utc(bad)
        assert error.value.code == feature_table.TIME_NOT_WHOLE_SECONDS


def test_nothing_after_a_session_changes_its_features(panel, decisions, table):
    for session in (decisions[0], decisions[5]):
        as_of = fixed_utc(panel.decision_time(session))
        cut = build_feature_table(panel.truncated(session), [session])
        shaken = build_feature_table(with_future_events(panel, session), [session])
        expected = _features(table, as_of)
        assert expected
        assert _features(cut, as_of) == expected
        assert _features(shaken, as_of) == expected
        # The cut panel does not hold the label's window, and says so.
        assert cut.labels_pending == (session,)
        assert all(row.label is None for row in cut.rows)


def test_a_restatement_counts_from_when_it_was_known(panel, decisions, table):
    """Also checks the incremental history: a table of one session starts from nothing."""
    entity, known = _entity(panel, "split", split="1:2"), FIRST + 4
    low = panel.view(decisions[0]).number(entity, "low", panel.sessions[FIRST - 30])
    restated = _restate(panel, entity, "close", FIRST - 30, known, low)
    swept = build_feature_table(restated, decisions)
    for index, session in enumerate(decisions, start=FIRST):
        as_of = fixed_utc(panel.decision_time(session))
        found = _features(swept, as_of)
        assert found == _features(build_feature_table(restated, [session]), as_of)
        assert (found[entity] == _features(table, as_of)[entity]) == (index < known)


def test_short_histories_are_listed(panel, decisions, table):
    late = _entity(panel, "listing")
    first = panel.index(
        next(e["first_session"] for e in panel.truth["events"] if e["kind"] == "listing")
    )
    listed = {(item.session, item.entity): item for item in table.insufficient_history}
    for index, session in enumerate(decisions, start=FIRST):
        item = listed[(session, late)]
        # The listing day has no return, so it is not a session of history.
        assert (item.sessions, item.needed) == (index - first, FEATURE_HISTORY)
        assert item.code == "insufficient_history"
    assert late not in {row.instrument for row in table.rows}


def test_history_starts_counting_at_the_252nd_return(panel):
    entity = _entity(panel, "split", split="1:2")
    # Session 0 has no return, so session 252 is the first with 252 of them.
    found = build_feature_table(panel, panel.sessions[251:253])
    assert [i.sessions for i in found.insufficient_history if i.entity == entity] == [251]
    assert [r.as_of for r in found.rows if r.instrument == entity] == [
        fixed_utc(panel.stamps[252].decision_time)
    ]


def test_every_member_has_a_row_or_a_reason(panel, decisions, table):
    for session in decisions:
        as_of = fixed_utc(panel.decision_time(session))
        members = universe_at(panel.view(session), feature_table.rule_for(panel, None)).names
        found = [row.instrument for row in table.rows if row.as_of == as_of]
        found += [item.entity for item in table.insufficient_history if item.session == session]
        found += [item.entity for item in table.refused if item.session == session]
        assert sorted(found) == sorted(members)
    assert table.labels_pending == decisions[-2:]


def test_a_name_with_unusable_data_is_refused_by_name(panel, decisions):
    entity, session = _entity(panel, "split", split="1:2"), decisions[0]
    day = f"{panel.sessions[FIRST - 10]}T00:00:00Z"
    without = replace(
        panel,
        rows=tuple(r for r in panel.rows if r.key != (entity, "volume.provisional", day, "1d")),
    )
    broken = _restate(panel, entity, "low", FIRST - 10, FIRST, 1e9)
    for changed, code in (
        (without, feature_table.FEATURE_INPUT_MISSING),
        (broken, feature_table.PRICE_INVALID),
    ):
        found = build_feature_table(changed, [session])
        assert [(item.entity, item.code) for item in found.refused] == [(entity, code)]
        assert entity not in {row.instrument for row in found.rows}


@pytest.mark.parametrize("policy", ["strict_settled", "provisional_events"])
def test_a_policy_without_same_day_volume_is_refused(panel, decisions, policy):
    with pytest.raises(StrategyError) as error:
        build_feature_table(replace(panel, replay_policy=policy), decisions[:1])
    assert error.value.code == feature_table.FEATURE_POLICY_UNSUPPORTED

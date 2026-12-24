"""Trading snapshots: change attribution, the exploitation gap and the margin proposal."""

from __future__ import annotations

import copy
import itertools
import math
import random
import sys
from pathlib import Path

import pytest

sys.path.insert(
    0,
    str(Path(__file__).resolve().parents[1] / "packages" / "tessera-trading-snapshot" / "src"),
)

from tessera_trading_snapshot import (  # noqa: E402
    ORDER,
    SnapshotRefused,
    attribute_change,
    exploitation_gap,
    freeze,
    propose_margin,
)
from tessera_trading_snapshot import attribution as attribution_module  # noqa: E402

BEFORE, NOW = "2024-03-07T21:00:00Z", "2024-03-08T21:00:00Z"


def _code(call, *args, **kwargs) -> str:
    with pytest.raises(SnapshotRefused) as error:
        call(*args, **kwargs)
    return error.value.code


# -- attribution --------------------------------------------------------------------------


def _row(entity, event_time, known_at, value, **extra):
    return {
        "entity": entity,
        "event_time": event_time,
        "known_at": known_at,
        "value": value,
        **extra,
    }


OLD = _row("X", "2024-03-06", "2024-03-06T21:00:00Z", 1.0)
REVISED = _row("X", "2024-03-06", "2024-03-08T12:00:00Z", 4.0)
ARRIVED = _row("X", "2024-03-08", "2024-03-08T20:00:00Z", 10.0)
FUTURE = _row("X", "2024-03-06", "2024-03-09T00:00:00Z", 777.0)


def _total(inputs, weight):
    return weight * math.fsum(item["value"] for item in inputs)


def _split(rows, forecast=_total, weights=(1.0, 1.0), **changes):
    options = {
        "previous_snapshot": freeze(rows, as_of=BEFORE),
        "current_snapshot": freeze(rows, as_of=NOW),
        "previous_weights": weights[0],
        "current_weights": weights[1],
        "revision_threshold": 1.0,
        **changes,
    }
    return attribute_change(forecast, **options)


def _terms(result, component="forecast"):
    return tuple(result["terms"][name][component] for name in ORDER)


def test_each_cause_lands_in_its_own_term():
    assert _terms(_split([OLD, ARRIVED])) == (10.0, 0.0, 0.0)
    assert _terms(_split([OLD, REVISED])) == (0.0, 3.0, 0.0)
    assert _terms(_split([OLD], weights=(1.0, 3.0))) == (0.0, 0.0, 2.0)
    result = _split([OLD, REVISED, ARRIVED], weights=(1.0, 2.0))
    assert _terms(result) == (10.0, 3.0, 14.0)
    assert result["total_change"] == {"forecast": 27.0} and result["residual"] == {"forecast": 0.0}
    assert result["new_inputs"] == [{"entity": "X", "event_time": "2024-03-08"}]
    assert result["revised_inputs"] == [{"entity": "X", "event_time": "2024-03-06"}]


def test_the_order_is_fixed_new_data_then_revisions_then_weights():
    def product(inputs, weight):
        return weight * math.prod(item["value"] for item in inputs)

    result = _split([OLD, REVISED, ARRIVED], product, (1.0, 2.0))
    assert result["order"] == ["new_data", "revisions", "weight_updates"]
    # 1 -> 1*10 -> 4*10 -> 2*4*10. Revisions first would have given 3, 36 and 40.
    assert _terms(result) == (9.0, 30.0, 40.0)


def test_terms_add_up_for_awkward_floats_and_vectors():
    rng = random.Random(11)
    for _ in range(50):
        rows = [
            {**row, "value": rng.uniform(-1, 1) * 10 ** rng.randint(-12, 12)}
            for row in (OLD, REVISED, ARRIVED)
        ]

        def forecast(inputs, weight):
            values = [item["value"] for item in inputs]
            return {"a": math.fsum(values) * weight, "b": math.tanh(values[0]) + weight}

        result = _split(rows, forecast, (rng.random(), rng.random()))
        for name in ("a", "b"):
            terms = math.fsum(_terms(result, name))
            assert terms + result["residual"][name] == pytest.approx(
                result["total_change"][name], rel=1e-15, abs=0
            )
            largest = max(map(abs, (*_terms(result, name), result["total_change"][name])))
            assert abs(result["residual"][name]) <= 1e-14 * max(largest, 1.0)


def test_later_revisions_change_nothing():
    rows = [OLD, REVISED, ARRIVED]
    assert _split([*rows, FUTURE]) == _split(rows)


def test_a_key_that_arrived_and_was_revised_in_between_is_all_new_data():
    again = _row("X", "2024-03-08", "2024-03-08T20:30:00Z", 11.0)
    result = _split([OLD, ARRIVED, again])
    assert _terms(result) == (11.0, 0.0, 0.0) and result["revised_inputs"] == []


def test_a_withdrawn_value_is_a_revision():
    closed = {**OLD, "known_to": "2024-03-08T09:00:00Z"}
    result = _split([closed, ARRIVED])
    assert _terms(result) == (10.0, -1.0, 0.0)
    assert result["withdrawn_inputs"] == [{"entity": "X", "event_time": "2024-03-06"}]


def test_time_passing_counts_with_new_data_and_a_re_release_with_revisions():
    def oldest(inputs, _):
        return max(item["age_seconds"] for item in inputs)

    assert _terms(_split([OLD], oldest)) == (86400.0, 0.0, 0.0)
    same_value = {**REVISED, "value": 1.0}
    aged = 86400.0
    assert _terms(_split([OLD, same_value], oldest)) == (aged, 9 * 3600.0 - 2 * aged, 0.0)


def test_a_forecast_that_does_not_repeat_is_refused():
    counter = itertools.count()
    assert _code(_split, [OLD], lambda inputs, weight: next(counter)) == "forecast_not_repeatable"

    def updates_itself(inputs, weights):
        weights[0] += 1
        return weights[0]

    assert _code(_split, [OLD], updates_itself, ([0], [0])) == "forecast_not_repeatable"


def test_every_state_is_checked_for_repeatability():
    noise = itertools.count()

    def noisy_with_new_weights(inputs, weight):
        return weight + (next(noise) if weight == 2.0 else 0)

    assert _code(_split, [OLD], noisy_with_new_weights, (1.0, 2.0)) == "forecast_not_repeatable"


def test_flags_are_descriptive_and_the_threshold_required():
    calm = _split([OLD, REVISED, ARRIVED], revision_threshold=3.0)
    assert calm["flags"] == {
        "revision_effect_large": False,
        "weight_effect_exceeds_new_data": False,
    }
    loud = _split([OLD, REVISED, ARRIVED], weights=(1.0, 2.0), revision_threshold=2.9)
    assert loud["flags"] == {
        "revision_effect_large": True,
        "weight_effect_exceeds_new_data": True,
    }
    assert _code(_split, [OLD], revision_threshold=None) == "parameter_missing"
    assert _code(_split, [OLD], revision_threshold=-1) == "parameter_invalid"


def test_snapshots_must_be_sealed_in_order_and_give_one_shape():
    earlier, later = freeze([OLD], as_of=BEFORE), freeze([OLD], as_of=NOW)
    swapped = {"previous_snapshot": later, "current_snapshot": earlier}
    assert _code(_split, [OLD], **swapped) == "snapshot_order_invalid"
    edited = copy.deepcopy(later)
    edited["inputs"][0]["value"] = 2.0
    assert _code(_split, [OLD], current_snapshot=edited) == "snapshot_invalid"
    naive = freeze([{**OLD, "known_at": "2024-03-06T21:00:00"}], as_of="2024-03-07T21:00:00")
    assert _code(_split, [OLD], previous_snapshot=naive) == "time_mixed"
    assert _code(_split, [OLD, ARRIVED], lambda inputs, _: [1.0] * len(inputs)) == (
        "forecast_shape_changed"
    )


def test_snapshots_with_other_settings_are_refused():
    def frozen(as_of, **settings):
        return freeze([OLD, ARRIVED], as_of=as_of, **settings)

    def split(before, now):
        return _split([OLD], previous_snapshot=before, current_snapshot=now)

    recorded = {"delays": {"X": 60}}
    same = split(frozen(BEFORE, **recorded), frozen(NOW, **recorded))
    assert same["withdrawn_inputs"] == [] and _terms(same) == (10.0, 0.0, 0.0)
    for before, now in (
        (recorded, {"delays": {"X": 61}}),
        (recorded, {}),
        ({}, recorded),
        ({"delays": {"X": 60, "Z": 1}}, recorded),
        ({}, {"cut_time": "2024-03-08T20:30:00Z"}),
    ):
        assert _code(split, frozen(BEFORE, **before), frozen(NOW, **now)) == (
            "snapshot_settings_differ"
        )
    # An entity that is new in the current snapshot brings its delay with it.
    rows = [OLD, {**ARRIVED, "entity": "Y"}]
    grown = split(
        freeze(rows, as_of=BEFORE, **recorded), freeze(rows, as_of=NOW, delays={"X": 60, "Y": 0})
    )
    assert grown["new_inputs"] == [{"entity": "Y", "event_time": "2024-03-08"}]


def test_snapshot_classes_must_agree():
    def split(previous, current):
        return _split([OLD], previous_evidence_class=previous, current_evidence_class=current)

    assert "evidence_class" not in split(None, None)
    assert split("live", "live")["evidence_class"] == "live"
    assert _code(split, "live", "replay") == "mixed_evidence_class"
    assert _code(split, "live", None) == "evidence_class_missing"
    assert _code(split, None, "live") == "evidence_class_missing"
    assert _code(split, "paper", "paper") == "evidence_class_invalid"


def test_terms_that_do_not_add_up_are_refused(monkeypatch):
    # Floating-point differences always add up within the bound, so one is skewed here.
    real, calls = attribution_module.difference, itertools.count()

    def skewed(later, earlier):
        off = 1e-9 if next(calls) == 0 else 0.0
        return {name: value + off for name, value in real(later, earlier).items()}

    monkeypatch.setattr(attribution_module, "difference", skewed)
    assert _code(_split, [OLD, REVISED, ARRIVED]) == "split_not_additive"


# -- exploitation gap ---------------------------------------------------------------------


def _periods(*numbers):
    return [
        {
            "period": f"2024-01-{day:02d}",
            "predicted_return": predicted,
            "realized_return": realized,
            "disagreement": disagreement,
        }
        for day, (predicted, realized, disagreement) in enumerate(numbers, start=1)
    ]


def _gap(periods, **changes):
    options = {
        "floor": 0.5,
        "persistence": 3,
        "min_predicted_return": 0.0,
        "correlation_threshold": 0.8,
        "min_periods": 3,
        **changes,
    }
    return exploitation_gap(periods, **options)


def test_the_ratio_is_realized_over_predicted():
    result = _gap(_periods((0.02, 0.01, 1), (0.04, 0.05, 2), (0.0, 0.01, 3), (-0.02, -0.04, 4)))
    assert [p["ratio"] for p in result["periods"]] == [0.5, 1.25, None, None]
    assert result["periods_with_ratio"] == 2
    # Only the two periods with a ratio: all four would give 0.03 / 0.04.
    assert result["total_ratio"] == pytest.approx(0.06 / 0.06)
    assert result["periods"][0]["gap"] == pytest.approx(0.01)
    small = _gap(_periods((0.02, 0.01, 1), (0.04, 0.05, 2)), min_predicted_return=0.02)
    assert [p["ratio"] for p in small["periods"]] == [None, 1.25]
    assert small["total_ratio"] == pytest.approx(1.25)
    # Periods too small one by one do not become defined by being added up.
    tiny = _gap(_periods((0.02, 0.01, 1), (0.02, 0.01, 2)), min_predicted_return=0.03)
    assert tiny["total_ratio"] is None


def test_stuck_needs_a_current_run_as_long_as_the_persistence():
    low, fine, undefined = (0.02, 0.002, 1), (0.02, 0.02, 1), (0.0, 0.002, 1)

    def stuck(*periods, **changes):
        return _gap(_periods(*periods), **changes)["flags"]["stuck_below_floor"]

    assert stuck(fine, low, low, low) is True
    assert stuck(fine, low, low) is False
    assert stuck(low, low, low, fine) is False
    assert stuck(low, low, undefined, low) is True  # skipped, neither extends nor ends the run
    assert stuck(low, low, undefined) is None  # two ratios cannot show three in a row
    assert stuck(low, low, persistence=2) is True
    recovered = _gap(_periods(low, low, low, fine))
    assert recovered["longest_run_below_floor"] == 3 and recovered["current_run_below_floor"] == 0
    at_floor = (0.02, 0.01, 1)
    assert stuck(at_floor, at_floor, at_floor) is False


def test_the_gap_is_related_to_disagreement():
    growing = _gap(_periods(*((0.02, 0.02 - 0.001 * d, d) for d in (1, 3, 2, 5, 4))))
    relation = growing["disagreement_relation"]
    assert relation["correlation"] == pytest.approx(1.0)
    assert relation["slope"] == pytest.approx(0.001)
    assert relation["low_disagreement_mean_gap"] == pytest.approx(0.0015)
    assert relation["high_disagreement_mean_gap"] == pytest.approx(0.0045)
    assert growing["flags"]["gap_grows_with_disagreement"] is True
    assert "shrink forecasts" in growing["design_response"]
    shrinking = _gap(_periods(*((0.02, 0.01 + 0.001 * d, d) for d in (1, 2, 3))))
    assert shrinking["flags"]["gap_grows_with_disagreement"] is False
    assert shrinking["design_response"] is None


def test_too_little_data_leaves_the_relation_unknown():
    for periods in (
        _periods((0.02, 0.01, 1), (0.02, 0.0, 2)),
        _periods((0.02, 0.01, 1), (0.02, 0.0, 1), (0.02, 0.01, 1)),
        _periods((0.02, 0.01, 1), (0.02, 0.01, 2), (0.02, 0.01, 3)),
    ):
        assert _gap(periods)["flags"]["gap_grows_with_disagreement"] is None


def test_the_relation_needs_min_periods():
    periods = _periods(*((0.02, 0.02 - 0.001 * d, d) for d in (1, 2, 3, 4)))
    enough = _gap(periods, min_periods=4)
    assert enough["min_periods"] == 4
    assert enough["flags"]["gap_grows_with_disagreement"] is True
    short = _gap(periods, min_periods=5)
    assert short["flags"]["gap_grows_with_disagreement"] is None
    assert set(short["disagreement_relation"].values()) == {None}
    for bad in (2, 0, 3.0, True, "3"):
        assert _code(_gap, periods, min_periods=bad) == "parameter_invalid"


def test_gap_policy_numbers_and_fields_are_required():
    periods = _periods((0.02, 0.01, 1))
    for name in (
        "floor",
        "persistence",
        "min_predicted_return",
        "correlation_threshold",
        "min_periods",
    ):
        assert _code(_gap, periods, **{name: None}) == "parameter_missing"
    for changes in (
        {"persistence": 0},
        {"min_predicted_return": -1},
        {"correlation_threshold": 1.5},
    ):
        assert _code(_gap, periods, **changes) == "parameter_invalid"
    for name in ("predicted_return", "realized_return", "disagreement"):
        assert _code(_gap, [{**periods[0], name: None}]) == f"{name}_missing"
    assert _code(_gap, [{**periods[0], "disagreement": -1}]) == "value_invalid"
    assert _code(_gap, [periods[0], periods[0]]) == "duplicate_period"
    assert _code(_gap, [{**periods[0], "period": "Jan"}]) == "date_invalid"
    assert _code(_gap, []) == "rows_empty"


def test_gap_reads_chain_records_in_any_order_and_keeps_classes_apart():
    periods = _periods((0.02, 0.01, 1), (0.04, 0.01, 2), (0.03, 0.01, 3))
    chained = [{**p, "previous_digest": "0" * 64, "orders": []} for p in periods]
    assert _gap(chained[::-1]) == _gap(periods)
    classes = [
        {**p, "evidence_class": c} for p, c in zip(periods, ("live", "live", "replay"), strict=True)
    ]
    assert _code(_gap, classes) == "mixed_evidence_class"
    assert _gap(classes[:2])["evidence_class"] == "live"
    assert _code(_gap, [*classes[:2], periods[2]]) == "evidence_class_missing"
    assert _code(_gap, [periods[0], classes[1]]) == "evidence_class_missing"
    assert "evidence_class" not in _gap(periods)
    assert _gap([{**p, "synthetic": True} for p in periods])["label"] == "synthetic"


# -- margins ------------------------------------------------------------------------------


def _books():
    return [
        {"period": "2024-01-02", "planned": {"A": 0.10, "B": -0.05}, "actual": {"A": 0.10}},
        {"period": "2024-01-01", "planned": {"A": 0.10}, "actual": {"A": 0.11, "C": 0.03}},
        {"period": "2024-01-03", "planned": {"A": 0.10}, "actual": {"A": 0.09}},
    ]


def _margin(periods=None, **changes):
    options = {"quantile": 1.0, "multiplier": 1.5, "min_periods": 3, **changes}
    return propose_margin(_books() if periods is None else periods, **options)


def test_the_margin_is_sized_from_the_largest_gaps():
    result = _margin()
    assert [g["name"] for g in result["gaps"]] == ["C", "B", "A"]
    assert [g["largest_gap"] for g in result["gaps"]] == pytest.approx([0.03, 0.05, 0.01])
    assert result["proposed_margin"] == pytest.approx(0.075)
    middle = _margin(quantile=0.5, multiplier=1)
    assert middle["proposed_margin"] == pytest.approx(0.03)


def test_the_margin_is_only_a_proposal():
    books = _books()
    before = copy.deepcopy(books)
    result = _margin(books)
    assert result["status"] == "proposal" and result["applied"] is False
    assert books == before


def test_a_chain_record_gives_its_planned_positions():
    chained = [
        {"period": b["period"], "plan": {"target_weights": b["planned"]}, "actual": b["actual"]}
        for b in _books()
    ]
    assert _margin(chained) == _margin()
    assert _code(_margin, [{**chained[0], "plan": None}], min_periods=1) == "planned_missing"
    assert _code(_margin, [{**chained[0], "actual": None}], min_periods=1) == "actual_missing"


def test_planned_positions_given_twice_must_agree():
    book = {"period": "2024-01-02", "planned": {"A": 0.1}, "actual": {"A": 0.1}}

    def margin(targets):
        return _margin([{**book, "plan": {"target_weights": targets}}], min_periods=1)

    alone = _margin([book], min_periods=1)
    assert margin({"A": 0.1}) == margin({"A": 0.1, "B": 0}) == margin(None) == alone
    assert _code(margin, {"A": 0.2}) == "field_conflict"
    assert _code(margin, {"A": 0.1, "B": 0.1}) == "field_conflict"
    assert _code(margin, {}) == "field_conflict"
    assert _code(margin, {"A": "0.1"}) == "value_invalid"


def test_margins_keep_evidence_classes_apart():
    def tagged(*classes):
        return [
            book if name is None else {**book, "evidence_class": name}
            for book, name in zip(_books(), classes, strict=True)
        ]

    assert "evidence_class" not in _margin()
    assert _margin(tagged("live", "live", "live"))["evidence_class"] == "live"
    assert _code(_margin, tagged("live", "replay", "live")) == "mixed_evidence_class"
    assert _code(_margin, tagged("live", None, "live")) == "evidence_class_missing"
    assert _code(_margin, tagged("live", "paper", "live")) == "evidence_class_invalid"
    # A class on the plan inside a period counts as that period's.
    book = _books()[0]
    plan = {"target_weights": book["planned"], "evidence_class": "replay"}
    assert _code(_margin, [{**book, "plan": plan}, *tagged("live", "live", "live")[1:]]) == (
        "mixed_evidence_class"
    )


def test_positions_may_be_named_like_labels():
    names = {"synthetic": 0.1, "evidence_class": 0.2}
    books = [{"period": "2024-01-02", "planned": names, "actual": names}]
    result = _margin(books, min_periods=1)
    assert result["synthetic"] is False and "evidence_class" not in result


def test_margin_inputs_are_pinned_and_policy_numbers_required():
    assert _margin(_books()[::-1]) == _margin()
    changed = _books()
    changed[0]["actual"]["A"] = 0.101
    assert _margin(changed)["inputs_digest"] != _margin()["inputs_digest"]
    for name in ("quantile", "multiplier", "min_periods"):
        assert _code(_margin, **{name: None}) == "parameter_missing"
    assert _code(_margin, quantile=1.1) == "parameter_invalid"
    assert _code(_margin, multiplier=-1) == "parameter_invalid"
    assert _code(_margin, min_periods=4) == "too_few_periods"

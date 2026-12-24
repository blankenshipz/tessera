"""Trading snapshots: the nudge test and the revision ranges behind it."""

from __future__ import annotations

import itertools
import sys
from pathlib import Path

import pytest

sys.path.insert(
    0,
    str(Path(__file__).resolve().parents[1] / "packages" / "tessera-trading-snapshot" / "src"),
)

from tessera_trading_snapshot import (  # noqa: E402
    SnapshotRefused,
    freeze,
    nudge_test,
    revision_ranges,
)

AS_OF = "2024-06-01T00:00:00Z"
REVISIONS = (-0.2, -0.1, 0.0, 0.1, 0.4)  # of GDP, one per month


def _code(call, *args, **kwargs) -> str:
    with pytest.raises(SnapshotRefused) as error:
        call(*args, **kwargs)
    return error.value.code


def _row(entity, event_time, known_at, value):
    return {"entity": entity, "event_time": event_time, "known_at": known_at, "value": value}


def _rows():
    rows = [_row("PX", "2024-05-31", "2024-05-31T21:00:00Z", 100.0)]  # never revised
    for month, change in enumerate(REVISIONS, start=1):
        event = f"2024-0{month}-01"
        rows.append(_row("GDP", event, f"2024-0{month}-10T00:00:00Z", 2.0))
        rows.append(_row("GDP", event, f"2024-0{month}-20T00:00:00Z", 2.0 + change))
    return rows


def _latest(inputs, entity="GDP"):
    return [item["value"] for item in inputs if item["entity"] == entity][-1]


def _stable(inputs):
    return 0.001 * _latest(inputs)


def _fragile(inputs):
    return 100.0 if _latest(inputs) > 2.5 else 0.0


def _test(forecast=_stable, rows=None, **changes):
    options = {
        "quantile": 1.0,
        "min_revisions": 5,
        "tolerance": 0.01,
        "scale": "absolute",
        **changes,
    }
    rows = _rows() if rows is None else rows
    return nudge_test(rows, freeze(rows, as_of=AS_OF), forecast, **options)


def test_ranges_are_quantiles_of_past_revisions():
    snapshot = freeze(_rows(), as_of=AS_OF)
    absolute = {"min_revisions": 5, "scale": "absolute"}
    full = revision_ranges(_rows(), snapshot, quantile=1.0, **absolute)
    assert full["GDP"] == {
        "revisions": 5,
        "low": pytest.approx(-0.2),
        "high": pytest.approx(0.4),
    }
    assert full["PX"] == {"revisions": 0, "low": None, "high": None}
    middle = revision_ranges(_rows(), snapshot, quantile=0.75, **absolute)["GDP"]
    assert (middle["low"], middle["high"]) == (pytest.approx(-0.1), pytest.approx(0.1))
    relative = revision_ranges(_rows(), snapshot, quantile=1.0, min_revisions=5, scale="relative")[
        "GDP"
    ]
    assert (relative["low"], relative["high"]) == (pytest.approx(-0.1), pytest.approx(0.2))


def test_a_one_sided_history_still_includes_no_revision():
    rows = [
        _row("A", "2024-01-01", "2024-01-02T00:00:00Z", 1.0),
        _row("A", "2024-01-01", "2024-01-03T00:00:00Z", 1.5),
    ]
    options = {"quantile": 0.9, "min_revisions": 1, "scale": "absolute"}
    band = revision_ranges(rows, freeze(rows, as_of=AS_OF), **options)["A"]
    assert band == {"revisions": 1, "low": 0.0, "high": 0.5}


def test_vintages_after_the_as_of_time_change_nothing():
    future = [
        _row("GDP", "2024-05-01", "2024-06-01T00:00:01Z", 50.0),
        _row("PX", "2024-05-31", "2024-06-02T00:00:00Z", 1.0),
        _row("NEW", "2024-05-31", "2024-06-02T00:00:00Z", 1.0),
    ]
    assert _test(rows=[*_rows(), *future], draws=3, seed=1) == _test(draws=3, seed=1)


def test_the_range_respects_the_recorded_delay():
    rows = _rows()
    delays = {"PX": 0, "GDP": 86400 * 13}  # the May revision, known on the 20th, is not usable
    snapshot = freeze(rows, as_of=AS_OF, delays=delays)
    options = {"quantile": 1.0, "min_revisions": 1, "scale": "absolute"}
    band = revision_ranges(rows, snapshot, **options)["GDP"]
    assert band["revisions"] == 4 and band["high"] == pytest.approx(0.1)


def test_a_stable_forecast_barely_moves_and_a_fragile_one_does():
    stable = _test()
    assert stable["max_movement"] == pytest.approx(0.0004)
    assert stable["barely_moves"] is True
    fragile = _test(_fragile)
    assert fragile["max_movement"] == 100.0 and fragile["barely_moves"] is False
    moved = {n["end"]: n["movement"] for n in fragile["nudges"] if n["pattern"] == "all"}
    assert moved == {"low": 0.0, "high": 100.0}
    exact = _test(tolerance=stable["max_movement"])
    assert exact["barely_moves"] is True


def test_each_family_is_also_nudged_alone():
    rows = _rows()
    for month in range(1, 4):
        event = f"2024-0{month}-01"
        rows.append(_row("CPI", event, f"2024-0{month}-10T00:00:00Z", 3.0))
        rows.append(_row("CPI", event, f"2024-0{month}-20T00:00:00Z", 3.5))

    # The two inputs offset each other when they move together.
    def spread(inputs):
        return _latest(inputs) - 0.8 * _latest(inputs, "CPI")

    result = _test(spread, rows=rows, min_revisions=3, single_inputs=False)
    found = {
        (n["pattern"], n.get("family"), n["end"]): n["movement"]
        for n in result["nudges"]
        if n["pattern"] != "corner"
    }
    assert set(found) == {
        ("all", None, "low"),
        ("all", None, "high"),
        ("single", "GDP", "low"),
        ("single", "GDP", "high"),
        ("single", "CPI", "high"),  # its low end is zero: no nudge
    }
    assert found["all", None, "high"] == pytest.approx(0.0, abs=1e-12)
    assert found["single", "CPI", "high"] == pytest.approx(0.4)
    corners = {n["direction"]: n["movement"] for n in result["nudges"] if n["pattern"] == "corner"}
    # Up is GDP high alone. Down is GDP low with CPI high: 0.2 + 0.4.
    assert corners == {"up": pytest.approx(0.4), "down": pytest.approx(0.6)}
    assert result["max_movement"] == corners["down"]


def _swinging(*series):
    """Inputs whose past revisions were one up and one down, so each range is -1 to 1."""
    rows = []
    for entity, events in series:
        for month, change in enumerate((1.0, -1.0), start=1):
            event = f"2023-0{month}-01"
            rows.append(_row(entity, event, f"2023-0{month}-10T00:00:00Z", 5.0))
            rows.append(_row(entity, event, f"2023-0{month}-20T00:00:00Z", 5.0 + change))
        for event in events:
            rows.append(_row(entity, event, "2024-05-10T00:00:00Z", 5.0))
    return rows


def _patterns(result):
    return {n["pattern"] for n in result["nudges"]}


def test_corners_catch_inputs_that_cancel_across_families():
    rows = _swinging(("GDP", ["2024-04-01"]), ("CPI", ["2024-04-01"]))

    def spread(inputs):
        return _latest(inputs) - _latest(inputs, "CPI")

    for single_inputs in (True, False):
        result = _test(
            spread, rows=rows, min_revisions=2, tolerance=1.5, single_inputs=single_inputs
        )
        by_pattern = {}
        for nudge in result["nudges"]:
            by_pattern.setdefault(nudge["pattern"], set()).add(nudge["movement"])
        # Every other fixed nudge stays inside the tolerance.
        assert by_pattern["all"] == {0.0} and by_pattern["single"] == {1.0}
        assert by_pattern["corner"] == {2.0}
        assert result["max_movement"] == 2.0 and result["barely_moves"] is False
        assert result["synthetic"] is True and result["label"] == "synthetic"


def test_corners_catch_inputs_that_cancel_inside_one_family():
    rows = _swinging(("GDP", ["2024-03-01", "2024-04-01"]))

    def growth(inputs):
        values = [item["value"] for item in inputs if item["entity"] == "GDP"]
        return values[-1] - values[-2]

    result = _test(growth, rows=rows, min_revisions=2, tolerance=1.5)
    assert result["max_movement"] == 2.0 and result["barely_moves"] is False
    assert {"pattern": "corner", "of": "input", "component": "forecast", "direction": "up"} in [
        {k: v for k, v in nudge.items() if k != "movement"} for nudge in result["nudges"]
    ]
    # Without single inputs the family moves as one, and the result says so.
    coarse = _test(growth, rows=rows, min_revisions=2, tolerance=1.5, single_inputs=False)
    assert coarse["max_movement"] == 0.0 and coarse["single_inputs"] is False
    assert "single_input" not in _patterns(coarse)
    assert _code(_test, single_inputs=None) == "parameter_invalid"


def test_corners_reach_the_largest_movement_of_a_linear_vector_forecast():
    rows = _swinging(("A", ["2024-04-01"]), ("B", ["2024-04-01"]), ("C", ["2024-04-01"]))
    weights = {"one": (1.0, 1.0, -1.0), "two": (3.0, -2.0, 1.0)}

    def forecast(inputs):
        values = [_latest(inputs, entity) for entity in "ABC"]
        return {
            name: sum(w * v for w, v in zip(row, values, strict=True))
            for name, row in weights.items()
        }

    result = _test(forecast, rows=rows, min_revisions=2, draws=50, seed=3)
    assert result["max_movement"] == 6.0  # the absolute weights of "two" added up
    drawn = [n["movement"] for n in result["nudges"] if n["pattern"] == "random"]
    assert len(drawn) == 50 and max(drawn) <= 6.0


def test_equal_nudges_are_listed_but_run_once():
    seen = []

    def forecast(inputs):
        seen.append(tuple(item["value"] for item in inputs))
        return _latest(inputs)

    rows = _swinging(("GDP", ["2024-04-01"]), ("CPI", ["2024-04-01"]))
    result = _test(forecast, rows=rows, min_revisions=2)
    assert {seen.count(state) for state in seen} == {2}  # each state only to see that it repeats
    assert len(result["nudges"]) > len(set(seen))
    assert _patterns(result) == {"all", "single", "single_input", "corner"}


def test_the_result_carries_the_evidence_class_of_the_snapshot():
    assert "evidence_class" not in _test()
    result = _test(snapshot_evidence_class="live")
    assert result["evidence_class"] == "live" and result["synthetic"] is True
    assert _code(_test, snapshot_evidence_class="paper") == "evidence_class_invalid"


def test_families_pool_thin_histories():
    families = {"GDP": "macro", "PX": "macro"}
    pooled = _test(families=families)
    assert set(pooled["ranges"]) == {"macro"} and pooled["inputs_not_nudged"] == []
    assert _code(_test, families={"GDP": "macro"}) == "family_missing"


def test_inputs_without_history_are_listed():
    result = _test()
    assert result["inputs_nudged"] == 5
    assert result["inputs_not_nudged"] == [{"entity": "PX", "event_time": "2024-05-31"}]


def test_the_result_is_synthetic_and_deterministic_by_seed():
    one = _test(draws=20, seed=7)
    assert one["synthetic"] is True and one["label"] == "synthetic"
    assert one == _test(draws=20, seed=7)
    assert one == _test(rows=_rows()[::-1], draws=20, seed=7)
    assert one["nudges"] != _test(draws=20, seed=8)["nudges"]
    drawn = [n["movement"] for n in one["nudges"] if n["pattern"] == "random"]
    assert len(drawn) == 20 and max(drawn) <= 0.0004 + 1e-12  # inside the range


def test_relative_nudges_scale_with_the_value():
    rows = [
        _row("A", "2024-01-01", "2024-01-02T00:00:00Z", -10.0),
        _row("A", "2024-01-01", "2024-01-03T00:00:00Z", -9.0),
        _row("A", "2024-02-01", "2024-02-02T00:00:00Z", -100.0),
    ]
    result = _test(
        lambda inputs: _latest(inputs, "A"), rows=rows, scale="relative", min_revisions=1
    )
    assert result["max_movement"] == pytest.approx(10.0)
    rows[0]["value"] = 0.0
    assert _code(_test, rows=rows, scale="relative", min_revisions=1) == (
        "relative_revision_undefined"
    )


def test_policy_numbers_are_required():
    for name in ("tolerance", "quantile", "min_revisions", "scale"):
        assert _code(_test, **{name: None}) == "parameter_missing"
    options = {"quantile": 1.0, "min_revisions": 5, "tolerance": 1.0, "scale": "absolute"}
    for name in options:
        fewer = {key: value for key, value in options.items() if key != name}
        with pytest.raises(TypeError):
            nudge_test(_rows(), freeze(_rows(), as_of=AS_OF), _stable, **fewer)
    for changes in (
        {"tolerance": -1},
        {"quantile": 0.5},
        {"quantile": 1.1},
        {"min_revisions": 0},
        {"scale": "log"},
        {"draws": -1},
    ):
        assert _code(_test, **changes) == "parameter_invalid"
    assert _code(_test, draws=1) == "seed_missing"


def test_a_test_that_would_move_nothing_is_refused():
    assert _code(_test, min_revisions=6) == "no_revision_history"
    unchanged = [
        _row("A", "2024-01-01", "2024-01-02T00:00:00Z", 1.0),
        _row("A", "2024-01-01", "2024-01-03T00:00:00Z", 1.0),
    ]
    assert _code(_test, rows=unchanged, min_revisions=1) == "revision_range_empty"


def test_rows_must_be_the_store_the_snapshot_came_from():
    snapshot = freeze(_rows(), as_of=AS_OF)
    options = {"quantile": 1.0, "min_revisions": 1, "tolerance": 1.0, "scale": "absolute"}
    assert _code(nudge_test, _rows()[1:], snapshot, _stable, **options) == "rows_snapshot_mismatch"
    edited = {**snapshot, "as_of": "2024-06-02T00:00:00Z"}
    assert _code(nudge_test, _rows(), edited, _stable, **options) == "snapshot_invalid"


def test_forecasts_must_repeat_and_keep_their_shape():
    counter = itertools.count()
    assert _code(_test, lambda inputs: next(counter)) == "forecast_not_repeatable"
    assert _code(_test, lambda inputs: float("nan")) == "forecast_invalid"
    assert _code(_test, lambda inputs: []) == "forecast_invalid"
    assert _code(_test, lambda inputs: [1.0] * (1 + (_latest(inputs) > 2.5))) == (
        "forecast_shape_changed"
    )


def test_a_vector_forecast_counts_its_largest_move():
    def forecast(inputs):
        inputs[0]["value"] = 0.0  # its own copy: nothing leaks into the next pass
        return {"A": _latest(inputs), "B": -3 * _latest(inputs)}

    assert _test(forecast)["max_movement"] == pytest.approx(1.2)

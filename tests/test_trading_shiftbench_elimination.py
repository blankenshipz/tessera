"""Trading shift benchmark: the elimination rules for B and C, on hand-made measures."""

from __future__ import annotations

import copy
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
for _name in ("tessera-trading-shiftbench", "tessera-trading-panel", "tessera-trading-replay"):
    _src = str(ROOT / "packages" / _name / "src")
    if _src not in sys.path:
        sys.path.insert(0, _src)

from tessera_trading_replay.rules import _shift_benchmark_verdict  # noqa: E402
from tessera_trading_shiftbench import PREREG_FORMAT, Prereg, ShiftBenchRefused  # noqa: E402
from tessera_trading_shiftbench.elimination import (  # noqa: E402
    CUTS_MORE,
    VERDICTS,
    eliminate,
    tighten,
)

FAVOURABLE, UNINFORMATIVE = "favourable", "uninformative"

# Test values only: none is a proposal for the real pre-registration.
RAW = {
    "format": PREREG_FORMAT,
    "seed": 7,
    "sessions": 120,
    "names": 16,
    "panel_ic": 0.1,
    "panel_half_life": 6.0,
    "panel_phi": 0.8,
    "panel_reducible_share": 0.7,
    "panel_log_vol_sd": 0.3,
    "panel_universe_size": 9,
    "shift_grid": [
        {"type": "volatility", "onset": 60, "magnitudes": [1.0, 2.0], "duration": 20},
        {"type": "signal_loading", "onset": 70, "magnitudes": [1.0, 2.0], "duration": None},
        # Before the first scored session: these make both entries above recurring shifts.
        {"type": "volatility", "onset": 15, "magnitudes": [1.0, 2.0], "duration": 15},
        {"type": "signal_loading", "onset": 15, "magnitudes": [1.0, 2.0], "duration": 15},
    ],
    "b_minimum_detectable_difference": 0.01,
    "b_no_shift_margin": 0.02,
    "c_crps_margin": 0.03,
    "c_qlike_margin": 0.04,
    "c_tail_threshold": 0.05,
    "c_pit_tail_tolerance": 0.02,
    "d_crps_threshold": 0.06,
    "d_coverage_tolerance": 0.07,
    "d_no_shift_margin": 0.08,
    "d_state_shift_tie_strength": 0.6,
    "d_fallback_day_share": 0.4,
    "d_shift_type_rule": "all_types_must_pass",
    "nominal_coverage": 0.9,
    "d_pair_when_b_cut_no_shift": "replay_if_pair_no_shift_within_margin",
    "rollback_cusum_threshold": 5.0,
    "rollback_cusum_scale": 1.5,
    "rollback_cusum_allowance": 0.25,
    "b_rls_forgetting": 0.99,
    "b_rls_ridge": 1.25,
    "b_daily_move_cap": 0.15,
    "a_frozen_sessions": 40,
    "long_window_sessions": 55,
    "d_recent_window": 10,
}
PREREG = Prereg.from_mapping(RAW)


def pair(volatility, returns, fallback=0.1, sim_coverage=0.9, rec_coverage=0.9):
    return {
        "D-sim": {"high_shift_coverage": sim_coverage},
        "D-rec": {"high_shift_coverage": rec_coverage},
        "sim_minus_rec": {"crps_volatility": volatility, "crps_returns": returns},
        "fallback_share": fallback,
    }


def make_cell(arm, kind, onset, magnitude):
    """Every contestant clears every threshold of RAW."""
    head = {"crps": 0.0, "qlike": 0.0, "tail_score": -0.5}
    return {
        "arm": arm,
        "type": kind,
        "onset": onset,
        "magnitude": magnitude,
        "planted_onsets": [15, onset],
        "updaters": {
            "B": {"advantage_over_frozen": 0.0 if kind == "volatility" else 0.05},
            "A-long-window": {"advantage_over_frozen": 0.0},
        },
        "d_pair": pair(-0.5, -0.5),
        "d_pair_no_shift_same_state": pair(0.0, 0.0),
        "risk": {
            "heads": {"C": {"pit": {"tail_mass": 0.1}}},
            "minus_frozen": {"C": dict(head), "C-uniform": dict(head)},
        },
    }


def make_measures(prereg=PREREG):
    updaters = {name: {"cost_of_adapting": 0.0} for name in ("B", "D-sim", "D-rec")}
    return {
        "prereg_digest": prereg.digest,
        "no_shift": {
            arm: {"updaters": copy.deepcopy(updaters)} for arm in (FAVOURABLE, UNINFORMATIVE)
        },
        "cells": [
            make_cell(arm, shift.type, shift.onset, magnitude)
            for shift in prereg.shift_grid
            if shift.onset >= prereg.a_frozen_sessions
            for magnitude in shift.magnitudes
            for arm in (FAVOURABLE, UNINFORMATIVE)
        ],
        "rollback": {"false_alarm_rate": 0.0},
    }


def cells(measures, arm=FAVOURABLE, **where):
    return [
        cell
        for cell in measures["cells"]
        if cell["arm"] == arm and all(cell[key] == value for key, value in where.items())
    ]


def verdicts(result):
    return {name: found["verdict"] for name, found in result["verdicts"].items()}


def cut_by(result, contestant):
    return [c["name"] for c in result["verdicts"][contestant]["checks"] if c["cut"]]


ALL_SURVIVE = dict.fromkeys(("B", "C", "D-sim", "D-rec"), "survives")


def set_c(measures, **losses):
    for cell in cells(measures):
        cell["risk"]["minus_frozen"]["C"].update(losses)


def set_tail_mass(measures, *masses):
    for cell, mass in zip(cells(measures), masses, strict=True):
        cell["risk"]["heads"]["C"]["pit"]["tail_mass"] = mass


def test_the_baseline_survives_and_is_labelled_synthetic():
    result = eliminate(PREREG, make_measures())
    assert verdicts(result) == ALL_SURVIVE
    assert result["label"] == "synthetic"
    assert result["b_cut_on_no_shift"] is False
    for found in result["verdicts"].values():
        assert found["label"] == "synthetic"
        assert found["checks"]
        for check in found["checks"]:
            assert {"name", "value", "threshold", "cut"} <= set(check)


def test_the_only_verdicts_are_cut_and_survives_and_replay_accepts_them():
    assert VERDICTS == ("cut", "survives")
    measures = make_measures()
    set_c(measures, crps=1.0)
    result = eliminate(PREREG, measures)
    assert verdicts(result) == {**ALL_SURVIVE, "C": "cut"}
    for name, found in result["verdicts"].items():
        assert _shift_benchmark_verdict(found, name) == found["verdict"]


@pytest.mark.parametrize(
    ("advantage", "verdict"), [(0.0099, "cut"), (0.01, "survives"), (0.02, "survives")]
)
def test_b_is_cut_below_the_minimum_detectable_difference(advantage, verdict):
    measures = make_measures()
    for cell in cells(measures, type="signal_loading", magnitude=2.0):
        cell["updaters"]["B"]["advantage_over_frozen"] = advantage
    result = eliminate(PREREG, measures)
    assert verdicts(result) == {**ALL_SURVIVE, "B": verdict}
    assert result["b_cut_on_no_shift"] is False


def test_b_is_read_at_the_largest_magnitude_of_its_best_type():
    measures = make_measures()
    for cell in cells(measures, magnitude=1.0):
        cell["updaters"]["B"]["advantage_over_frozen"] = 9.0  # a smaller shift cannot save B
    for cell in cells(measures, type="volatility", magnitude=2.0):
        cell["updaters"]["B"]["advantage_over_frozen"] = -0.3  # nor can the other type cut it
    check = eliminate(PREREG, measures)["verdicts"]["B"]["checks"][0]
    assert (check["value"], check["cut"]) == (0.05, False)
    assert {kind: found["advantage"] for kind, found in check["by_type"].items()} == {
        "volatility": -0.3,
        "signal_loading": 0.05,
    }
    for cell in cells(measures, type="signal_loading", magnitude=2.0):
        cell["updaters"]["B"]["advantage_over_frozen"] = 0.0
    assert cut_by(eliminate(PREREG, measures), "B") == ["advantage_at_largest_shift"]


@pytest.mark.parametrize(("cost", "cut"), [(0.02, False), (0.021, True)])
def test_b_is_cut_when_it_loses_without_a_shift(cost, cut):
    measures = make_measures()
    measures["no_shift"][FAVOURABLE]["updaters"]["B"]["cost_of_adapting"] = cost
    result = eliminate(PREREG, measures)
    assert cut_by(result, "B") == (["no_shift_loss"] if cut else [])
    assert result["b_cut_on_no_shift"] is cut


@pytest.mark.parametrize(
    ("losses", "cut"),
    [
        ({"crps": 0.03, "qlike": 0.04}, []),
        ({"crps": 0.031}, ["crps_loss"]),
        ({"qlike": 0.041}, ["qlike_loss"]),
        ({"tail_score": -0.051}, []),
        ({"tail_score": -0.05}, ["tail_score_gain"]),
        ({"tail_score": 0.5}, ["tail_score_gain"]),
    ],
)
def test_c_is_cut_on_its_scores(losses, cut):
    measures = make_measures()
    set_c(measures, **losses)
    result = eliminate(PREREG, measures)
    assert cut_by(result, "C") == cut
    assert verdicts(result) == {**ALL_SURVIVE, "C": "cut" if cut else "survives"}


def test_c_is_cut_on_overstated_tails_only():
    measures = make_measures()
    set_tail_mass(measures, 0.05, 0.05, 0.05, 0.05)
    assert cut_by(eliminate(PREREG, measures), "C") == ["overstated_tails"]
    set_tail_mass(measures, 0.3, 0.3, 0.3, 0.3)  # understated tails are not in the rule
    assert cut_by(eliminate(PREREG, measures), "C") == []


def test_c_is_read_at_the_preregistered_tail_tolerance():
    measures = make_measures()
    set_tail_mass(measures, 0.085, 0.085, 0.085, 0.085)
    assert cut_by(eliminate(PREREG, measures), "C") == []
    later = eliminate(PREREG, measures, {"c_pit_tail_tolerance": 0.01})
    assert cut_by(later, "C") == ["overstated_tails"]
    strict = Prereg.from_mapping({**RAW, "c_pit_tail_tolerance": 0.01})
    measures["prereg_digest"] = strict.digest
    result = eliminate(strict, measures)
    assert cut_by(result, "C") == ["overstated_tails"]
    assert result["verdicts"]["C"]["checks"][-1]["threshold"] == pytest.approx(0.09)


def test_c_is_pooled_over_the_shifted_cells():
    measures = make_measures()
    cells(measures)[0]["risk"]["minus_frozen"]["C"]["crps"] = 0.1  # 0.025 on average
    assert cut_by(eliminate(PREREG, measures), "C") == []
    cells(measures)[1]["risk"]["minus_frozen"]["C"]["crps"] = 0.1
    assert cut_by(eliminate(PREREG, measures), "C") == ["crps_loss"]


def test_a_later_larger_threshold_cuts_a_survivor():
    result = eliminate(PREREG, make_measures(), {"b_minimum_detectable_difference": 0.06})
    assert verdicts(result) == {**ALL_SURVIVE, "B": "cut"}
    assert result["prereg_digest"] == PREREG.digest
    assert result["later_thresholds"] == {"b_minimum_detectable_difference": 0.06}


@pytest.mark.parametrize("name", CUTS_MORE)
def test_tightening_never_reinstates_and_loosening_is_refused(name):
    """Each contestant starts close to its thresholds, on either side of them."""
    now = getattr(PREREG, name)
    steps = [now * factor for factor in ((1, 1.5, 4, 40) if CUTS_MORE[name] > 0 else (1, 0.5, 0))]
    for scale in (0.5, 0.99, 1.01, 3.0):
        measures = make_measures()
        set_c(measures, crps=0.03 * scale, qlike=0.04 * scale, tail_score=-0.05 / scale)
        for kind in ("B", "D-sim", "D-rec"):
            measures["no_shift"][FAVOURABLE]["updaters"][kind]["cost_of_adapting"] = 0.02 * scale
        for cell in cells(measures):
            cell["d_pair"] = pair(-0.06 / scale, -0.07 / scale, sim_coverage=0.9 - 0.07 * scale)
            cell["d_pair_no_shift_same_state"] = pair(0.08 * scale, 0.0)
        cut: set[str] = set()
        for value in steps:
            found = verdicts(eliminate(PREREG, measures, {name: value}))
            now_cut = {contestant for contestant, verdict in found.items() if verdict == "cut"}
            assert cut <= now_cut
            cut = now_cut
    with pytest.raises(ShiftBenchRefused) as caught:
        tighten(PREREG, {name: now - 0.001 * CUTS_MORE[name]})
    assert caught.value.code == "threshold_loosened"


@pytest.mark.parametrize("name", ["d_fallback_day_share", "seed", "no_such_field"])
def test_other_fields_cannot_be_changed_later(name):
    with pytest.raises(ShiftBenchRefused) as caught:
        tighten(PREREG, {name: 1})
    assert caught.value.code == "threshold_fixed"


def test_measures_of_another_prereg_are_refused():
    measures = make_measures()
    measures["prereg_digest"] = "0" * 64
    with pytest.raises(ShiftBenchRefused) as caught:
        eliminate(PREREG, measures)
    assert caught.value.code == "prereg_mismatch"


def test_a_measure_that_is_not_a_number_is_refused_not_survived():
    measures = make_measures()
    set_c(measures, crps=float("nan"))
    with pytest.raises(ShiftBenchRefused) as caught:
        eliminate(PREREG, measures)
    assert caught.value.code == "measure_invalid"


def test_a_run_without_a_favourable_cell_is_refused():
    measures = make_measures()
    measures["cells"] = cells(measures, UNINFORMATIVE)
    with pytest.raises(ShiftBenchRefused) as caught:
        eliminate(PREREG, measures)
    assert caught.value.code == "no_scored_shift"


# -- result record ---------------------------------------------------------------------------

from tessera_trading_shiftbench import result as results  # noqa: E402

PANEL, SETTINGS, HEAD = "a" * 64, "b" * 64, "c" * 64


def make_result(measures=None, prereg=PREREG):
    found = {"label": "synthetic", **(measures or make_measures(prereg))}
    return results.build_result(
        prereg, found, panel_digest=PANEL, settings_digest=SETTINGS, run_log_head=HEAD
    )


def redigested(result):
    return {**result, "result_digest": results.result_digest(result)}


def result_refuses(code, value):
    with pytest.raises(ShiftBenchRefused) as caught:
        results.validate_result(value)
    assert caught.value.code == code


def test_result_holds_the_run_and_its_verdicts():
    result = make_result()
    assert (result["format"], result["label"]) == (
        "tessera-trading-shiftbench-result-v1",
        "synthetic",
    )
    assert result["prereg_digest"] == PREREG.digest
    assert (result["panel_digest"], result["run_log_head"]) == (PANEL, HEAD)
    assert verdicts(result["elimination"]) == ALL_SURVIVE
    assert results.validate_result(result) == result == make_result()


@pytest.mark.parametrize("label", ["real", None, "Synthetic"])
def test_result_must_be_labelled_synthetic(label):
    result_refuses("result_not_synthetic", redigested({**make_result(), "label": label}))
    with pytest.raises(ShiftBenchRefused, match="result_not_synthetic"):
        make_result({**make_measures(), "label": label})


@pytest.mark.parametrize("verdict", ["pass", "promoted", "", None, "CUT"])
def test_result_refuses_any_other_verdict(verdict):
    result = copy.deepcopy(make_result())
    result["elimination"]["verdicts"]["B"]["verdict"] = verdict
    result_refuses("verdict_invalid", redigested(result))


def test_result_refuses_a_verdict_that_does_not_follow_from_the_measures():
    measures = make_measures()
    set_c(measures, crps=1.0)
    result = copy.deepcopy(make_result(measures))
    result["elimination"]["verdicts"]["C"]["verdict"] = "survives"
    result_refuses("result_digest_mismatch", result)
    result_refuses("result_verdicts_mismatch", redigested(result))


def test_result_refuses_missing_parts_and_unreadable_measures():
    result = make_result()
    result_refuses("result_invalid", {k: v for k, v in result.items() if k != "panel_digest"})
    result_refuses("result_invalid", redigested({**result, "run_log_head": "x"}))
    result_refuses("result_invalid", redigested({**result, "reread_of": "d" * 64}))
    broken = {**result["measures"], "cells": [{"arm": FAVOURABLE}]}
    result_refuses("result_invalid", redigested({**result, "measures": broken}))
    one_missing = copy.deepcopy(result)
    del one_missing["elimination"]["verdicts"]["D-rec"]
    result_refuses("result_invalid", redigested(one_missing))


def test_result_file_round_trips_and_is_never_overwritten(tmp_path):
    result, path = make_result(), tmp_path / "result.json"
    assert results.write_result(path, result) == result["result_digest"]
    assert results.read_result(path) == result
    with pytest.raises(ShiftBenchRefused, match="result_exists"):
        results.write_result(path, result)
    path.write_text("{")
    with pytest.raises(ShiftBenchRefused, match="result_invalid"):
        results.read_result(path)


def test_verdict_for_is_what_the_replay_gate_takes():
    measures = make_measures()
    set_c(measures, crps=1.0)
    result = make_result(measures)
    for name, verdict in {**ALL_SURVIVE, "C": "cut"}.items():
        found = results.verdict_for(result, name)
        assert found == {"contestant": name, "verdict": verdict}
        assert _shift_benchmark_verdict(found, name) == verdict
    with pytest.raises(ShiftBenchRefused, match="contestant_unknown"):
        results.verdict_for(result, "A")


def test_reread_with_later_thresholds_only_cuts_more():
    first = make_result()
    second = results.reread(first, {"b_minimum_detectable_difference": 0.06})
    assert verdicts(second["elimination"]) == {**ALL_SURVIVE, "B": "cut"}
    assert results.verdict_for(second, "B")["verdict"] == "cut"
    third = results.reread(second, {"c_tail_threshold": 0.9})  # B stays cut
    assert verdicts(third["elimination"]) == {**ALL_SURVIVE, "B": "cut", "C": "cut"}
    assert second["reread_of"] == third["reread_of"] == first["result_digest"]
    for result, value in ((first, 0.009), (second, 0.05)):  # 0.05 is looser than the re-read's
        with pytest.raises(ShiftBenchRefused, match="threshold_loosened"):
            results.reread(result, {"b_minimum_detectable_difference": value})

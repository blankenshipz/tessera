"""Trading shift benchmark: the elimination rule for the D pair, on hand-made measures."""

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

from tessera_trading_shiftbench import PREREG_FORMAT, Prereg, ShiftBenchRefused  # noqa: E402
from tessera_trading_shiftbench.elimination import eliminate  # noqa: E402

FAVOURABLE, UNINFORMATIVE = "favourable", "uninformative"
KINDS = ("volatility", "signal_loading")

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


def d_verdicts(result):
    found = verdicts(result)
    return found["D-sim"], found["D-rec"]


def type_of(result, kind):
    """What D-sim's verdict read for one shift type."""
    return result["verdicts"]["D-sim"]["checks"][0]["by_type"][kind]


def failed_on(result, kind):
    found = type_of(result, kind)
    names = [c["name"] for c in found["checks"] if c["cut"]]
    assert found["failed"] is bool(names)
    return names


def check_of(result, kind, name):
    (found,) = (c for c in type_of(result, kind)["checks"] if c["name"] == name)
    return found


def with_choice(choice):
    return Prereg.from_mapping({**RAW, "d_pair_when_b_cut_no_shift": choice})


@pytest.mark.parametrize(
    ("shifted", "still", "cut"),
    [
        (pair(-0.061, -0.061), pair(0.08, 0.08), []),
        (pair(-0.06, -0.5), pair(0.0, 0.0), ["crps_volatility_gain"]),
        (pair(-0.5, -0.06), pair(0.0, 0.0), ["crps_returns_gain"]),
        (pair(-0.5, -0.5), pair(0.081, 0.0), ["no_shift_crps_volatility_loss"]),
        (pair(-0.5, -0.5), pair(0.0, 0.081), ["no_shift_crps_returns_loss"]),
        # Coverage: shortfalls from 0.9 are compared, so covering more than nominal earns nothing.
        (pair(-0.5, -0.5, sim_coverage=0.84), pair(0.0, 0.0), []),
        (pair(-0.5, -0.5, sim_coverage=0.82), pair(0.0, 0.0), ["high_shift_coverage_shortfall"]),
        (pair(-0.5, -0.5, sim_coverage=0.76, rec_coverage=0.82), pair(0.0, 0.0), []),
        (pair(-0.5, -0.5, sim_coverage=0.9, rec_coverage=1.0), pair(0.0, 0.0), []),
    ],
)
def test_d_sim_is_cut_on_any_failed_condition_and_d_rec_follows(shifted, still, cut):
    measures = make_measures()
    for cell in cells(measures, magnitude=2.0):
        cell["d_pair"], cell["d_pair_no_shift_same_state"] = shifted, still
    result = eliminate(PREREG, measures)
    assert failed_on(result, "volatility") == failed_on(result, "signal_loading") == cut
    assert cut_by(result, "D-sim") == (["failed_shift_types"] if cut else [])
    assert d_verdicts(result) == (("cut", "cut") if cut else ("survives", "survives"))
    assert (verdicts(result)["B"], verdicts(result)["C"]) == ("survives", "survives")


def test_the_uninformative_arm_cuts_nothing_and_is_recorded():
    measures = make_measures()
    for cell in cells(measures, UNINFORMATIVE):
        cell["d_pair"] = pair(9.0, 9.0, fallback=1.0, sim_coverage=0.0)
        cell["d_pair_no_shift_same_state"] = pair(9.0, 9.0)
    result = eliminate(PREREG, measures)
    assert d_verdicts(result) == ("survives", "survives")
    recorded = result["descriptive"]["uninformative_arm"]
    assert len(recorded) == 4
    assert all(part["sim_minus_rec"]["crps_returns"] == 9.0 for part in recorded)
    assert all("verdict" not in part for part in recorded)


def test_a_good_uninformative_arm_does_not_save_d_sim():
    measures = make_measures()
    for cell in cells(measures):
        cell["d_pair"] = pair(0.0, 0.0)
    assert d_verdicts(eliminate(PREREG, measures)) == ("cut", "cut")


def test_the_largest_magnitude_under_the_fallback_share_is_read():
    measures = make_measures()
    for cell in cells(measures, magnitude=2.0):
        cell["d_pair"] = pair(0.0, 0.0, fallback=0.4)  # the share must be below the limit
    result = eliminate(PREREG, measures)
    for kind in KINDS:
        assert check_of(result, kind, "fallback_share")["magnitude"] == 1.0
    assert d_verdicts(result) == ("survives", "survives")
    for cell in cells(measures, magnitude=2.0):
        cell["d_pair"]["fallback_share"] = 0.39
    result = eliminate(PREREG, measures)
    for kind in KINDS:
        assert check_of(result, kind, "fallback_share")["magnitude"] == 2.0
        assert failed_on(result, kind) == ["crps_volatility_gain", "crps_returns_gain"]


def test_the_types_at_one_magnitude_are_not_pooled():
    measures = make_measures()
    (volatility,) = cells(measures, magnitude=2.0, type="volatility")
    volatility["d_pair"] = pair(0.0, -0.5, fallback=0.6)  # 0.35 with the other type's 0.1
    result = eliminate(PREREG, measures)
    assert check_of(result, "volatility", "fallback_share")["magnitude"] == 1.0
    assert check_of(result, "signal_loading", "fallback_share")["magnitude"] == 2.0
    assert d_verdicts(result) == ("survives", "survives")


def test_the_onsets_of_one_type_at_one_magnitude_are_pooled():
    again = {"type": "volatility", "onset": 90, "magnitudes": [2.0], "duration": None}
    prereg = Prereg.from_mapping({**RAW, "shift_grid": [*RAW["shift_grid"], again]})
    measures = make_measures(prereg)
    (late,) = cells(measures, onset=90)
    late["d_pair"] = pair(0.0, -0.5, fallback=0.6)  # 0.35 with the other onset's 0.1
    result = eliminate(prereg, measures)
    share = check_of(result, "volatility", "fallback_share")
    assert (share["magnitude"], share["value"]) == (2.0, pytest.approx(0.35))
    gain = check_of(result, "volatility", "crps_volatility_gain")
    assert gain["value"] == pytest.approx(0.25)


def on_two_scales(rule):
    """Volatility goes up to 3 and signal loading up to 2: the numbers do not compare."""
    grid = [
        {**shift, "magnitudes": [1.0, 3.0 if shift["type"] == "volatility" else 2.0]}
        for shift in RAW["shift_grid"]
    ]
    return Prereg.from_mapping({**RAW, "shift_grid": grid, "d_shift_type_rule": rule})


@pytest.mark.parametrize(
    ("bad", "all_rule", "any_rule"),
    [
        ((), "survives", "survives"),
        (("volatility",), "cut", "survives"),
        (("signal_loading",), "cut", "survives"),
        (("volatility", "signal_loading"), "cut", "cut"),
    ],
)
@pytest.mark.parametrize("too_much_fallback", [False, True])
def test_each_type_is_read_at_its_own_largest_magnitude(bad, all_rule, any_rule, too_much_fallback):
    for rule, verdict in (("all_types_must_pass", all_rule), ("any_type_passes", any_rule)):
        prereg = on_two_scales(rule)
        measures = make_measures(prereg)
        for kind in bad:
            for cell in cells(measures, type=kind):
                if too_much_fallback:
                    cell["d_pair"]["fallback_share"] = 0.4
                elif cell["magnitude"] > 1.0:
                    cell["d_pair"] = pair(0.0, -0.5)
        result = eliminate(prereg, measures)
        assert d_verdicts(result) == (verdict, verdict)
        (check,) = result["verdicts"]["D-sim"]["checks"]
        assert (check["rule"], check["value"]) == (rule, len(bad))
        assert set(check["by_type"]) == set(KINDS)
        for kind, largest in (("volatility", 3.0), ("signal_loading", 2.0)):
            why = "fallback_share" if too_much_fallback else "crps_volatility_gain"
            assert failed_on(result, kind) == ([why] if kind in bad else [])
            read = None if kind in bad and too_much_fallback else largest
            assert check_of(result, kind, "fallback_share")["magnitude"] == read


def test_cells_without_an_earlier_episode_are_not_read_for_d_sim():
    measures = make_measures()
    for cell in cells(measures, type="signal_loading"):
        cell["planted_onsets"] = [70]
        cell["d_pair"] = pair(9.0, 9.0)
    result = eliminate(PREREG, measures)
    assert d_verdicts(result) == ("survives", "survives")
    assert set(result["verdicts"]["D-sim"]["checks"][0]["by_type"]) == {"volatility"}
    # Nor can such a cell save D-sim.
    for cell in cells(measures):
        cell["d_pair"] = pair(*((0.0, 0.0) if cell["type"] == "volatility" else (-9.0, -9.0)))
    prereg = Prereg.from_mapping({**RAW, "d_shift_type_rule": "any_type_passes"})
    measures["prereg_digest"] = prereg.digest
    assert d_verdicts(eliminate(prereg, measures)) == ("cut", "cut")


def test_measures_without_a_recurring_favourable_cell_are_refused():
    measures = make_measures()
    for cell in cells(measures):  # the other arm's cells still recur
        cell["planted_onsets"] = [cell["onset"]]
    with pytest.raises(ShiftBenchRefused) as caught:
        eliminate(PREREG, measures)
    assert caught.value.code == "no_recurring_shift"


def test_d_sim_is_cut_when_no_magnitude_meets_the_share():
    measures = make_measures()
    for cell in cells(measures):
        cell["d_pair"]["fallback_share"] = 0.4 if cell["magnitude"] == 1.0 else 0.9
    result = eliminate(PREREG, measures)
    assert d_verdicts(result) == ("cut", "cut")
    for kind in KINDS:
        (check,) = type_of(result, kind)["checks"]
        assert (check["name"], check["value"], check["magnitude"]) == ("fallback_share", 0.4, None)


def lost_without_shift(prereg, b, sim, rec):
    measures = make_measures(prereg)
    for name, cost in (("B", b), ("D-sim", sim), ("D-rec", rec)):
        measures["no_shift"][FAVOURABLE]["updaters"][name]["cost_of_adapting"] = cost
    return eliminate(prereg, measures)


@pytest.mark.parametrize(
    ("sim", "rec", "verdict"),
    [(0.02, 0.02, "survives"), (0.03, 0.0, "cut"), (0.0, 0.03, "cut")],
)
def test_open_case_within_margin_reads_the_pairs_own_no_shift_loss(sim, rec, verdict):
    result = lost_without_shift(PREREG, 0.5, sim, rec)
    assert result["b_cut_on_no_shift"] is True
    assert d_verdicts(result) == (verdict, verdict)
    assert cut_by(result, "D-sim") == (["pair_no_shift_loss"] if verdict == "cut" else [])


def test_open_case_replay_regardless_adds_no_cut():
    result = lost_without_shift(with_choice("replay_regardless"), 0.5, 0.5, 0.5)
    assert result["b_cut_on_no_shift"] is True
    assert d_verdicts(result) == ("survives", "survives")


def test_open_case_no_replay_cuts_the_pair_whatever_its_own_loss():
    result = lost_without_shift(with_choice("no_replay"), 0.5, 0.0, 0.0)
    assert result["b_cut_on_no_shift"] is True
    assert cut_by(result, "D-sim") == ["pair_blocked_after_b_no_shift_cut"]
    assert d_verdicts(result) == ("cut", "cut")


@pytest.mark.parametrize("choice", ["replay_if_pair_no_shift_within_margin", "no_replay"])
def test_the_open_case_applies_only_when_b_was_cut_on_the_no_shift_rule(choice):
    prereg = with_choice(choice)
    assert d_verdicts(lost_without_shift(prereg, 0.0, 0.5, 0.5)) == ("survives", "survives")
    measures = make_measures(prereg)  # B cut on the other rule
    for cell in cells(measures):
        cell["updaters"]["B"]["advantage_over_frozen"] = 0.0
    for name in ("D-sim", "D-rec"):
        measures["no_shift"][FAVOURABLE]["updaters"][name]["cost_of_adapting"] = 0.5
    result = eliminate(prereg, measures)
    assert verdicts(result)["B"] == "cut"
    assert d_verdicts(result) == ("survives", "survives")


def test_the_open_case_choice_is_required():
    raw = {key: value for key, value in RAW.items() if key != "d_pair_when_b_cut_no_shift"}
    with pytest.raises(ShiftBenchRefused) as caught:
        Prereg.from_mapping(raw)
    assert caught.value.code == "prereg_field_missing"
    with pytest.raises(ShiftBenchRefused):
        with_choice("undecided")


# -- result record ---------------------------------------------------------------------------

from tessera_trading_shiftbench import result as results  # noqa: E402

PANEL, SETTINGS, HEAD = "a" * 64, "b" * 64, "c" * 64


def make_result(measures=None, prereg=PREREG):
    found = {"label": "synthetic", **(measures or make_measures(prereg))}
    return results.build_result(
        prereg, found, panel_digest=PANEL, settings_digest=SETTINGS, run_log_head=HEAD
    )


import json  # noqa: E402

from tessera_trading_shiftbench import cli  # noqa: E402


def test_result_carries_the_open_case_and_the_pair_leaves_together():
    measures = make_measures()
    for name in ("B", "D-sim", "D-rec"):
        measures["no_shift"][FAVOURABLE]["updaters"][name]["cost_of_adapting"] = 0.5
    result = make_result(measures)
    assert result["elimination"]["b_cut_on_no_shift"] is True
    for name in ("D-sim", "D-rec"):
        assert results.verdict_for(result, name) == {"contestant": name, "verdict": "cut"}


def test_reread_cuts_the_pair_together():
    result = results.reread(make_result(), {"d_crps_threshold": 0.7})
    assert d_verdicts(result["elimination"]) == ("cut", "cut")


def test_cli_round_trip_with_hand_made_measures(tmp_path, capsys, monkeypatch):
    calls = []

    def made(prereg):
        calls.append(prereg)
        return {"label": "synthetic", **make_measures(prereg)}

    monkeypatch.setattr("tessera_trading_shiftbench.measures.run_measures", made)
    raw, pinned, log, out = (str(tmp_path / name) for name in ("raw", "pinned", "log", "out"))
    Path(raw).write_text(json.dumps(RAW))

    def call(*argv):
        status = cli.main(["shiftbench", *argv])
        captured = capsys.readouterr()
        return json.loads(captured.out) if status == 0 else captured.err.partition(":")[0]

    call("prereg", "--input", raw, "--out", pinned, "--log", log)
    ran = call("run", "--prereg", pinned, "--log", log, "--out", out)
    assert (ran["label"], ran["run_log"]["run_id"]) == ("synthetic", "run-1")
    assert set(ran["verdicts"].values()) == {"survives"}
    assert "not a pass" in ran["note"]
    assert call("report", "--result", out, "--log", log) == ran
    assert call("report", "--result", out) == {**ran, "run_log": None}

    printed = call("run", "--prereg", pinned, "--log", log)  # no --out: the whole result
    assert results.validate_result(printed) == printed
    assert call("report", "--result", out, "--log", log)["run_log"]["scored_runs"] == 2
    assert calls == [PREREG, PREREG]

    unlogged = str(tmp_path / "unlogged")
    results.write_result(unlogged, make_result())
    assert call("report", "--result", unlogged, "--log", log) == "result_not_recorded"
    later = str(tmp_path / "later")
    results.write_result(later, results.reread(printed, {"d_crps_threshold": 0.7}))
    found = call("report", "--result", later, "--log", log)
    assert (found["verdicts"]["D-sim"], found["run_log"]["run_id"]) == ("cut", "run-2")

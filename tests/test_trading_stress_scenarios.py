"""The pinned scenario library, the fixed surprise rule, and what a scenario replay measures."""

from __future__ import annotations

import json
import sys
from datetime import date, timedelta
from pathlib import Path

import pytest

sys.path.insert(
    0, str(Path(__file__).resolve().parents[1] / "packages" / "tessera-trading-stress" / "src")
)

from tessera_trading_stress import (  # noqa: E402
    Engine,
    Scenario,
    StressRefused,
    Tape,
    canonical_bytes,
    dated_scenario,
    default_scenarios,
    flash_crash,
    library_digest,
    load_library,
    make_tape,
    parse_library,
    pin_library,
    resample_blocks,
    run_scenario,
    run_tape,
    select_surprise_days,
    slice_tape,
    surprise_scenario,
    verify_selection,
)


def _code(call, *args, **kwargs) -> str:
    with pytest.raises(StressRefused) as error:
        call(*args, **kwargs)
    return error.value.code


def _weekdays(start: str, count: int) -> list[str]:
    day, found = date.fromisoformat(start), []
    while len(found) < count:
        if day.weekday() < 5:
            found.append(day.isoformat())
        day += timedelta(days=1)
    return found


def _flat_tape(count: int = 100, moves: dict[str, float] | None = None) -> Tape:
    """One name that does not move, except on the days in ``moves``."""
    moves = moves or {}
    days = _weekdays("2020-01-02", count)
    return make_tape((day, {"A": moves.get(day, 0.0)}) for day in days)


def _scores(count: int, fold: str, start: str) -> list[tuple[str, float, str]]:
    """Distinct scores that rise with the date."""
    return [(day, float(rank), fold) for rank, day in enumerate(_weekdays(start, count))]


def _hold(context):
    return {"A": 1.0}


def _flip(context):
    return {} if context.held else {"A": 1.0}


# -- pinning ------------------------------------------------------------------------------


def test_a_pinned_library_loads_and_keeps_its_digest(tmp_path):
    rows = _scores(120, "f1", "2020-01-02")
    content = pin_library([*default_scenarios(), surprise_scenario(rows)])
    path = tmp_path / "library.json"
    path.write_text(json.dumps(content, indent=2), "utf-8")
    library = load_library(path, expected_digest=content["library_digest"])
    assert library.library_digest == library_digest(content)
    assert canonical_bytes(pin_library(library.scenarios)) == canonical_bytes(content)
    assert library["march_2020"].start == "2020-02-19"


def test_any_edit_after_pinning_is_refused():
    content = pin_library(default_scenarios())
    content["scenarios"][0]["end"] = "2020-03-24"
    assert _code(parse_library, content) == "library_digest_mismatch"


def test_a_library_that_was_edited_and_pinned_again_fails_the_digest_kept_elsewhere():
    kept = pin_library(default_scenarios())["library_digest"]
    other = pin_library([dated_scenario("march_2020")])
    parse_library(other)
    assert _code(parse_library, other, expected_digest=kept) == "library_digest_mismatch"


def test_a_surprise_day_cannot_be_added_by_hand():
    rows = _scores(120, "f1", "2020-01-02")
    content = pin_library([surprise_scenario(rows)])
    picked = content["scenarios"][0]["selection"]["picked"]
    picked.append({"fold": "f1", "date": "2020-01-02", "score": 0.0})
    assert _code(parse_library, content) == "library_digest_mismatch"
    # Even when the digest is recomputed, the rule could not have picked that many.
    content["library_digest"] = library_digest(content)
    assert _code(parse_library, content) == "selection_not_from_rule"


def test_raising_the_counts_to_fit_an_extra_day_needs_an_outside_check():
    rows = _scores(120, "f1", "2020-01-02")
    content = pin_library([surprise_scenario(rows)])
    kept = content["library_digest"]
    selection = content["scenarios"][0]["selection"]
    selection["picked"].append({"fold": "f1", "date": "2020-01-02", "score": 0.0})
    selection["source_counts"]["f1"] = 250
    content["library_digest"] = library_digest(content)
    # The file now agrees with itself. The digest kept elsewhere and the scored days do not.
    edited = parse_library(content).scenarios[0].selection
    assert _code(parse_library, content, expected_digest=kept) == "library_digest_mismatch"
    assert _code(verify_selection, edited, rows) == "selection_not_from_rule"


def test_a_swapped_surprise_day_is_found_by_running_the_rule_again():
    rows = _scores(120, "f1", "2020-01-02")
    content = pin_library([surprise_scenario(rows)])
    content["scenarios"][0]["selection"]["picked"][0]["date"] = "2020-01-02"
    content["library_digest"] = library_digest(content)
    selection = parse_library(content).scenarios[0].selection
    assert _code(verify_selection, selection, rows) == "selection_not_from_rule"
    verify_selection(select_surprise_days(rows), rows)
    assert _code(verify_selection, selection, rows[1:]) == "selection_source_mismatch"


# -- the surprise rule --------------------------------------------------------------------


def test_the_rule_takes_the_top_one_percent_of_each_fold_rounded_up():
    first = _scores(250, "f1", "2020-01-02")
    second = _scores(150, "f2", "2021-01-04")
    selection = select_surprise_days(first + second)
    # Scores rise with the date, so the last 3 of 250 and the last 2 of 150 are picked.
    assert selection.days == tuple(row[0] for row in first[-3:] + second[-2:])
    assert selection.source_counts == {"f1": 250, "f2": 150}
    assert select_surprise_days(reversed(first + second)) == selection


def test_the_share_is_exact_and_ties_go_to_the_earlier_day():
    days = _weekdays("2020-01-02", 100)
    selection = select_surprise_days([(day, 1.0) for day in days], fraction=0.07)
    assert selection.days == tuple(days[:7])


def test_bad_scored_days_are_refused():
    day = ("2020-01-02", 1.0)
    assert _code(select_surprise_days, []) == "no_scored_days"
    assert _code(select_surprise_days, [day, day]) == "scored_day_repeated"
    assert _code(select_surprise_days, [day], fraction=0.5) == "number_invalid"
    assert _code(select_surprise_days, [("2020-01-02", float("nan"))]) == "number_invalid"


# -- holdout and validity -----------------------------------------------------------------


def test_the_holdout_is_refused():
    assert _code(flash_crash, "2022-12-01", "2023-01-05") == "holdout_sealed"
    assert _code(flash_crash, "2023-02-01", "2023-02-05") == "holdout_sealed"
    rows = [("2022-12-30", 1.0), ("2023-01-03", 0.0)]
    assert _code(select_surprise_days, rows) == "holdout_sealed"
    content = pin_library([dated_scenario("rate_shock_2022")])
    content["scenarios"][0]["end"] = "2023-01-01"
    content["library_digest"] = library_digest(content)
    assert _code(parse_library, content) == "holdout_sealed"


def test_invalid_scenarios_are_refused():
    assert _code(Scenario, "crash_1987") == "scenario_kind_unknown"
    assert _code(flash_crash, "2020-03-10", "2020-03-02") == "window_invalid"
    assert _code(flash_crash, "2020-03-10") == "window_invalid"
    assert _code(Scenario, "march_2020") == "window_invalid"
    quiet = {"start": "2017-05-01", "end": "2017-06-01"}
    assert _code(Scenario, "march_2020", **quiet) == "window_invalid"
    assert _code(Scenario, "surprise_days") == "scenario_invalid"
    twice = [dated_scenario("march_2020"), dated_scenario("march_2020")]
    assert _code(pin_library, twice) == "library_invalid"


def test_the_flash_crash_triples_costs_and_that_is_fixed():
    assert flash_crash().cost_multiplier == 3.0
    assert dated_scenario("march_2020").cost_multiplier == 1.0
    content = pin_library([flash_crash()])
    content["scenarios"][0]["cost_multiplier"] = 2.0
    content["library_digest"] = library_digest(content)
    assert _code(parse_library, content) == "cost_multiplier_fixed"


# -- slicing ------------------------------------------------------------------------------


def test_slicing_keeps_exactly_the_window():
    part = slice_tape(_flat_tape(), dated_scenario("march_2020"))
    assert (part.sessions[0], part.sessions[-1]) == ("2020-02-19", "2020-03-23")
    assert len(part.rows) == 24
    tape = _flat_tape()
    assert slice_tape(tape, flash_crash()) is tape


def test_a_tape_that_does_not_cover_the_window_is_refused():
    short = _flat_tape(count=45)  # ends in early March
    assert _code(slice_tape, short, dated_scenario("march_2020")) == "scenario_not_covered"
    resampled = resample_blocks(_flat_tape(), seed=0).tape
    assert _code(slice_tape, resampled, dated_scenario("march_2020")) == "dates_not_historical"


# -- replays ------------------------------------------------------------------------------


def test_a_dated_replay_counts_the_first_crisis_session():
    tape = _flat_tape(moves={"2020-02-18": 0.5, "2020-02-19": -0.1, "2020-03-24": -0.5})
    result = run_scenario(dated_scenario("march_2020"), tape, Engine(_hold), cost_bps=10.0)
    assert result.outcome == "completed"
    assert result.label == "synthetic"
    assert result.as_dict()["gate_verdict"] is False
    metrics = result.metrics
    assert metrics["sessions"] == 24
    assert metrics["net_return"] == pytest.approx(-0.1)
    assert metrics["max_drawdown"] == pytest.approx(0.1)
    assert metrics["worst_session"]["session"] == "2020-02-19"
    assert metrics["opening_turnover"] == 1.0
    assert metrics["turnover"] == pytest.approx(0.0)


def test_the_flash_crash_charges_three_times_the_cost():
    tape = _flat_tape(count=4)
    plain = run_tape(tape, Engine(_flip), cost_bps=10.0).metrics
    crash = run_scenario(flash_crash(), tape, Engine(_flip), cost_bps=10.0).metrics
    # One free opening trade, then the whole book is turned over three times.
    assert plain["turnover"] == crash["turnover"] == pytest.approx(3.0)
    assert plain["cost"] == pytest.approx(0.003)
    assert crash["cost"] == pytest.approx(0.009)
    assert crash["net_return"] == pytest.approx(0.997**3 - 1.0)


def test_a_policy_cannot_earn_the_return_it_has_just_seen():
    days = _weekdays("2020-01-02", 3)
    moves = [(0.0, 0.0), (0.1, 0.0), (0.0, 0.0)]
    tape = make_tape((d, {"A": a, "B": b}) for d, (a, b) in zip(days, moves, strict=True))

    def chase(context):
        return {"A": 1.0} if context.values["A"] > 0.0 else {"B": 1.0}

    assert run_tape(tape, Engine(chase), cost_bps=0.0).metrics["net_return"] == 0.0


def test_surprise_days_report_the_return_on_each_picked_day():
    tape = _flat_tape(moves={"2020-03-12": -0.08})
    rows = [(day, 9.0 if day == "2020-03-12" else 0.0) for day in tape.sessions]
    result = run_scenario(surprise_scenario(rows), tape, Engine(_hold), cost_bps=0.0)
    (day,) = result.detail["surprise_days"]
    assert day["session"] == "2020-03-12"
    assert day["net_return"] == pytest.approx(-0.08)


def test_an_uncovered_scenario_is_a_failure_not_a_skip():
    result = run_scenario(
        dated_scenario("rate_shock_2022"), _flat_tape(), Engine(_hold), cost_bps=1.0
    )
    assert (result.outcome, result.reasons) == ("failed", ("scenario_not_covered",))
    assert result.metrics is None


def test_a_replay_of_a_resampled_tape_is_labelled_resampled_and_repeats():
    drawn = resample_blocks(_flat_tape(moves={"2020-03-12": -0.08}), seed=4).tape
    first, again = (run_tape(drawn, Engine(_hold), cost_bps=5.0).as_dict() for _ in range(2))
    assert first["label"] == "resampled"
    assert canonical_bytes(first) == canonical_bytes(again)

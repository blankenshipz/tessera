"""Trading parity: the two-path harness and the reference model whose parity is known."""

from __future__ import annotations

import math
import sys
from dataclasses import replace
from pathlib import Path

import pytest
from trading_package import trading

trading()  # the book imports it
ROOT = Path(__file__).resolve().parents[1]
for _name in (
    "tessera-trading-parity",
    "tessera-trading-panel",
    "tessera-trading-historicaldata",
    "tessera-trading-forecast",
    "tessera-trading-book",
):
    _src = str(ROOT / "packages" / _name / "src")
    if _src not in sys.path:
        sys.path.insert(0, _src)

from tessera_trading_book import Decision, PlannerConfig  # noqa: E402
from tessera_trading_panel import Panel, SynthSpec, synthesize  # noqa: E402
from tessera_trading_parity.flips import (  # noqa: E402
    Flip,
    flip_measure,
    flips_between_paths,
    panel_dollar_volume,
    rerun_flips,
)
from tessera_trading_parity.harness import (  # noqa: E402
    Chunk,
    ForecastPaths,
    PathOutputs,
    Rerun,
    compare_rerun,
    input_digest,
    max_abs_difference,
    missing_pairs,
    rerun_paths,
    run_paths,
)
from tessera_trading_parity.reference_model import (  # noqa: E402
    failing_reference_model,
    reference_model,
)
from tessera_trading_parity.spec import ParityRefused  # noqa: E402


@pytest.fixture(scope="module")
def panel() -> Panel:
    return synthesize(SynthSpec(seed=7))


@pytest.fixture(scope="module")
def passing(panel) -> PathOutputs:
    return run_paths(reference_model(), panel)


@pytest.fixture(scope="module")
def failing(panel) -> PathOutputs:
    return run_paths(failing_reference_model(), panel)


def _code(call, *args) -> str:
    with pytest.raises(ParityRefused) as refused:
        call(*args)
    return refused.value.code


class _Scripted:
    """Returns the given training forecasts and serves a fixed one with a count of calls so far."""

    def __init__(self, train, serve=None):
        self.train, self.serve = train, serve or {}

    def train_path(self, chunk):
        return self.train(chunk)

    def initial_state(self):
        return ()

    def serve_path(self, state, session):
        # Each state must be the one this path returned for the previous session.
        return {**self.serve, "calls": len(state)}, (*state, session.session)


# -- harness: protocol and what each path sees ---------------------------------------------------


def test_models_conform_to_the_protocol_and_others_are_refused(panel):
    assert isinstance(reference_model(), ForecastPaths)
    assert isinstance(failing_reference_model(), ForecastPaths)
    assert not isinstance(object(), ForecastPaths)
    assert _code(run_paths, object(), panel) == "model_invalid"


def test_chunk_holds_neither_later_data_nor_the_planted_truth(panel):
    chosen = panel.sessions[30:40]
    chunk = Chunk.of(panel, chosen)
    assert panel.truth is not None and chunk.panel.truth is None
    assert chunk.sessions == chosen and chunk.panel.sessions == panel.sessions[:40]
    assert max(row.known for row in chunk.panel.rows) <= panel.decision_time(chosen[-1])
    assert tuple(chunk.rows()) == chosen
    assert _code(Chunk, panel, chosen) == "chunk_sees_future"
    with_truth = replace(chunk.panel, truth=panel.truth)
    assert _code(Chunk, with_truth, chosen) == "chunk_sees_truth"


@pytest.mark.parametrize("pick", [(), (31, 30), (30, 30)])
def test_sessions_must_be_in_calendar_order(panel, pick):
    assert _code(Chunk.of, panel, [panel.sessions[i] for i in pick]) == "sessions_invalid"
    assert _code(Chunk.of, panel, ["1999-01-04"]) == "sessions_invalid"


def test_serving_is_called_once_per_session_carrying_state(panel):
    chosen = panel.sessions[30:34]
    model = _Scripted(lambda chunk: {name: {} for name in chunk.sessions})
    out = run_paths(model, panel, chosen)
    assert [serve["calls"] for _, _, serve in out.aligned()] == [0, 1, 2, 3]
    assert [session for session, _, _ in out.aligned()] == list(chosen)


# -- measure (a): the largest prediction difference ----------------------------------------------


def test_causal_reference_model_has_no_difference(panel, passing):
    assert passing.sessions == panel.sessions
    assert passing.input_digest == input_digest(panel) == panel.digest
    # Not a vacuous pass: most sessions have forecasts, and they are not all the same.
    scores = [value for forecast in passing.serve.values() for value in forecast.values()]
    assert len(scores) > 1000 and len(set(scores)) > 1000
    assert missing_pairs(passing.train, passing.serve) == ()
    assert max_abs_difference(passing.train, passing.serve) == 0.0


def test_full_history_statistics_are_measured_as_a_difference(passing, failing):
    difference = max_abs_difference(failing.train, failing.serve)
    assert 0.0 < difference < math.inf
    # Only the training path leaks: serving is the causal model's, and at the last session there
    # is no later data left to use.
    assert failing.serve == passing.serve
    assert failing.train != passing.train
    last = failing.sessions[-1]
    assert failing.train[last] == failing.serve[last]


def test_difference_is_the_largest_over_all_pairs():
    train = {"s1": {"a": 1.0, "b": 2.0}, "s2": {"a": -1.0}}
    serve = {"s1": {"a": 1.25, "b": 2.0}, "s2": {"a": 1.0}}
    assert max_abs_difference(train, serve) == max_abs_difference(serve, train) == 2.0


def test_a_pair_missing_from_either_path_is_an_infinite_difference():
    full, short = {"s1": {"a": 1.0, "b": 2.0}}, {"s1": {"a": 1.0}}
    assert max_abs_difference(full, short) == max_abs_difference(short, full) == math.inf
    assert missing_pairs(full, short) == missing_pairs(short, full) == (("s1", "b"),)
    assert max_abs_difference(full, {}) == math.inf
    assert _code(max_abs_difference, {"s1": {}}, {"s1": {}}) == "forecasts_empty"


@pytest.mark.parametrize("bad", [math.nan, math.inf, -math.inf])
def test_forecasts_that_are_not_finite_are_refused(panel, bad):
    good = {"s1": {"a": 1.0}}
    assert _code(max_abs_difference, {"s1": {"a": bad}}, good) == "forecast_not_finite"
    assert _code(max_abs_difference, good, {"s1": {"a": bad}}) == "forecast_not_finite"
    day = panel.sessions[30:31]
    in_train = _Scripted(lambda chunk: {day[0]: {"a": bad}})
    in_serve = _Scripted(lambda chunk: {day[0]: {}}, {"a": bad})
    assert _code(run_paths, in_train, panel, day) == "forecast_not_finite"
    assert _code(run_paths, in_serve, panel, day) == "forecast_not_finite"


def test_malformed_training_output_is_refused(panel):
    days = panel.sessions[30:32]
    short = _Scripted(lambda chunk: {days[0]: {}})
    text = _Scripted(lambda chunk: {name: {"a": "1"} for name in days})
    assert _code(run_paths, short, panel, days) == "forecast_sessions_mismatch"
    assert _code(run_paths, text, panel, days) == "forecast_invalid"


# -- measure (c): a rerun gives the same bytes ---------------------------------------------------


def test_rerun_is_bitwise_equal(panel):
    recorded = run_paths(reference_model(), panel, panel.sessions[25:45])
    again = rerun_paths(recorded, reference_model, panel)
    assert compare_rerun(recorded, again) == Rerun(True, 0.0)


def test_rerun_is_compared_with_the_recorded_run(panel):
    def scripted(forecast):
        return lambda: _Scripted(lambda chunk: {name: forecast for name in chunk.sessions})

    recorded = run_paths(scripted({"a": 1.0})(), panel, panel.sessions[25:27])
    # One unit in the last place is enough.
    above = scripted({"a": math.nextafter(1.0, 2.0)})
    assert compare_rerun(recorded, rerun_paths(recorded, above, panel)) == Rerun(
        False, math.ulp(1.0)
    )
    fewer = compare_rerun(recorded, rerun_paths(recorded, scripted({}), panel))
    assert fewer == Rerun(False, math.inf)


# -- measure (b): decision flips (S24.4) ---------------------------------------------------------

CONFIG = PlannerConfig(cost_bps_per_side=5.0)
DAYS = ("2024-01-02", "2024-01-03")
VOLUMES = {day: {f"n{i}": 1e6 for i in range(10)} for day in DAYS}


def _ranked(order: str) -> dict[str, float]:
    """Scores that rank n0..n9 in the given order, best first."""
    return {f"n{digit}": float(-place) for place, digit in enumerate(order)}


def test_causal_reference_model_flips_nothing(panel, passing):
    report = flips_between_paths(passing, panel, CONFIG)
    assert report.count == 0 and report.flips == ()
    assert set(report.by_kind.values()) == set(report.by_session.values()) == {0}
    assert report.sessions == panel.sessions
    assert report.compared > len(panel.sessions)  # the books did trade


def test_full_history_statistics_flip_decisions(panel, failing):
    report = flips_between_paths(failing, panel, CONFIG)
    assert report.count > 0
    assert sum(report.by_kind.values()) == sum(report.by_session.values()) == report.count
    assert all(flip.train != flip.serve for flip in report.flips)
    assert flips_between_paths(failing, panel, CONFIG).to_dict() == report.to_dict()


def test_one_changed_decision_is_one_flip_of_its_kind():
    # Of ten names the top five enter and the top seven stay. n4 is held after the first day.
    first = _ranked("0123456789")
    train = {DAYS[0]: first, DAYS[1]: _ranked("0123564789")}  # n4 is seventh
    serve = {DAYS[0]: first, DAYS[1]: _ranked("0123567489")}  # n4 is eighth
    report = flip_measure(train, serve, VOLUMES, CONFIG)
    assert report.flips == (Flip(DAYS[1], "n4", Decision.RETAIN, Decision.EXIT),)
    assert report.by_kind == {"entry": 0, "retain": 1, "exit": 0, "one_path_only": 0}
    assert report.by_session == {DAYS[0]: 0, DAYS[1]: 1}
    swapped = flip_measure(serve, train, VOLUMES, CONFIG)
    assert swapped.by_kind == {"entry": 0, "retain": 0, "exit": 1, "one_path_only": 0}
    assert flip_measure(train, dict(train), VOLUMES, CONFIG).count == 0


def test_each_path_carries_its_own_book_forward():
    # Only the first day differs; the second day's flips come from the books it left behind.
    second = _ranked("0123456789")
    train = {DAYS[0]: second, DAYS[1]: second}
    serve = {DAYS[0]: _ranked("0123546789"), DAYS[1]: second}
    report = flip_measure(train, serve, VOLUMES, CONFIG)
    assert report.flips == (
        Flip(DAYS[0], "n4", Decision.ENTRY, None),
        Flip(DAYS[0], "n5", None, Decision.ENTRY),
        Flip(DAYS[1], "n4", Decision.RETAIN, Decision.ENTRY),
        Flip(DAYS[1], "n5", None, Decision.RETAIN),
    )
    assert report.by_kind == {"entry": 0, "retain": 1, "exit": 0, "one_path_only": 3}


def test_score_changes_that_keep_the_ranking_are_not_flips():
    train = {day: _ranked("0123456789") for day in DAYS}
    serve = {day: {name: 2 * score for name, score in train[day].items()} for day in DAYS}
    assert max_abs_difference(train, serve) > 0
    assert flip_measure(train, serve, VOLUMES, CONFIG).count == 0


def test_rerun_flips_compare_each_path_with_itself(panel, passing):
    def scaled(forecasts, by):
        return {s: {name: by * x for name, x in found.items()} for s, found in forecasts.items()}

    same = rerun_flips(passing, passing, panel, CONFIG)
    assert {path: report.count for path, report in same.items()} == {"train": 0, "serve": 0}
    assert all(report.compared for report in same.values())
    for path, other in (("train", "serve"), ("serve", "train")):
        again = replace(passing, **{path: scaled(getattr(passing, path), -1.0)})
        reports = rerun_flips(passing, again, panel, CONFIG)
        assert reports[path].count > 0 and reports[other].count == 0
    silent = replace(passing, serve={session: {} for session in passing.sessions})
    nothing = rerun_flips(silent, silent, panel, CONFIG)["serve"]
    assert (nothing.count, nothing.compared) == (0, 0)
    elsewhere = replace(passing, input_digest="0" * 64)
    assert _code(rerun_flips, passing, elsewhere, panel, CONFIG) == "input_digest_mismatch"


def test_flip_inputs_that_cannot_be_compared_are_refused(panel, passing):
    path = {day: _ranked("0123456789") for day in DAYS}
    empty = {day: {} for day in DAYS}
    other = replace(passing, input_digest="0" * 64)
    assert _code(flip_measure, path, {DAYS[0]: {}}, VOLUMES, CONFIG) == "forecast_sessions_mismatch"
    assert _code(flip_measure, empty, empty, VOLUMES, CONFIG) == "forecasts_empty"
    assert _code(flip_measure, path, path, {}, CONFIG) == "dollar_volume_missing"
    assert _code(flips_between_paths, other, panel, CONFIG) == "input_digest_mismatch"


def test_dollar_volume_is_point_in_time(panel):
    days = panel.sessions[30:33]
    cut = panel.truncated(days[-1])  # no later rows and no planted truth
    volumes = panel_dollar_volume(panel, days)
    assert volumes == panel_dollar_volume(cut, days)
    assert all(volumes[day] for day in days)

"""The persistence-aware objective, its plain control and their measures (S26.5)."""

from __future__ import annotations

import dataclasses
import json
import math
import re
import statistics
import sys
from pathlib import Path

import pytest
from trading_package import trading

trading()
PACKAGES = Path(__file__).resolve().parents[1] / "packages"
for _name in ("panel", "historicaldata", "forecast", "book", "diagnostics"):
    _src = str(PACKAGES / f"tessera-trading-{_name}" / "src")
    if _src not in sys.path:
        sys.path.insert(0, _src)

import tessera_trading_book as book  # noqa: E402
from tessera_trading_diagnostics import DiagnosticsRefused, Prereg, canonical_bytes  # noqa: E402
from tessera_trading_diagnostics import persistence as ps  # noqa: E402
from tessera_trading_forecast.baselines import RidgeModel, design_matrix, fit_ridge  # noqa: E402

from tessera_stats.rank_ic import rank_ic  # noqa: E402

README = (PACKAGES / "tessera-trading-diagnostics" / "README.md").read_text("utf-8")
RAW = json.loads(re.search(r"```json\n(.*?)```", README, re.DOTALL).group(1))
SMALL = {"sessions": 80, "panel_ic": 0.4, "half_lives": [5], "phis": [0.7], "seeds": [1]}
PREREG = Prereg.from_mapping({**RAW, **SMALL, "weight_1": 0.25, "weight_5": 0.75})
NAMED = dataclasses.replace(
    PREREG, change_penalty=ps.ChangePenalty(name="score change", strength=20.0)
)
SETUP = ps.ModelSetup(train_sessions=50, ridge_penalty=0.01)
OPTIONS = {"config": book.PlannerConfig(cost_bps_per_side=10), "limits": book.BookLimits()}


@pytest.fixture(scope="module")
def data():
    return ps.cell_data(PREREG, PREREG.cells[0])


@pytest.fixture(scope="module")
def fits(data):
    return {name: ps.fit_objective(NAMED, data, SETUP, name) for name in ps.OBJECTIVES}


@pytest.fixture(scope="module")
def report():
    return ps.run_persistence(NAMED, expected_digest=NAMED.digest, setup=SETUP, **OPTIONS)


def _refusal(code, call, *args, **kwargs):
    with pytest.raises(DiagnosticsRefused) as caught:
        call(*args, **kwargs)
    assert caught.value.code == code


# -- targets


def test_blend_target_is_the_weighted_sum_of_the_two_standardized_outcomes():
    short, long = {"A": 1.0, "B": 3.0, "C": 9.0}, {"A": 40.0, "B": 20.0}
    # C has no 5-session outcome. Over A and B the 1-session is -1, +1 and the 5-session +1, -1.
    assert ps.blend(short, long, 0.25, 0.75) == {"A": 0.5, "B": -0.5}
    assert ps.blend(short, long, 1.0, 0.0) == {"A": -1.0, "B": 1.0}
    assert ps.blend({"A": 1.0, "B": 1.0}, long, 0.5, 0.5) == {}


def test_blend_long_outcome_sums_five_sessions_and_stops_only_at_a_final_return():
    days = [f"2026-01-0{day}" for day in range(1, 7)]
    outcomes = {
        day: {"A": ps.Outcome(float(i), f"{day}T01:00:00Z"), "GAP": ps.Outcome(1.0, day)}
        for i, day in enumerate(days)
    }
    del outcomes[days[2]]["GAP"]
    outcomes[days[0]]["END"] = ps.Outcome(1.0, f"{days[0]}T01:00:00Z")
    outcomes[days[1]]["END"] = ps.Outcome(-3.0, f"{days[1]}T01:00:00Z", final=True)
    found = ps.long_outcomes(outcomes, days)
    assert list(found) == days[:2]  # later sessions have no complete window
    assert found[days[0]]["A"] == ps.Outcome(10.0, f"{days[4]}T01:00:00Z")
    assert found[days[1]]["A"].value == 15.0
    assert found[days[0]]["END"] == ps.Outcome(-2.0, f"{days[1]}T01:00:00Z", True)
    assert "GAP" not in found[days[0]]


def test_blend_weights_come_from_the_preregistration(data):
    assert ps.objective_weights(PREREG, ps.BLENDED) == (0.25, 0.75)
    assert ps.objective_weights(PREREG, ps.PLAIN) == (1.0, 0.0)
    _refusal("objective_unknown", ps.fit_objective, PREREG, data, SETUP, "other")
    other = dataclasses.replace(PREREG, weight_1=0.75, weight_5=0.25)
    models = [ps.fit_objective(p, data, SETUP, ps.BLENDED).model for p in (PREREG, other)]
    assert models[0] != models[1]


# -- one direct output


def test_each_objective_is_one_model_with_one_score_per_name(data, fits):
    for fitted in fits.values():
        assert isinstance(fitted.model, RidgeModel)
        assert len(fitted.model.coefficients) == len(ps.FEATURES)
        assert tuple(fitted.scores) == data.sessions[SETUP.train_sessions :]
        for day, row in fitted.scores.items():
            assert set(row) == set(data.features[day])
            assert all(isinstance(value, float) for value in row.values())


def test_the_blend_is_fitted_directly_and_the_plain_control_differs_only_in_target(data, fits):
    rows = {name: ps.fit_rows(NAMED, data, SETUP, name) for name in (ps.PLAIN, ps.BLENDED)}
    for name, found in rows.items():
        assert fits[name].model == fit_ridge(
            *design_matrix(found, ps.FEATURES), SETUP.ridge_penalty
        )
    bare = [[dataclasses.replace(r, label=0.0) for r in found] for found in rows.values()]
    assert bare[0] == bare[1]
    assert rows[ps.PLAIN] != rows[ps.BLENDED]


# -- the change penalty


def test_change_penalty_is_refused_unless_it_was_named(data):
    _refusal("change_penalty_not_named", ps.fit_objective, PREREG, data, SETUP, ps.CHANGE_PENALTY)
    _refusal(
        "change_penalty_not_named",
        ps.run_persistence,
        PREREG,
        expected_digest=PREREG.digest,
        setup=SETUP,
        objectives=[ps.CHANGE_PENALTY],
        **OPTIONS,
    )
    assert ps.registered_objectives(PREREG) == (ps.PLAIN, ps.BLENDED)
    assert ps.registered_objectives(NAMED) == ps.OBJECTIVES
    # Naming it changes the digest, so it cannot be added after the run was recorded.
    _refusal(
        "prereg_digest_mismatch",
        ps.run_persistence,
        NAMED,
        expected_digest=PREREG.digest,
        setup=SETUP,
        **OPTIONS,
    )


def test_change_penalty_when_named_makes_the_scores_more_persistent(fits):
    assert ps.score_phi(fits[ps.CHANGE_PENALTY].scores) > ps.score_phi(fits[ps.PLAIN].scores)


def test_change_penalty_fit_minimizes_the_stated_objective(data, fits):
    rows = ps.fit_rows(NAMED, data, SETUP, ps.CHANGE_PENALTY)
    features, labels = design_matrix(rows, ps.FEATURES)
    changes = ps.feature_changes(rows, [data.decision_times[day] for day in data.sessions])

    def loss(weights):
        def score(row):
            return math.fsum(w * x for w, x in zip(weights, row, strict=True))

        errors = [(y - score(x)) ** 2 for x, y in zip(features, labels, strict=True)]
        moved = [score(change) ** 2 for change in changes]
        shrink = SETUP.ridge_penalty * math.fsum(w * w for w in weights)
        return (
            statistics.fmean(errors)
            + shrink
            + NAMED.change_penalty.strength * statistics.fmean(moved)
        )

    model = fits[ps.CHANGE_PENALTY].model
    assert model.intercept == pytest.approx(0.0, abs=1e-12)
    best = loss(model.coefficients)
    for index in range(len(ps.FEATURES)):
        for step in (-1e-3, 1e-3):
            moved = list(model.coefficients)
            moved[index] += step
            assert loss(moved) > best
        # A quadratic's central difference is exact, so the gradient is 0 at the minimum.
        up, down = list(model.coefficients), list(model.coefficients)
        up[index] += 1e-3
        down[index] -= 1e-3
        assert (loss(up) - loss(down)) / 2e-3 == pytest.approx(0.0, abs=1e-9)


# -- no lookahead


def test_no_lookahead_training_rows_have_a_known_five_session_outcome(data):
    cut = SETUP.train_sessions
    cutoff = data.decision_times[data.sessions[cut]]
    for objective in ps.OBJECTIVES:
        rows = ps.fit_rows(NAMED, data, SETUP, objective)
        assert max(row.label_known_at for row in rows) <= cutoff
        # The last of five windows opens at t+5 and is known at the close of t+6.
        assert max(row.as_of for row in rows) == data.decision_times[data.sessions[cut - 6]]


def test_no_lookahead_outcomes_after_the_cutoff_do_not_change_the_model(data, fits):
    def changed(first):
        later = set(data.sessions[first:])
        outcomes = {
            day: {
                name: dataclasses.replace(item, value=len(name) * item.value**2 + 1.0)
                if day in later
                else item
                for name, item in row.items()
            }
            for day, row in data.outcomes.items()
        }
        return dataclasses.replace(data, outcomes=outcomes)

    cut = SETUP.train_sessions
    for objective in ps.OBJECTIVES:
        # The outcome of cut - 1 is known one session after the cutoff.
        fitted = ps.fit_objective(NAMED, changed(cut - 1), SETUP, objective)
        assert fitted == fits[objective]
    assert ps.fit_objective(NAMED, changed(cut - 2), SETUP, ps.BLENDED) != fits[ps.BLENDED]


def test_no_lookahead_features_are_those_of_the_panel_cut_at_the_session(data):
    day = data.sessions[SETUP.train_sessions]
    cut = data.panel.truncated(day)
    view = cut.view(day)
    before = data.sessions[SETUP.train_sessions - 1]
    for name, found in data.features[day].items():
        assert found["signal_lag_0"] == view.number(name, "signal", day)
        assert found.get("signal_lag_1") == view.number(name, "signal", before)


# -- measures


def test_measures_ic_and_phi_are_measured_on_the_scored_sessions(data, fits, report):
    scores = fits[ps.PLAIN].scores
    ics, steps = [], []
    for day, row in scores.items():
        names = [n for n in row if n in data.outcomes[day]]
        ics.append(rank_ic([row[n] for n in names], [data.outcomes[day][n].value for n in names]))
    days = list(scores)
    for a, b in zip(days, days[1:], strict=False):
        names = sorted(set(scores[a]) & set(scores[b]))
        steps.append(rank_ic([scores[a][n] for n in names], [scores[b][n] for n in names]))
    found = report.cells[0].objectives[0].measures
    assert found.ic == pytest.approx(statistics.fmean(ics))
    assert found.ic_days == len(days)
    assert found.phi == pytest.approx(statistics.fmean(steps))
    assert found.ic > 0.1  # the planted signal is strong


def test_measures_turnover_and_cost_are_those_of_the_trading_book(data, fits, report):
    scores = fits[ps.PLAIN].scores
    replay = book.replay_book(ps._tape(data.panel, data.sessions, scores), **OPTIONS)
    start = SETUP.train_sessions + 1
    found = report.cells[0].objectives[0].measures
    assert found.turnover == pytest.approx(statistics.fmean(replay.turnover[start:]))
    assert found.cost == pytest.approx(statistics.fmean(replay.costs[start:]))
    assert found.turnover > 0
    assert set(replay.turnover[: SETUP.train_sessions]) == {0.0}  # nothing before the cutoff


def test_measures_break_even_ic_is_cost_over_what_a_unit_of_ic_earns(data, fits, report):
    # Two names: ranks standardize to -1 and +1, outcomes have a deviation of 0.02.
    earned = ps._exposure({"A": 0.25, "B": 0.75}, {"A": 1.0, "B": 5.0}, {"A": 0.01, "B": 0.05})
    assert earned == pytest.approx(0.02 * 0.5)
    plain = report.cells[0].objectives[0].measures
    assert 0 < plain.break_even_ic < 1
    double = {**OPTIONS, "config": book.PlannerConfig(cost_bps_per_side=20)}
    dearer = ps.measure_scores(data, SETUP, fits[ps.PLAIN].scores, **double)
    assert dearer.turnover == plain.turnover
    assert dearer.break_even_ic == pytest.approx(2 * plain.break_even_ic)


def test_measures_constant_scores_are_undefined_and_missing_sessions_are_refused(data, fits):
    flat = {day: dict.fromkeys(row, 1.0) for day, row in fits[ps.PLAIN].scores.items()}
    found = ps.measure_scores(data, SETUP, flat, **OPTIONS)
    assert (found.ic, found.ic_days, found.phi, found.break_even_ic) == (None, 0, None, None)
    short = dict(list(flat.items())[1:])
    _refusal("scores_incomplete", ps.measure_scores, data, SETUP, short, **OPTIONS)


# -- the report


def _keys(value):
    if isinstance(value, dict):
        return set(value).union(*map(_keys, value.values()))
    if isinstance(value, list | tuple):
        return set().union(*map(_keys, value))
    return set()


def test_report_is_synthetic_with_no_sharpe_or_return_ratio_and_no_verdict(report):
    found = report.to_mapping()
    assert (found["evidence"], found["diagnostic_only"]) == ("synthetic", True)
    assert found["prereg_digest"] == NAMED.digest
    assert [row.objective for row in report.cells[0].objectives] == list(ps.OBJECTIVES)
    assert {f.name for f in dataclasses.fields(ps.PersistenceMeasures)} == {
        "ic",
        "ic_days",
        "phi",
        "turnover",
        "cost",
        "break_even_ic",
    }
    banned = ("sharpe", "sortino", "information_ratio", "return", "verdict", "passed")
    assert not [key for key in _keys(found) if any(word in key.lower() for word in banned)]


def test_determinism_the_same_inputs_give_the_same_bytes(report):
    again = ps.run_persistence(NAMED, expected_digest=NAMED.digest, setup=SETUP, **OPTIONS)
    assert canonical_bytes(again.to_mapping()) == canonical_bytes(report.to_mapping())
    assert again.digest == report.digest


@pytest.mark.parametrize(
    "values", [(0, 0.1), (True, 0.1), (50, 0), (50, float("nan")), (50, "1"), (2.0, 0.1)]
)
def test_setup_has_no_defaults_and_is_checked(values):
    _refusal("setup_invalid", ps.ModelSetup, *values)
    with pytest.raises(TypeError):
        ps.ModelSetup()


def test_setup_needs_sessions_on_both_sides_of_the_cutoff(data):
    late, early = ps.ModelSetup(76, 0.01), ps.ModelSetup(10, 0.01)
    _refusal("setup_invalid", ps.fit_objective, PREREG, data, late, ps.PLAIN)
    _refusal("training_rows_missing", ps.fit_objective, PREREG, data, early, ps.PLAIN)
    foreign = dataclasses.replace(PREREG.cells[0], seed=99)
    _refusal("cell_not_registered", ps.cell_data, PREREG, foreign)

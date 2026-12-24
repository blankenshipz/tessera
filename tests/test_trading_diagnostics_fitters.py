"""The fitter interface: the ridge is unchanged through it, and LightGBM is synthetic only.

Nothing here runs LightGBM. ``stand_in`` is a test double for its trainer.
"""

from __future__ import annotations

import copy
import dataclasses
import json
import re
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
from tessera_trading_diagnostics import (  # noqa: E402
    DiagnosticsRefused,
    LightGBMFitter,
    Prereg,
    RidgeFitter,
    canonical_bytes,
    fitters,
)
from tessera_trading_diagnostics import persistence as ps  # noqa: E402
from tessera_trading_diagnostics import smoothing_control as sc  # noqa: E402

README = (PACKAGES / "tessera-trading-diagnostics" / "README.md").read_text("utf-8")
RAW = json.loads(re.search(r"```json\n(.*?)```", README, re.DOTALL).group(1))
SMALL = {"sessions": 80, "panel_ic": 0.4, "half_lives": [5], "phis": [0.7], "seeds": [1]}
PREREG = Prereg.from_mapping({**RAW, **SMALL})
NAMED = dataclasses.replace(
    PREREG, change_penalty=ps.ChangePenalty(name="score change", strength=20.0)
)
SETUP = ps.ModelSetup(train_sessions=50, ridge_penalty=0.01)
CONTROL = {"setup": SETUP, "cost_bps_per_side": 10, "limits": book.BookLimits()}
STUDY = {"setup": SETUP, "config": sc.card_book(10), "limits": book.BookLimits()}


def stand_in(features, labels, params, num_boost_round):
    """A test double, not LightGBM: the mean label of each fifth of today's signal rank."""

    def bucket(row):
        return min(4, int((row[0] + 0.5) * 5))

    found = {index: [] for index in range(5)}
    for row, label in zip(features, labels, strict=True):
        found[bucket(row)].append(label)
    means = {index: sum(values) / len(values) for index, values in found.items()}
    return lambda matrix: [means[bucket(row)] for row in matrix]


#: Report digests of ``run_persistence`` and ``run_smoothing_control`` before there were fitters,
#: computed at commit 244a2955. A difference is a changed result: never update these to match.
CHANGE = {"change_penalty": {"name": "score change", "strength": 20.0}}
PINNED = {
    "small": (
        {**SMALL, "seeds": [1, 2]},
        "71dbb5a243b675fca6b80fab4d039e98860a806b21155e44c819d30e04ea4acf",
        "3d577b4965282cd4c1637312cbc6325928efd56855147843d8dd99e78000116e",
    ),
    "readme": (
        CHANGE,
        "fd14cbfbeed417fbfeb3dc07a9a0a3be32510269d3580a6df9f43ddd06f2a9ab",
        "48f1c92e6dd74e33e18ab4cab3bcfd060d58d797988f39d47781f77c5bac3d50",
    ),
    "half-lives": (
        {"sessions": 100, "half_lives": [2, 20], "phis": [0.5], "seeds": [3], **CHANGE},
        "46505811c024b4e3110ac39b629b26dd6e404eeb2c12ac7b07cc5c5351f2cddf",
        "14b9b2825338754b2f335fc4d0d8f049b0ab5d30b2fbbe4aca67b9200d7b6f4b",
    ),
}
CELL_DATA, MEASURE_SCORES = ps.cell_data, ps.measure_scores  # before any test replaces them


STAND_IN = LightGBMFitter(stand_in, "stand-in for tests")


@pytest.fixture(scope="module")
def data():
    return ps.cell_data(PREREG, PREREG.cells[0])


@pytest.fixture(autouse=True)
def one_panel(monkeypatch, data):
    """Every study here has the one cell, so its panel is built once."""

    def cached(prereg, cell):
        assert data.origin.spec == prereg.synth_spec(cell, ps.ARM, ())
        return data

    monkeypatch.setattr(ps, "cell_data", cached)
    monkeypatch.setattr(sc, "cell_data", cached)


def _refusal(code, call, *args, **kwargs):
    with pytest.raises(DiagnosticsRefused) as caught:
        call(*args, **kwargs)
    assert caught.value.code == code


def _arm(prereg=PREREG, fitter=STAND_IN, digest=None):
    return sc.run_fitted_control(
        prereg, fitter=fitter, expected_digest=digest or prereg.digest, **CONTROL
    )


# -- the ridge


@pytest.mark.parametrize("objective", ps.OBJECTIVES)
def test_the_ridge_fitter_returns_the_default_model_and_scores(data, objective):
    default = ps.fit_objective(NAMED, data, SETUP, objective)
    assert ps.fit_objective(NAMED, data, SETUP, objective, fitter=RidgeFitter()) == default


def test_the_ridge_reports_are_the_same_bytes_through_the_interface():
    digest = NAMED.digest
    default = ps.run_persistence(NAMED, expected_digest=digest, **STUDY)
    fitted = ps.run_persistence(NAMED, expected_digest=digest, fitter=RidgeFitter(), **STUDY)
    assert canonical_bytes(fitted.to_mapping()) == canonical_bytes(default.to_mapping())
    assert fitted.digest == default.digest

    control = sc.run_smoothing_control(NAMED, expected_digest=digest, **CONTROL)
    through = _arm(NAMED, RidgeFitter())
    assert canonical_bytes(through.to_mapping()) == canonical_bytes(control.to_mapping())
    assert through.digest == control.digest
    assert "fitter" not in control.construction


def _share_pure_work(monkeypatch):
    """Panels and book replays are most of the time, and no fitter changes them: compute each once
    per exact input. Every fit still runs."""
    panels, measures = {}, {}

    def cell_data(prereg, cell):
        spec = prereg.synth_spec(cell, ps.ARM, ())
        if repr(spec) not in panels:
            panels[repr(spec)] = CELL_DATA(prereg, cell)
        return panels[repr(spec)]

    def measure_scores(data, setup, scores, **book):
        key = repr((data.origin, setup, scores, book))
        if key not in measures:
            measures[key] = MEASURE_SCORES(data, setup, scores, **book)
        return measures[key]

    for module in (ps, sc):
        monkeypatch.setattr(module, "cell_data", cell_data)
        monkeypatch.setattr(module, "measure_scores", measure_scores)


@pytest.mark.parametrize("case", PINNED)
def test_the_ridge_reports_are_those_from_before_the_interface(monkeypatch, case):
    changes, persistence, control = PINNED[case]
    prereg = Prereg.from_mapping({**RAW, **changes})
    _share_pure_work(monkeypatch)
    pinned = {"expected_digest": prereg.digest}
    assert ps.run_persistence(prereg, **pinned, **STUDY).digest == persistence
    assert ps.run_persistence(prereg, **pinned, fitter=RidgeFitter(), **STUDY).digest == persistence
    assert sc.run_smoothing_control(prereg, **pinned, **CONTROL).digest == control
    assert _arm(prereg, RidgeFitter()).digest == control


# -- what a report records


class ZeroRidge:
    """Not the study's ridge, though it returns a ``RidgeModel``."""

    name = "zero"
    objectives = ps.OBJECTIVES
    linear = True

    def settings(self):
        return {"slope": 1.0}

    def fit(self, training):
        return ps.RidgeModel((1.0, *[0.0] * (len(ps.FEATURES) - 1)), 0.0, 0.01)


class OwnFit(RidgeFitter):
    """A subclass of the exempt fitter with a fit of its own."""

    def fit(self, training):
        return ZeroRidge().fit(training)


class Renamed(ZeroRidge):
    def settings(self):
        return {"name": "ridge"}


@pytest.mark.parametrize(
    ("fitter", "recorded"),
    [
        (ZeroRidge(), {"name": "zero", "settings": {"slope": 1.0}}),
        (OwnFit(), {"name": "ridge", "settings": {}}),
        (Renamed(), {"name": "zero", "settings": {"name": "ridge"}}),
    ],
)
def test_no_other_fitter_gives_a_report_that_looks_like_the_ridge(fitter, recorded):
    pinned = {"expected_digest": PREREG.digest}
    ridge = ps.run_persistence(PREREG, **pinned, **STUDY)
    other = ps.run_persistence(PREREG, **pinned, fitter=fitter, **STUDY)
    assert "fitter" not in ridge.construction
    assert other.construction == {**ridge.construction, "fitter": recorded}

    control = sc.run_smoothing_control(PREREG, **pinned, **CONTROL)
    assert _arm(fitter=fitter).construction == {**control.construction, "fitter": recorded}


# -- the LightGBM arm, with the stand-in


def test_the_arm_is_judged_by_the_existing_rules_against_the_ridge_controls(data):
    report = _arm()
    control = sc.run_smoothing_control(PREREG, expected_digest=PREREG.digest, **CONTROL)
    (cell,), (ridge,) = report.cells, control.cells
    assert (cell.plain, cell.smoothed) == (ridge.plain, ridge.smoothed)
    (learned,) = cell.learned
    assert learned.objective == ps.BLENDED
    assert learned.measures != ridge.learned[0].measures
    scores = ps.fit_objective(PREREG, data, SETUP, ps.BLENDED, fitter=STAND_IN).scores
    assert learned.measures == ps.measure_scores(data, SETUP, scores, **_book())
    assert learned.judgement == sc.judge(
        learned.measures, cell.plain, cell.smoothed, PREREG.turnover_match_tolerance
    )
    assert report.study_results == {ps.BLENDED: learned.judgement.study_result}


def _book():
    return {"config": STUDY["config"], "limits": STUDY["limits"]}


def test_the_arm_is_labelled_and_records_who_trained_it():
    found = _arm().to_mapping()
    assert (found["evidence"], found["diagnostic_only"]) == ("synthetic", True)
    assert found["construction"]["fitter"] == {
        "name": "lightgbm",
        "settings": {
            "trainer": "stand-in for tests",
            "params": fitters.LIGHTGBM_PARAMS,
            "num_boost_round": fitters.LIGHTGBM_ROUNDS,
        },
    }


def test_the_arm_is_deterministic():
    assert canonical_bytes(_arm().to_mapping()) == canonical_bytes(_arm().to_mapping())


def test_the_trainer_gets_the_rows_of_the_study_and_fixed_deterministic_settings(data):
    seen = []

    def spy(*args):
        seen.append(args)
        return stand_in(*args)

    training = ps.TrainingSet(PREREG, data, SETUP, ps.BLENDED)
    LightGBMFitter(spy, "spy").fit(training)
    ((features, labels, params, rounds),) = seen
    assert (features, labels) == training.matrix()
    assert (params, rounds) == (fitters.LIGHTGBM_PARAMS, fitters.LIGHTGBM_ROUNDS)
    fixed = {"deterministic": True, "force_row_wise": True, "num_threads": 1, "seed": 0}
    assert fixed.items() <= params.items()


def test_the_arm_needs_the_digest_recorded_before_it():
    _refusal("prereg_digest_mismatch", _arm, digest="0" * 64)


def test_the_change_penalty_is_refused_and_not_left_out(data):
    _refusal("fitter_objective_unsupported", _arm, NAMED)
    training = ps.TrainingSet(NAMED, data, SETUP, ps.CHANGE_PENALTY)
    _refusal("fitter_objective_unsupported", STAND_IN.fit, training)


def test_a_report_of_coefficients_refuses_a_declared_non_linear_fitter_before_the_run(monkeypatch):
    def never(*args):
        raise AssertionError("the run started")

    monkeypatch.setattr(ps, "cell_data", never)
    options = {"expected_digest": PREREG.digest, "fitter": LightGBMFitter(never, "never"), **STUDY}
    _refusal("fitter_not_linear", ps.run_persistence, PREREG, **options)


@pytest.mark.parametrize("declared", [{}, {"linear": True}])
def test_a_report_of_coefficients_checks_the_model_whatever_was_declared(declared):
    members = {
        "name": "undeclared",
        "objectives": ps.OBJECTIVES,
        "settings": lambda self: {},
        "fit": lambda self, training: STAND_IN.fit(training),
    }
    fitter = type("Undeclared", (), {**members, **declared})()
    options = {"expected_digest": PREREG.digest, "fitter": fitter, **STUDY}
    _refusal("fitter_not_linear", ps.run_persistence, PREREG, **options)


def test_a_wrong_number_of_predictions_is_refused(data):
    short = LightGBMFitter(lambda *args: lambda matrix: [0.0], "broken")
    _refusal("fitter_output_invalid", ps.fit_objective, PREREG, data, SETUP, ps.PLAIN, fitter=short)


# -- synthetic only


def _never(*args):
    raise AssertionError("refused data reached the trainer")


GUARDED = LightGBMFitter(_never, "never")


def _refused_data(data, prereg=PREREG):
    training = ps.TrainingSet(prereg, data, SETUP, ps.BLENDED)
    _refusal("not_synthetic", GUARDED.fit, training)
    if type(data) is ps.PersistenceData:
        _refusal("not_synthetic", ps.fit_objective, prereg, data, SETUP, ps.BLENDED, fitter=GUARDED)


def test_a_panel_without_the_synthetic_label_is_refused(data):
    real = dataclasses.replace(data.panel, label=None)
    _refusal("not_synthetic", ps.persistence_data, real)
    _refusal("not_synthetic", dataclasses.replace, data, panel=real)
    forced = dataclasses.replace(data)
    object.__setattr__(forced, "panel", real)
    object.__setattr__(forced, "origin", data.origin)
    _refused_data(forced)


def test_rows_matrices_and_look_alikes_are_refused(data):
    training = ps.TrainingSet(PREREG, data, SETUP, ps.BLENDED)

    class Other(ps.TrainingSet):
        def matrix(self):
            return [[1.0] * 6], [1.0]

    for given in (training.rows(), training.matrix(), Other(PREREG, data, SETUP, ps.BLENDED)):
        _refusal("not_synthetic", GUARDED.fit, given)
    _refused_data(object())


def test_the_label_alone_is_not_enough(data):
    """Features or outcomes of another source beside a synthetic panel."""
    assert data.origin is not None
    day = data.sessions[-1]
    assert data.features[day] and data.outcomes[day]
    features = {**data.features, day: dict.fromkeys(data.features[day], {"signal_lag_0": 1.0})}
    _refused_data(dataclasses.replace(data, features=features))
    _refused_data(dataclasses.replace(data, outcomes={**data.outcomes, day: {}}))
    _refused_data(dataclasses.replace(data))


def test_data_edited_after_it_was_synthesized_is_refused(data):
    edited = dataclasses.replace(data, features=copy.deepcopy(data.features))
    object.__setattr__(edited, "origin", data.origin)
    ps.fit_objective(PREREG, edited, SETUP, ps.BLENDED, fitter=STAND_IN)  # an equal copy
    next(iter(edited.features[data.sessions[-1]].values()))["signal_lag_0"] = 123.0
    _refused_data(edited)


def test_a_swapped_panel_is_refused(data):
    """The book's prices, and so turnover and cost, are read from the panel."""
    rows = list(data.panel.rows)
    at = next(i for i, row in enumerate(rows) if row.field == "open")
    rows[at] = dataclasses.replace(rows[at], value=rows[at].value * 2)
    other = dataclasses.replace(data.panel, rows=tuple(rows))
    assert other.label == data.panel.label
    swapped = dataclasses.replace(data, panel=other)
    _refused_data(swapped)
    object.__setattr__(swapped, "origin", data.origin)
    assert (swapped.features, swapped.outcomes) == (data.features, data.outcomes)
    _refused_data(swapped)


def test_data_of_a_cell_that_was_not_registered_is_refused(data):
    _refused_data(data, dataclasses.replace(PREREG, seeds=(2,)))
    _refused_data(data, dataclasses.replace(PREREG, panel_ic=0.3))

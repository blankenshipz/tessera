"""What fits an objective of the persistence study (R4). Synthetic only, never a gate number.

A ``Fitter`` takes a ``TrainingSet`` and returns a model with ``predict``. The training set names
the pre-registration, the data, the setup and the objective, and derives the rows itself.

* ``RidgeFitter``: the study's own ridge. Its reports are those of a run without a fitter;
* ``LightGBMFitter``: a diagnostic arm. The trainer is passed in, because this package imports no
  numeric library; ``workloads/trading-diagnostics-lightgbm`` supplies the real one.

**Synthetic only.** ``LightGBMFitter`` takes no rows and no matrices. It refuses (``not_synthetic``)
any data that ``persistence.cell_data`` did not synthesize for a cell of the training set's own
pre-registration, or that was changed since. A panel that only carries the synthetic label is
refused too, and so is a panel that was swapped, because the study takes its prices from it. This
guards against mistakes; it cannot stop code that forges the record.

**The guard covers fitting.** The ``predict`` of a fitted LightGBM model accepts any matrix and does
not check where it came from. The study itself scores only the data that the fit checked.

**Fixed configuration.** The LightGBM settings are constants, those of the baseline workload, and
every report records them. The pre-registration's digest does not cover them.

**What a report records.** Every fitter but ``RidgeFitter`` itself is named in the report under
``construction.fitter``, with its settings. A report without that entry is the study's own ridge.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any, ClassVar, Protocol

from tessera_trading_forecast.baselines import RidgeModel

from .persistence import (
    ARM,
    BLENDED,
    OBJECTIVES,
    PLAIN,
    PersistenceData,
    TrainingSet,
    fit_ridge_objective,
    require_fitter_objective,
)
from .prereg import EVIDENCE, DiagnosticsRefused

Matrix = Sequence[Sequence[float]]
Predict = Callable[[Matrix], Sequence[float]]
#: ``trainer(features, labels, params, num_boost_round)`` returns the fitted model's predict.
Trainer = Callable[[Matrix, Sequence[float], Mapping[str, Any], int], Predict]

LIGHTGBM_ROUNDS = 200
LIGHTGBM_PARAMS: Mapping[str, Any] = {
    "objective": "regression",
    "verbosity": -1,
    "seed": 0,
    "deterministic": True,
    "force_row_wise": True,
    "num_threads": 1,
    "learning_rate": 0.05,
    "num_leaves": 31,
    "min_data_in_leaf": 100,
    "lambda_l2": 1.0,
    "feature_fraction": 1.0,
}


class FittedModel(Protocol):
    """One output per row of features."""

    def predict(self, features: Matrix) -> Sequence[float]: ...


class Fitter(Protocol):
    """``objectives`` are those it can fit; a study refuses any other. ``settings`` is plain JSON
    that says how it fits, for the report. ``linear`` says whether ``fit`` returns a ``RidgeModel``;
    a fitter that says False is refused by a report of coefficients before anything is fitted."""

    name: ClassVar[str]
    objectives: ClassVar[tuple[str, ...]]
    linear: ClassVar[bool]

    def settings(self) -> Mapping[str, Any]: ...

    def fit(self, training: TrainingSet) -> FittedModel: ...


@dataclass(frozen=True)
class RidgeFitter:
    """The study's own ridge. The penalty is the training set's ``setup.ridge_penalty``."""

    name: ClassVar[str] = "ridge"
    objectives: ClassVar[tuple[str, ...]] = OBJECTIVES
    linear: ClassVar[bool] = True

    def settings(self) -> dict[str, Any]:
        return {}

    def fit(self, training: TrainingSet) -> RidgeModel:
        return fit_ridge_objective(training)


def fitter_construction(fitter: Fitter | None) -> dict[str, Any]:
    """What a report's ``construction`` adds for its fitter: nothing for the study's own ridge.

    The type is compared exactly, because a subclass of ``RidgeFitter`` can fit anything. The
    settings are nested, so that they cannot replace the name."""
    if fitter is None or type(fitter) is RidgeFitter:
        return {}
    return {"fitter": {"name": fitter.name, "settings": dict(fitter.settings())}}


@dataclass(frozen=True)
class TrainedModel:
    """What a trainer returned. A wrong number of predictions is refused."""

    predictor: Predict

    def predict(self, features: Matrix) -> list[float]:
        found = [float(value) for value in self.predictor(features)]
        if len(found) != len(features):
            raise DiagnosticsRefused("fitter_output_invalid", "needs one prediction per row")
        return found


def require_registered_synthetic(training: TrainingSet) -> None:
    """Refuse data other than what ``cell_data`` synthesized for the training set's own
    pre-registration."""
    # Exact types: a subclass could derive its rows from anywhere.
    if type(training) is not TrainingSet or type(training.data) is not PersistenceData:
        raise DiagnosticsRefused("not_synthetic", "takes a TrainingSet, not rows or matrices")
    prereg, data = training.prereg, training.data
    origin = data.origin
    if (
        origin is None
        or data.panel.label != EVIDENCE
        or origin.spec not in [prereg.synth_spec(cell, ARM, ()) for cell in prereg.cells]
        or origin.content_digest != data.content_digest
    ):
        raise DiagnosticsRefused(
            "not_synthetic", "takes only data synthesized for a cell of the pre-registration"
        )


@dataclass(frozen=True)
class LightGBMFitter:
    """LightGBM on pre-registered synthetic data only. ``trainer_name`` is what the report says did
    the training, such as the library and its version. A stand-in has to say that it is one."""

    trainer: Trainer
    trainer_name: str

    name: ClassVar[str] = "lightgbm"
    objectives: ClassVar[tuple[str, ...]] = (PLAIN, BLENDED)
    linear: ClassVar[bool] = False

    def settings(self) -> dict[str, Any]:
        return {
            "trainer": self.trainer_name,
            "params": dict(LIGHTGBM_PARAMS),
            "num_boost_round": LIGHTGBM_ROUNDS,
        }

    def fit(self, training: TrainingSet) -> TrainedModel:
        require_registered_synthetic(training)
        require_fitter_objective(self, training.objective)
        features, labels = training.matrix()
        return TrainedModel(self.trainer(features, labels, dict(LIGHTGBM_PARAMS), LIGHTGBM_ROUNDS))

"""A synthetic research module for core's tests. Test fixtures only: never shipped.

It has the same interface a real domain module (such as Trading) has, with invented content,
so core's module governance, experiment, pin and check tests run without any optional
distribution installed: a manifest with a namespaced metric vocabulary and required checks, an
instance config that names a locked plan experiment, an experiment extension model, and a
split policy that parameterises the base ``purged_walk_forward`` kind. It fetches, buys and
connects to nothing.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, model_validator

from tessera_control.research_models import StrictResearchRequest
from tessera_control.research_modules import MetricVocabularyEntry, ResearchModuleManifest

MODULE_ID = "tessera.synthetic"
EXPERIMENT_EXTENSION_NAMESPACE = "synthetic"
SYNTHETIC_METRIC_CATEGORIES: dict[str, tuple[str, str]] = {
    "synthetic.rank_ic": ("Rank IC", "correlation"),
    "synthetic.net_sharpe": ("Net Sharpe", "annualized ratio"),
    "synthetic.deflated_sharpe": ("Deflated Sharpe", "probability"),
    "synthetic.turnover": ("Turnover", "fraction per session"),
}
# Check ids a campaign that pins this module may not skip (core's registry knows all four).
REQUIRED_CHECKS = (
    "purged_walk_forward",
    "lookahead_reidentification",
    "beat_baseline_and_null",
    "kill_rule",
)

Text = Annotated[str, StringConstraints(min_length=1, max_length=4000)]
Day = Annotated[str, StringConstraints(pattern=r"^\d{4}-\d{2}-\d{2}$")]
ExperimentRef = Annotated[str, StringConstraints(pattern=r"^rexp_[0-9a-f]{32}@[0-9a-f]{64}$")]


class _Card(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class WalkForward(_Card):
    start: Day
    end: Day
    test_years: Annotated[list[int], Field(min_length=1, max_length=200)]


class Holdout(_Card):
    start: Day
    end: Day


class Scoring(_Card):
    """Pre-registered scoring terms: a gate score reads these from the locked plan."""

    bps_per_turn: Annotated[float, Field(ge=0, le=100_000)]
    kill_threshold: Annotated[float, Field(ge=-1000, le=1000)]
    evidence_class: Literal["replay", "revised"]
    periods_per_year: Annotated[int, Field(ge=1, le=100_000)]
    # The bootstrap is pre-registered too, so a caller cannot search seeds (R-4).
    n_resamples: Annotated[int, Field(ge=20, le=5000)]
    seed: Annotated[int, Field(ge=0, le=2**32 - 1)]


class SyntheticExperiment(_Card):
    """The format of the synthetic module's plan experiment. Values are invented."""

    status: Literal["EXAMPLE", "DRAFT", "LOCKED"]
    status_note: Text
    module_id: Literal["tessera.synthetic"]
    walk_forward: WalkForward
    embargo_sessions: Annotated[int, Field(ge=0, le=10_000)]
    label_horizon_sessions: Annotated[int, Field(ge=1, le=10_000)]
    sealed_holdout: Holdout
    scoring: Scoring
    required_checks: list[Literal[REQUIRED_CHECKS]]  # type: ignore[valid-type]
    kill_rule: Text
    metric_categories: list[Text]

    @model_validator(mode="after")
    def _coherent(self) -> SyntheticExperiment:
        walk = self.walk_forward
        years = (int(walk.start[:4]), int(walk.end[:4]))
        if any(not years[0] <= year <= years[1] for year in walk.test_years):
            raise ValueError("test_years must lie within start..end")
        if self.embargo_sessions < self.label_horizon_sessions:
            raise ValueError("embargo_sessions must be at least label_horizon_sessions")
        if self.sealed_holdout.start <= walk.end:
            raise ValueError("sealed_holdout must start after walk_forward.end")
        if sorted(self.required_checks) != sorted(REQUIRED_CHECKS):
            raise ValueError("required_checks must be exactly the module's required checks")
        return self


class SyntheticModuleConfig(StrictResearchRequest):
    """Instance settings: the locked plan experiment the module reads (ADR 0194)."""

    experiment_ref: ExperimentRef


def config_model() -> type[SyntheticModuleConfig]:
    return SyntheticModuleConfig


def experiment_extension_model() -> type[SyntheticExperiment]:
    return SyntheticExperiment


def manifest() -> ResearchModuleManifest:
    return ResearchModuleManifest(
        module_id=MODULE_ID,
        module_version="0.0.1",
        contract_version="1",
        display_name="Synthetic",
        domain="synthetic",
        interfaces=["MetricVocabulary", "SplitPolicy"],
        required_checks=list(REQUIRED_CHECKS),
        metric_vocabulary=[
            MetricVocabularyEntry(name=name, display_name=label, unit=unit)
            for name, (label, unit) in SYNTHETIC_METRIC_CATEGORIES.items()
        ],
    )


def validate_experiment(data: Any) -> dict[str, Any]:
    return SyntheticExperiment.model_validate(data).model_dump(mode="json")


def example_experiment() -> dict[str, Any]:
    """The EXAMPLE experiment (status EXAMPLE: a config may never name it)."""
    return validate_experiment(
        {
            "status": "EXAMPLE",
            "status_note": "EXAMPLE ONLY. Invented values for tests.",
            "module_id": MODULE_ID,
            "walk_forward": {
                "start": "2000-01-01",
                "end": "2009-12-31",
                "test_years": [2005, 2006, 2007, 2008, 2009],
            },
            "embargo_sessions": 3,
            "label_horizon_sessions": 1,
            "sealed_holdout": {"start": "2010-01-01", "end": "2010-12-31"},
            "scoring": {
                "bps_per_turn": 5.0,
                "kill_threshold": 0.0,
                "evidence_class": "replay",
                "periods_per_year": 252,
                "n_resamples": 200,
                "seed": 0,
            },
            "required_checks": list(REQUIRED_CHECKS),
            "kill_rule": "EXAMPLE: stop when the net result is not above zero.",
            "metric_categories": list(SYNTHETIC_METRIC_CATEGORIES),
        }
    )


ExperimentResolver = Callable[[str, str, str], dict[str, Any]]


def load_experiment(
    config: SyntheticModuleConfig | dict | None, *, resolve: ExperimentResolver | None = None
) -> dict[str, Any]:
    """The ``synthetic`` extension of the locked plan the config names. No default: no config,
    or no resolver, refuses; so does the EXAMPLE."""
    if config is None:
        raise ValueError("the synthetic module needs a locked plan experiment; none is set")
    if not isinstance(config, SyntheticModuleConfig):
        config = SyntheticModuleConfig.model_validate(config)
    if resolve is None:
        raise ValueError("experiment_ref needs an experiment resolver")
    experiment_id, digest = config.experiment_ref.split("@", 1)
    experiment = validate_experiment(resolve(experiment_id, digest, EXPERIMENT_EXTENSION_NAMESPACE))
    if experiment["status"] == "EXAMPLE":
        raise ValueError("a configured plan experiment must not be the EXAMPLE")
    if experiment["status"] != "LOCKED":
        raise ValueError("a configured plan experiment must have status LOCKED")
    return experiment


def validate_instance_config(config: dict[str, Any], *, resolve: ExperimentResolver) -> None:
    load_experiment(config, resolve=resolve)


def split_policy_kind() -> str:
    return "purged_walk_forward"


def split_policy(
    config: SyntheticModuleConfig | dict | None = None, *, resolve: ExperimentResolver | None = None
) -> dict:
    experiment = load_experiment(config, resolve=resolve)
    walk = experiment["walk_forward"]
    return {
        "kind": "purged_walk_forward",
        "key": "session_day",
        "embargo_sessions": experiment["embargo_sessions"],
        "label_horizon_sessions": experiment["label_horizon_sessions"],
        "start": walk["start"],
        "end": walk["end"],
        "test_years": walk["test_years"],
        "holdout": dict(experiment["sealed_holdout"]),
    }

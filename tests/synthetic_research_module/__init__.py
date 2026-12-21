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

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    SerializerFunctionWrapHandler,
    StrictBool,
    StringConstraints,
    field_validator,
    model_serializer,
    model_validator,
)

from tessera_control.campaign_models import Key, MetricName
from tessera_control.research_models import StrictResearchRequest
from tessera_control.research_modules import (
    InstanceConfigRefused,
    MetricVocabularyEntry,
    ResearchModuleManifest,
)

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
Identifier = Annotated[str, StringConstraints(pattern=r"^[a-z][a-z0-9_]{0,63}$")]
Sha256 = Annotated[str, StringConstraints(pattern=r"^[0-9a-f]{64}$")]
ClaimScope = Annotated[str, StringConstraints(pattern=r"^[a-z0-9][a-z0-9._:/-]{0,127}$")]


class _Card(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class WalkForward(_Card):
    start: Day
    end: Day
    test_years: Annotated[list[int], Field(min_length=1, max_length=200)]


class _OmitNone(_Card):
    """Optional keys are left out of the dump when unset, as in Trading."""

    @model_serializer(mode="wrap")
    def _omit_none(self, handler: SerializerFunctionWrapHandler) -> dict[str, Any]:
        return {key: value for key, value in handler(self).items() if value is not None}


class HoldoutSnapshot(_Card):
    snapshot_id: Annotated[str, StringConstraints(min_length=1, max_length=200)]
    digest: Sha256


class HoldoutStatistic(_OmitNone):
    """Mirrors Trading's ``sealed_holdout.statistic`` (ADR 0343); an empty ``report`` is
    omitted from the dump."""

    metric: MetricName
    report: Annotated[list[MetricName], Field(max_length=8)] | None = None
    model_inputs: Annotated[list[Key], Field(min_length=1, max_length=8)]

    @field_validator("report")
    @classmethod
    def _empty_report_is_absent(cls, value: list[str] | None) -> list[str] | None:
        return value or None

    @model_validator(mode="after")
    def _distinct(self) -> HoldoutStatistic:
        report = self.report or []
        if len(set(report)) != len(report) or self.metric in report:
            raise ValueError("sealed_holdout.statistic.report repeats a metric")
        if len(set(self.model_inputs)) != len(self.model_inputs):
            raise ValueError("sealed_holdout.statistic.model_inputs repeats an input")
        return self


class Holdout(_OmitNone):
    """The sealed window; ``snapshot``, ``claim_scope`` and ``statistic`` mirror Trading's (all
    omitted when unset here, since this module never dumped a ``snapshot`` key)."""

    start: Day
    end: Day
    snapshot: HoldoutSnapshot | None = None
    claim_scope: ClaimScope | None = None
    # ADR 0345, as in Trading: the connectors whose rows dated start..end are sealed.
    connectors: (
        Annotated[
            list[
                Annotated[str, StringConstraints(pattern=r"^[a-z][a-z0-9_]*(\.[a-z][a-z0-9_]*)*$")]
            ],
            Field(min_length=1, max_length=16),
        ]
        | None
    ) = None
    statistic: HoldoutStatistic | None = None

    @model_validator(mode="after")
    def _claim_needs_snapshot(self) -> Holdout:
        if self.claim_scope is not None and self.snapshot is None:
            raise ValueError("sealed_holdout.claim_scope requires sealed_holdout.snapshot")
        if self.statistic is not None and self.claim_scope is None:
            raise ValueError("sealed_holdout.statistic requires sealed_holdout.claim_scope")
        return self


class ScoringSeries(_Card):
    kind: Literal["reference_adjusted"]


class ScoringCriterion(_OmitNone):
    name: Identifier
    statistic: Literal["mean"]
    level: Annotated[float, Field(gt=0.5, lt=1, allow_inf_nan=False)]
    block_size: Annotated[int, Field(ge=1)] | None = None
    kill_when: Literal["interval_low_le", "estimate_le"]
    threshold: Annotated[float, Field(allow_inf_nan=False)]


class ScoringDeclaration(_OmitNone):
    name: Identifier
    kind: Literal["row_exclusion"]
    rule_id: Annotated[str, StringConstraints(min_length=1, max_length=200)]
    basis: Identifier | None = None


class ScoringDiagnostic(_OmitNone):
    label: Identifier
    bps_per_turn: Annotated[float, Field(ge=0, le=100_000, allow_inf_nan=False)]
    series: Literal["absolute", "reference_adjusted", "reference_unit_scale"] | None = None


class ScoringPrerequisite(_OmitNone):
    label: Identifier
    stage: Key
    output: Annotated[str, StringConstraints(min_length=1, max_length=4000)]
    detects_edge: StrictBool | None = None


def _unique(values: list[str], what: str) -> None:
    if len(set(values)) != len(values):
        raise ValueError(f"scoring.{what} repeats a name")


class Scoring(_OmitNone):
    """Pre-registered scoring terms: a gate score reads these from the locked plan."""

    bps_per_turn: Annotated[float, Field(ge=0, le=100_000, allow_inf_nan=False)]
    kill_threshold: Annotated[float, Field(ge=-1000, le=1000, allow_inf_nan=False)]
    evidence_class: Literal["replay", "revised"]
    periods_per_year: Annotated[int, Field(ge=1, le=100_000)]
    # The bootstrap is pre-registered too, so a caller cannot search seeds (R-4).
    n_resamples: Annotated[int, Field(ge=20, le=5000)]
    seed: Annotated[int, Field(ge=0, le=2**32 - 1)]
    series: ScoringSeries | None = None
    criteria: Annotated[list[ScoringCriterion], Field(min_length=1, max_length=8)] | None = None
    declarations: Annotated[list[ScoringDeclaration], Field(min_length=1, max_length=8)] | None = (
        None
    )
    diagnostics: Annotated[list[ScoringDiagnostic], Field(min_length=1, max_length=32)] | None = (
        None
    )
    prerequisites: (
        Annotated[list[ScoringPrerequisite], Field(min_length=1, max_length=8)] | None
    ) = None
    # The campaign stage whose output is the gate score's returns; absent means any gate stage.
    gate_stage: Key | None = None
    # Mirrors Trading's: present only as true, the plan takes no score.
    unscored: StrictBool | None = None

    @model_validator(mode="after")
    def _distinct_names(self) -> Scoring:
        _unique([c.name for c in self.criteria or ()], "criteria")
        _unique([d.name for d in self.declarations or ()], "declarations")
        labels = [d.label for d in self.diagnostics or ()]
        _unique(labels, "diagnostics")
        if "gate" in labels:
            raise ValueError("a scoring diagnostic may not be labelled gate")
        if self.unscored is False:
            raise ValueError("scoring.unscored may only be true; omit it for a scored plan")
        if self.unscored:
            for name in (
                "gate_stage",
                "series",
                "criteria",
                "declarations",
                "diagnostics",
                "prerequisites",
            ):
                if getattr(self, name) is not None:
                    raise ValueError(
                        f"scoring.unscored excludes scoring.{name}: an unscored plan takes no score"
                    )
        return self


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
        if self.scoring.unscored and self.sealed_holdout.claim_scope is not None:
            raise ValueError("an unscored plan authorises no sealed-holdout claim")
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
        raise InstanceConfigRefused(
            "plan_status_example", "a configured plan experiment must not be the EXAMPLE"
        )
    if experiment["status"] != "LOCKED":
        raise InstanceConfigRefused(
            "plan_status_not_locked", "a configured plan experiment must have status LOCKED"
        )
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
        "holdout": {
            key: value for key, value in experiment["sealed_holdout"].items() if key != "connectors"
        },
    }


def plan_sealed_inputs(extension: dict) -> list[dict]:
    """Core plan-seal hook, as in Trading: the pinned sealed-holdout snapshot, if any."""
    experiment = SyntheticExperiment.model_validate(extension)
    snapshot = experiment.sealed_holdout.snapshot
    if snapshot is None:
        return []
    return [
        {"name": "sealed_holdout", "snapshot_id": snapshot.snapshot_id, "digest": snapshot.digest}
    ]


def plan_sealed_windows(extension: dict) -> list[dict]:
    """Core sealed-window hook, as in Trading: one window per ``sealed_holdout.connectors``."""
    holdout = SyntheticExperiment.model_validate(extension).sealed_holdout
    return [
        {"name": "sealed_holdout", "connector_id": cid, "start": holdout.start, "end": holdout.end}
        for cid in holdout.connectors or ()
    ]

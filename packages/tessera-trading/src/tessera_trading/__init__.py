"""Trading secondary research module: vocabulary, split policy, and the experiment format.

This package does not fetch, purchase, or connect to a vendor or broker. Installing
it only makes the module discoverable; it is active on an instance only after an
approved enable proposal (ADR 0192). Vocabulary is declared as manifest data; there
is no ``register()`` hook.

The package ships the plan experiment *format* (a JSON Schema) and a clearly
labelled EXAMPLE experiment with illustrative values. An instance's real experiment is private
to that instance and governed: the instance config names a locked plan experiment
(``experiment_ref``, ADR 0194) whose ``trading`` extension is the experiment. The module
cannot run, score or gate anything without one, and it never falls back to the EXAMPLE
(maintainer, decision D-4, 2026-11-25). The one other instance config is
``{"mode": "data_only"}``: the owner enables the module's data plane (vendor ingest, the
security master) before any plan is locked, and every hook that reads a plan keeps refusing.
"""

from __future__ import annotations

import hashlib
import json
import math
from collections.abc import Callable
from datetime import date
from importlib.resources import files
from pathlib import Path
from typing import Annotated, Any, Literal

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    SerializerFunctionWrapHandler,
    StrictBool,
    StrictInt,
    StringConstraints,
    field_validator,
    model_serializer,
    model_validator,
)

from tessera_control.campaign_models import Key, MetricName, folder_path_problem
from tessera_control.research_models import StrictResearchRequest
from tessera_control.research_modules import (
    InstanceConfigRefused,
    MetricVocabularyEntry,
    ResearchModuleManifest,
)
from tessera_trading.delisting import (
    DELISTING_BOUNDS_NOT_PLANNED,
    DELISTING_PIN_NAME,
    PLACEHOLDER_DIGEST,
    delisting_bounds_problem,
    delisting_pin_problem,
    pinned_inputs,
)
from tessera_trading.fold_tail import (
    MAX_TAIL_DAYS,
    check_tail_matches_plan,
    parse_test_input_tail,
    split_policy_entries,
)
from tessera_trading.scoring import (  # noqa: F401 - re-export
    periods_bytes,
    write_declaration_output,
    write_periods_output,
    write_series_output,
)
from tessera_trading.turnover import check_cost_declaration

MODULE_ID = "tessera.trading"
TRADING_METRIC_CATEGORIES: dict[str, tuple[str, str]] = {
    "trading.rank_ic": ("Rank IC", "correlation"),
    "trading.net_sharpe": ("Net Sharpe", "annualized ratio"),
    "trading.deflated_sharpe": ("Deflated Sharpe", "probability"),
    "trading.turnover": ("Turnover", "fraction per session"),
    "trading.drawdown": ("Drawdown", "fraction"),
    "trading.factor_residual": ("Factor residual", "return"),
}
# Check ids a campaign that pins this module may not skip.
REQUIRED_CHECKS = (
    "purged_walk_forward",
    "lookahead_reidentification",
    "beat_baseline_and_null",
    "kill_rule",
)
EXAMPLE_EXPERIMENT_FILE = "example_experiment.json"
EXPERIMENT_SCHEMA_FILE = "experiment.schema.json"
MAX_EXPERIMENT_BYTES = 1_000_000

Text = Annotated[str, StringConstraints(min_length=1, max_length=4000)]
Day = Annotated[str, StringConstraints(pattern=r"^\d{4}-\d{2}-\d{2}$")]
Sha256 = Annotated[str, StringConstraints(pattern=r"^[0-9a-f]{64}$")]
# ADR 0194: ``rexp_<32 hex>@<content sha256>`` names a locked experiment version.
ExperimentRef = Annotated[str, StringConstraints(pattern=r"^rexp_[0-9a-f]{32}@[0-9a-f]{64}$")]
# A plan-chosen name for a criterion, declaration or diagnostic.
Identifier = Annotated[str, StringConstraints(pattern=r"^[a-z][a-z0-9_]{0,63}$")]
# The core campaign ``ClaimScope`` pattern (``tessera_control.campaign_models``).
ClaimScope = Annotated[str, StringConstraints(pattern=r"^[a-z0-9][a-z0-9._:/-]{0,127}$")]
# The core data API's connector id (``tessera_control.research_data_api.ConnectorId``).
ConnectorId = Annotated[
    str,
    StringConstraints(
        pattern=r"^[a-z][a-z0-9_]*(\.[a-z][a-z0-9_]*)*$", min_length=1, max_length=128
    ),
]
# A dated-row field name (``tessera_control.dated_rows``).
FieldName = Annotated[str, StringConstraints(pattern=r"^[^\x00-\x1f\x7f]{1,256}$")]
OutputPath = Annotated[str, StringConstraints(min_length=1, max_length=4000)]
Bps = Annotated[float, Field(ge=0, le=100_000, allow_inf_nan=False)]
Alpha = Annotated[float, Field(gt=0, lt=1, allow_inf_nan=False)]
Multiplier = Annotated[float, Field(gt=0, le=1000, allow_inf_nan=False)]
EXPERIMENT_EXTENSION_NAMESPACE = "trading"
# Refusal code of every plan read while the module is enabled ``data_only``.
PLAN_NOT_CONFIGURED_DATA_ONLY = "plan_not_configured_data_only"


class _Card(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class WalkForward(_Card):
    start: Day
    end: Day
    folds: Text
    test_years: Annotated[list[int], Field(min_length=1, max_length=200)]
    keying: Text
    one_split_lock_per_fold: bool


class Labels(_Card):
    primary: Text
    residualization: Text | None = None
    diagnostic: Text | None = None


class Models(_Card):
    baseline: Text
    second_baseline: Text | None = None
    normalization: Text
    excluded_inputs: list[Text] = []


class Portfolio(_Card):
    side: Text
    selection: Text
    weighting: Text
    gross_exposure: Annotated[float, Field(gt=0)]
    single_name_cap: Annotated[float, Field(gt=0, le=1)]
    no_trade_band_bps: Annotated[float, Field(ge=0)]
    turnover_definition: Text


class DeflatedSharpe(_Card):
    method: Text
    attempt_counting: Text
    non_normality: Text


class _OmitNone(_Card):
    """A card part whose optional keys are left out of the dump when unset, so a plan that
    does not set them keeps the bytes (and the digest) it had before they existed."""

    @model_serializer(mode="wrap")
    def _omit_none(self, handler: SerializerFunctionWrapHandler) -> dict[str, Any]:
        return {key: value for key, value in handler(self).items() if value is not None}


def _plan_output_path(value: str, what: str) -> str:
    """A plan output path is compared exactly with a declared one, so it keeps one spelling."""
    problem = folder_path_problem(value)
    if problem is None and value != value.strip():
        problem = "must not start or end with whitespace"
    if problem is not None:
        raise ValueError(f"{what} {problem}")
    return value


class HoldoutSnapshot(_Card):
    """A reference to the snapshot cut for the sealed window: its id and digest, never data."""

    snapshot_id: Annotated[str, StringConstraints(min_length=1, max_length=200)]
    digest: Sha256


class HoldoutStatistic(_OmitNone):
    """The holdout statistic one opening of the sealed holdout reports (ADR 0343).

    ``metric`` is the one value that is the holdout statistic; ``report`` lists up to eight
    further metrics the holdout stage may record (counts, sanity values); ``model_inputs``
    names the one to eight stage inputs that carry the models scored, so its length is the
    plan's limit on models per opening. Core refuses a holdout stage whose metrics are not
    exactly ``metric`` and ``report`` (``holdout_statistic_not_planned``), or whose inputs are
    not exactly the holdout input, ``model_inputs`` and inputs whose digest is a
    ``pinned_inputs`` value (``holdout_inputs_not_planned``). An empty ``report`` is left out
    of the dump, as an omitted one is."""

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
        if len(set(report)) != len(report):
            raise ValueError("sealed_holdout.statistic.report repeats a metric")
        if self.metric in report:
            raise ValueError("sealed_holdout.statistic.report repeats the statistic's metric")
        if len(set(self.model_inputs)) != len(self.model_inputs):
            raise ValueError("sealed_holdout.statistic.model_inputs repeats an input")
        return self


class GateCardStatistic(_Card):
    """The pass rule: ``metric`` ``comparison`` ``threshold``. ``definition`` is text."""

    metric: MetricName
    definition: Text
    comparison: Literal["gt"]
    threshold: Annotated[float, Field(allow_inf_nan=False)]


class FrozenSource(_Card):
    """The stage and output path one model input must come from. It holds no digest: the plan
    locks before any model exists, and the approved holdout spec pins the sha256."""

    stage: Key
    output: OutputPath

    @field_validator("output")
    @classmethod
    def _relative_output(cls, value: str) -> str:
        return _plan_output_path(value, "sealed_holdout.gate_card.frozen_from output")


class PostScoreRelease(_Card):
    """Which connectors' sealed window may be released, once, after the claim closes."""

    connectors: Annotated[list[ConnectorId], Field(min_length=1, max_length=16)]
    after: Literal["scored", "scored_or_spent"]


class HoldoutGateCard(_OmitNone):
    """The pre-registered verdict of the one holdout opening.

    ``frozen_from`` names, for every ``statistic.model_inputs`` entry, where the model must
    come from. ``frozen_code`` names ``pinned_inputs`` entries. ``alpha_slice`` is a label of
    ``error_budget_allocation``. An opening with fewer than ``min_periods`` periods, read from
    ``periods_metric``, does not pass."""

    version: Literal["tessera-holdout-gate-card-v1"]
    statistic: GateCardStatistic
    periods_metric: MetricName
    min_periods: Annotated[StrictInt, Field(ge=2, le=1_000_000)]
    alpha_slice: Identifier
    frozen_from: Annotated[dict[Key, FrozenSource], Field(min_length=1, max_length=8)]
    frozen_code: Annotated[list[Identifier], Field(min_length=1, max_length=32)] | None = None
    on_fail: Literal["programme_stop"]
    on_fail_text: Text
    on_pass_text: Text
    post_score_release: PostScoreRelease | None = None

    @model_validator(mode="after")
    def _distinct(self) -> HoldoutGateCard:
        code = self.frozen_code or []
        if len(set(code)) != len(code):
            raise ValueError("sealed_holdout.gate_card.frozen_code repeats a name")
        release = self.post_score_release
        if release is not None and len(set(release.connectors)) != len(release.connectors):
            raise ValueError("sealed_holdout.gate_card.post_score_release repeats a connector")
        return self


class SealedHoldout(_Card):
    """The sealed window, cut out at ingest and claimed at most once. The core check requires
    every walk-forward lock to carry a holdout partition inside this window.

    ``snapshot`` pins the snapshot cut for that window and seals it: only the holdout stage
    this plan authorises may receive it. The pin exempts no input from the fold-end bound.

    ``claim_scope`` (optional, needs ``snapshot``) names the one holdout claim this plan
    authorises on the pinned snapshot. Absent, the plan authorises no claim. It is left out of
    the dump when unset, so a plan without it keeps its digest; ``snapshot`` dumps as before,
    ``null`` included.

    ``seal_waiver`` (optional, excludes ``snapshot``) states why a LOCKED plan seals nothing.
    Without it, the instance-config hook refuses a LOCKED plan whose ``snapshot`` is null; the
    plan itself still parses. It is left out of the dump when unset.

    ``connectors`` (optional, 1-16 distinct connector ids) seals the window by date (ADR
    0345): once a version naming them is LOCKED, no cut or export of those connectors whose
    event range can meet ``start``..``end`` (inclusive UTC days) leaves the data API, for
    any principal, permanently. With ``connectors`` set, ``start`` and ``end`` must be
    calendar days, ``start`` on or before ``end``. It is left out of the dump when unset, so
    a plan without it keeps its digest and seals no window.

    ``statistic`` (optional, needs ``claim_scope``) types the holdout statistic and bounds what
    the one opening reports and reads (``HoldoutStatistic``, ADR 0343). It is left out of the
    dump when unset, so a plan without it keeps its digest and its split policy.

    ``gate_card`` (optional, needs ``claim_scope`` and ``statistic``) pre-registers the verdict
    (``HoldoutGateCard``). It too is left out of the dump when unset."""

    description: Text
    start: Day
    end: Day
    snapshot: HoldoutSnapshot | None = None
    claim_scope: ClaimScope | None = None
    seal_waiver: Text | None = None
    connectors: (
        Annotated[
            list[ConnectorId],
            Field(min_length=1, max_length=16, examples=[["example.connector"]]),
        ]
        | None
    ) = None
    statistic: HoldoutStatistic | None = None
    gate_card: HoldoutGateCard | None = None

    @model_validator(mode="after")
    def _claim_needs_snapshot(self) -> SealedHoldout:
        if self.claim_scope is not None and self.snapshot is None:
            raise ValueError("sealed_holdout.claim_scope requires sealed_holdout.snapshot")
        if self.statistic is not None and self.claim_scope is None:
            raise ValueError("sealed_holdout.statistic requires sealed_holdout.claim_scope")
        if self.seal_waiver is not None and self.snapshot is not None:
            raise ValueError("sealed_holdout.seal_waiver excludes sealed_holdout.snapshot")
        if self.seal_waiver is not None and not self.seal_waiver.strip():
            raise ValueError("sealed_holdout.seal_waiver must state a reason, not whitespace")
        if self.connectors is not None:
            if len(set(self.connectors)) != len(self.connectors):
                raise ValueError("sealed_holdout.connectors repeats a connector")
            # ADR 0345: core reads the window as two real UTC days, so a plan naming
            # connectors must carry them. ``Day`` itself stays a pattern: tightening it would
            # make an already-locked plan with an impossible day unreadable.
            try:
                start, end = date.fromisoformat(self.start), date.fromisoformat(self.end)
            except ValueError:
                raise ValueError(
                    "sealed_holdout.connectors needs start and end to be calendar days"
                ) from None
            if start > end:
                raise ValueError("sealed_holdout.connectors needs start on or before end")
        if self.gate_card is not None:
            self._check_gate_card(self.gate_card)
        return self

    def _check_gate_card(self, card: HoldoutGateCard) -> None:
        if self.claim_scope is None or self.statistic is None:
            raise ValueError(
                "sealed_holdout.gate_card requires sealed_holdout.claim_scope and"
                " sealed_holdout.statistic"
            )
        if card.statistic.metric != self.statistic.metric:
            raise ValueError(
                "sealed_holdout.gate_card.statistic.metric must be sealed_holdout.statistic.metric"
            )
        if card.periods_metric not in (self.statistic.report or ()):
            raise ValueError(
                "sealed_holdout.gate_card.periods_metric must be in sealed_holdout.statistic.report"
            )
        if set(card.frozen_from) != set(self.statistic.model_inputs):
            raise ValueError(
                "sealed_holdout.gate_card.frozen_from must name exactly"
                " sealed_holdout.statistic.model_inputs"
            )
        release = card.post_score_release
        if release is not None and not set(release.connectors) <= set(self.connectors or ()):
            raise ValueError(
                "sealed_holdout.gate_card.post_score_release.connectors must be among"
                " sealed_holdout.connectors"
            )

    @model_serializer(mode="wrap")
    def _omit_absent_claim(self, handler: SerializerFunctionWrapHandler) -> dict[str, Any]:
        data = handler(self)
        for key in ("claim_scope", "seal_waiver", "connectors", "statistic", "gate_card"):
            if data.get(key) is None:
                data.pop(key, None)
        return data


class ScoringSeries(_Card):
    """Which per-period series the gate scores. ``reference_adjusted`` means the scorer
    subtracts ``reference_scale * reference_return`` from each period's gross return before
    cost; absent means the absolute series."""

    kind: Literal["reference_adjusted"]


class ScoringCriterion(_OmitNone):
    """A pre-registered statistic of a named per-period evidence series. The scorer
    bootstraps it with the plan's ``n_resamples`` and ``seed``; it kills the gate when
    ``kill_when`` holds against ``threshold``. ``block_size`` absent means the default."""

    name: Identifier
    statistic: Literal["mean"]
    level: Annotated[float, Field(gt=0.5, lt=1, allow_inf_nan=False)]
    block_size: Annotated[int, Field(ge=1)] | None = None
    kill_when: Literal["interval_low_le", "estimate_le"]
    threshold: Annotated[float, Field(allow_inf_nan=False)]


class PlannedTestCriterion(_OmitNone):
    """A pre-registered group-sequential test that the series ``name`` plus ``margin`` has a
    mean above zero, at the alpha of the error-budget slice ``alpha_slice``. ``look_sizes``
    are cumulative period counts."""

    name: Identifier
    statistic: Literal["planned_test"]
    alpha_slice: Identifier
    look_sizes: Annotated[
        list[Annotated[StrictInt, Field(ge=1, le=1_000_000)]], Field(min_length=1, max_length=32)
    ]
    spending: Literal["pocock", "obrien_fleming"]
    margin: Annotated[float, Field(allow_inf_nan=False)] = 0.0
    hac_lags: Annotated[StrictInt, Field(ge=0, le=10_000)] | None = None

    @model_validator(mode="after")
    def _increasing(self) -> PlannedTestCriterion:
        sizes = self.look_sizes
        if any(later <= earlier for earlier, later in zip(sizes, sizes[1:], strict=False)):
            raise ValueError("scoring.criteria look_sizes must be strictly increasing")
        return self


class DieboldMarianoCriterion(_OmitNone):
    """A pre-registered Diebold-Mariano test that the loss series ``name`` is below the loss
    series ``loss_b``, at the alpha of the error-budget slice ``alpha_slice``."""

    name: Identifier
    statistic: Literal["diebold_mariano"]
    loss_b: Identifier
    horizon: Annotated[StrictInt, Field(ge=1, le=10_000)]
    alpha_slice: Identifier

    @model_validator(mode="after")
    def _two_series(self) -> DieboldMarianoCriterion:
        if self.loss_b == self.name:
            raise ValueError("scoring.criteria loss_b must be a different series from name")
        return self


Criterion = Annotated[
    ScoringCriterion | PlannedTestCriterion | DieboldMarianoCriterion,
    Field(discriminator="statistic"),
]


class ScoringDeclaration(_OmitNone):
    """A declaration file every gate stage must write and bind as an output. ``basis``
    optionally names the pinned input the rule read."""

    name: Identifier
    kind: Literal["row_exclusion"]
    rule_id: Annotated[str, StringConstraints(min_length=1, max_length=200)]
    basis: Identifier | None = None


class TrialCountDeclaration(_OmitNone):
    """A declaration of how many configurations each gate stage tried, at most
    ``max_configurations``. The count is declared by stage code, not observed."""

    name: Identifier
    kind: Literal["trial_count"]
    rule_id: Annotated[str, StringConstraints(min_length=1, max_length=200)]
    max_configurations: Annotated[StrictInt, Field(ge=1, le=1_000_000)]


Declaration = Annotated[ScoringDeclaration | TrialCountDeclaration, Field(discriminator="kind")]


class ScoringDiagnostic(_OmitNone):
    """A diagnostic the plan declares in advance: its terms come from here, not the caller."""

    label: Identifier
    bps_per_turn: Annotated[float, Field(ge=0, le=100_000, allow_inf_nan=False)]
    series: Literal["absolute", "reference_adjusted", "reference_unit_scale"] | None = None


class ScoringPrerequisite(_OmitNone):
    """A planned diagnostic that must be stored before a gate compute or record (core
    ``score_terms``, ADR 0344): its ``label`` (one of ``scoring.diagnostics``), the campaign
    stage and output path its returns must come from, and the optional pass condition on its
    result's ``detects_edge``. Without ``detects_edge`` it only has to be stored."""

    label: Identifier
    stage: Key
    output: Annotated[str, StringConstraints(min_length=1, max_length=4000)]
    detects_edge: StrictBool | None = None

    @field_validator("output")
    @classmethod
    def _relative_output(cls, value: str) -> str:
        return _plan_output_path(value, "scoring.prerequisites output")


class CostLegs(_Card):
    """The evidence series holding each period's buys and sells (sums of absolute weight)."""

    buys: Identifier
    sells: Identifier


class CostBucket(_Card):
    """A cost bucket (such as a liquidity quantile), used by stress results only."""

    id: Identifier
    bps_per_side: Bps


class ScoringCost(_OmitNone):
    """What ``scoring.bps_per_turn`` means: the quoted cost, its basis and the turnover
    convention, which must imply it (``turnover_cost_mismatch``). The scored cost stays
    ``turnover * bps_per_turn``; ``buckets`` and ``period_multipliers`` (by year) serve
    ``scoring.stress`` only, and ``turnover_basis`` is declared text for auditors."""

    quoted_bps: Bps
    basis: Literal["per_side", "round_trip"]
    convention: Literal["half_sum", "sum_abs"]
    turnover_basis: Literal["previous_target", "drifted_pre_trade"]
    legs: CostLegs
    buckets: Annotated[list[CostBucket], Field(min_length=1, max_length=32)] | None = None
    period_multipliers: (
        Annotated[
            dict[Annotated[str, StringConstraints(pattern=r"^[0-9]{4}$")], Multiplier],
            Field(min_length=1, max_length=200),
        ]
        | None
    ) = None

    @model_validator(mode="after")
    def _distinct(self) -> ScoringCost:
        if self.legs.buys == self.legs.sells:
            raise ValueError("scoring.cost.legs must name two different series")
        _unique([bucket.id for bucket in self.buckets or ()], "cost.buckets")
        return self


class ScoringStress(_OmitNone):
    """A bucketed cost stress. ``required`` says what the stressed result must satisfy;
    ``report`` only records it."""

    label: Identifier
    all_multiplier: Multiplier | None = None
    bucket_multiplier: (
        Annotated[dict[Identifier, Multiplier], Field(min_length=1, max_length=32)] | None
    ) = None
    required: Literal["not_killed", "detects_edge", "report"]

    @model_validator(mode="after")
    def _multiplies(self) -> ScoringStress:
        if self.all_multiplier is None and self.bucket_multiplier is None:
            raise ValueError("a scoring.stress entry needs all_multiplier or bucket_multiplier")
        return self


class ScoringCapacity(_Card):
    """Declared capacity: the gate is killed when more than ``breach_fraction_max`` of the
    periods have a ``max_participation`` above ``max_participation_rate``."""

    min_capital_usd: Annotated[float, Field(gt=0, allow_inf_nan=False)]
    max_participation_rate: Annotated[float, Field(gt=0, le=1, allow_inf_nan=False)]
    adv_sessions: Annotated[StrictInt, Field(ge=1, le=10_000)]
    breach_fraction_max: Annotated[float, Field(ge=0, le=1, allow_inf_nan=False)]


class EffectiveTrials(_OmitNone):
    """How the deflated Sharpe's trial count is set; ``declared_min`` is a floor on it."""

    basis: Literal["ledger", "ledger_or_declared_min"]
    declared_min: Annotated[StrictInt, Field(ge=1, le=1_000_000)] | None = None

    @model_validator(mode="after")
    def _floor(self) -> EffectiveTrials:
        if (self.declared_min is not None) != (self.basis == "ledger_or_declared_min"):
            raise ValueError(
                "scoring.effective_trials.declared_min goes with basis ledger_or_declared_min only"
            )
        return self


class ScoringConcentration(_Card):
    """Kills a gate whose net return comes from too few calendar years."""

    group: Literal["calendar_year"]
    max_share: Annotated[float, Field(gt=0, le=1, allow_inf_nan=False)]
    min_positive_groups: Annotated[StrictInt, Field(ge=1, le=200)]


def _unique(values: list[str], what: str) -> None:
    if len(set(values)) != len(values):
        raise ValueError(f"scoring.{what} repeats a name")


# Refusal code (carried in the validation message): an output path with no stage to bind it to.
PLAN_GATE_OUTPUT_WITHOUT_STAGE = "plan_gate_output_without_stage"
# The scoring keys that describe a score, so an unscored plan may set none of them.
UNSCORED_EXCLUDES = (
    "gate_stage",
    "gate_output",
    "series",
    "criteria",
    "declarations",
    "diagnostics",
    "prerequisites",
    "cost",
    "stress",
    "capacity",
    "min_dsr_probability",
    "effective_trials",
    "concentration",
)


class Scoring(_OmitNone):
    """The pre-registered scoring terms. A gate score reads these from the locked plan and
    refuses a different value (core ``score_terms``); a caller never chooses them."""

    bps_per_turn: Annotated[float, Field(ge=0, le=100_000, allow_inf_nan=False)]
    kill_threshold: Annotated[float, Field(ge=-1000, le=1000, allow_inf_nan=False)]
    # ``live`` is only for a clock-sealed forward run, which v1 does not have.
    evidence_class: Literal["replay", "revised"]
    periods_per_year: Annotated[int, Field(ge=1, le=100_000)]
    # The bootstrap is pre-registered too, so a caller cannot search seeds (R-4).
    n_resamples: Annotated[int, Field(ge=20, le=5000)]
    seed: Annotated[int, Field(ge=0, le=2**32 - 1)]
    # Optional, and omitted from the dump when unset (the plan digest does not move).
    series: ScoringSeries | None = None
    criteria: Annotated[list[Criterion], Field(min_length=1, max_length=8)] | None = None
    declarations: Annotated[list[Declaration], Field(min_length=1, max_length=8)] | None = None
    diagnostics: Annotated[list[ScoringDiagnostic], Field(min_length=1, max_length=32)] | None = (
        None
    )
    # Planned diagnostics to store before a gate compute or record; omitted when unset.
    prerequisites: (
        Annotated[list[ScoringPrerequisite], Field(min_length=1, max_length=8)] | None
    ) = None
    cost: ScoringCost | None = None
    stress: Annotated[list[ScoringStress], Field(min_length=1, max_length=4)] | None = None
    capacity: ScoringCapacity | None = None
    # The gate is killed when the deflated-Sharpe probability is below this.
    min_dsr_probability: Annotated[float, Field(ge=0.5, le=1, allow_inf_nan=False)] | None = None
    effective_trials: EffectiveTrials | None = None
    concentration: ScoringConcentration | None = None
    # The campaign stage whose output is the gate score's returns; absent means any gate stage.
    gate_stage: Key | None = None
    # The output path on the scored stage that must hold the returns; absent means any output.
    gate_output: Annotated[str, StringConstraints(min_length=1, max_length=4000)] | None = None
    # Present only as ``true``: the plan takes no score, ever (no gate stage, no gate or
    # diagnostic score, no holdout claim). Omitted from the dump when unset, so a plan without
    # it keeps its digest; the base terms above stay required and are inert under it.
    unscored: StrictBool | None = None

    @field_validator("gate_output")
    @classmethod
    def _relative_output(cls, value: str | None) -> str | None:
        problem = None if value is None else folder_path_problem(value)
        if problem is None and value is not None and value != value.strip():
            # The binding compares this string exactly with the scored stage's declared output
            # path. A declared path may in principle carry edge whitespace, but a plan path
            # that does would refuse every score or bind a path that only looks like another,
            # so the plan keeps one unambiguous spelling.
            problem = "must not start or end with whitespace"
        if problem is not None:
            raise ValueError(f"scoring.gate_output {problem}")
        return value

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
            for name in UNSCORED_EXCLUDES:
                if getattr(self, name) is not None:
                    raise ValueError(
                        f"scoring.unscored excludes scoring.{name}: an unscored plan takes no score"
                    )
        elif self.gate_output is not None and self.gate_stage is None:
            # Without a named stage the path would bind on whichever gate stage matched first.
            raise ValueError(
                f"{PLAN_GATE_OUTPUT_WITHOUT_STAGE}: scoring.gate_output requires"
                " scoring.gate_stage, the stage whose output it names"
            )
        # After the unscored check, so an unscored plan that sets it is refused as unscored.
        required = [p.label for p in self.prerequisites or ()]
        _unique(required, "prerequisites")
        if not set(required) <= set(labels):
            raise ValueError("scoring.prerequisites names a label not in scoring.diagnostics")
        self._check_cost()
        # A slice is spent once, so two tests cannot share its alpha.
        _unique(self.alpha_slices(), "criteria alpha_slice")
        return self

    def _check_cost(self) -> None:
        if self.cost is not None:
            # ``TurnoverCostMismatch`` is a ValueError carrying ``turnover_cost_mismatch``.
            check_cost_declaration(
                convention=self.cost.convention,
                basis=self.cost.basis,
                quoted_bps=self.cost.quoted_bps,
                bps_per_turn=self.bps_per_turn,
            )
        if self.stress is None:
            return
        _unique([item.label for item in self.stress], "stress")
        buckets = {b.id for b in (self.cost.buckets if self.cost else None) or ()}
        if not buckets:
            raise ValueError("scoring.stress requires scoring.cost.buckets")
        if any(not set(item.bucket_multiplier or ()) <= buckets for item in self.stress):
            raise ValueError("scoring.stress names a bucket not in scoring.cost.buckets")

    def alpha_slices(self) -> list[str]:
        """The error-budget slice each planned criterion spends, in declared order."""
        return [
            item.alpha_slice
            for item in self.criteria or ()
            if not isinstance(item, ScoringCriterion)
        ]

    def gated_diagnostic(self, label: str) -> ScoringPrerequisite | None:
        """The prerequisite that gates the diagnostic ``label`` on ``detects_edge: true``."""
        return next(
            (p for p in self.prerequisites or () if p.label == label and p.detects_edge is True),
            None,
        )


class DelistingPolicyRef(_OmitNone):
    """The delisting-return policy every gate stage must receive and apply, pinned by the
    sha256 of its canonical file. Core refuses a gate score unless every gate stage received
    that file; the policy may be price-only and need not involve the security master. Its
    values are policy data on the instance, never in this plan.

    ``bounds: "dual"`` (optional) says the file is the dual-bound (v2) format. The plan must
    then gate the harsh returns and require the optimistic ones as a planned diagnostic
    (``delisting_bounds_not_planned`` otherwise). It is left out of the dump when unset."""

    policy_digest: Sha256
    accept_assumed: StrictBool = False
    bounds: Literal["dual"] | None = None


STRICT_SETTLED = "strict_settled"


class DataContract(_OmitNone):
    """How the plan's fold cuts are made. ``vintages`` keeps every release known at the cut;
    ``test_lookback_sessions`` is the history a test cut carries before its first test key;
    ``excluded_fields`` lists, by connector, fields no fold input may hold. A provisional
    ``replay_policy`` also needs a gated ``strict_settled`` diagnostic."""

    cut_mode: Literal["vintages", "latest"]
    cut_format: Literal["inline", "segmented"]
    test_lookback_sessions: Annotated[StrictInt, Field(ge=1, le=10_000)] | None = None
    excluded_fields: (
        Annotated[
            dict[ConnectorId, Annotated[list[FieldName], Field(min_length=1, max_length=1000)]],
            Field(min_length=1, max_length=16),
        ]
        | None
    ) = None
    replay_policy: Literal["strict_settled", "provisional_events", "provisional_all"] | None = None

    @model_validator(mode="after")
    def _distinct(self) -> DataContract:
        for connector, names in (self.excluded_fields or {}).items():
            if len(set(names)) != len(names):
                raise ValueError(f"data_contract.excluded_fields.{connector} repeats a field")
        return self


class ErrorBudgetSlice(_Card):
    label: Identifier
    alpha: Alpha


class ErrorBudgetAllocation(_Card):
    """The pre-registered split of the programme's error budget into labelled slices. What
    the slices leave of ``total_alpha`` is unallocated and can never be spent."""

    total_alpha: Alpha
    slices: Annotated[list[ErrorBudgetSlice], Field(min_length=1, max_length=32)]

    @model_validator(mode="after")
    def _within_total(self) -> ErrorBudgetAllocation:
        labels = [item.label for item in self.slices]
        if len(set(labels)) != len(labels):
            raise ValueError("error_budget_allocation.slices repeats a label")
        if math.fsum(item.alpha for item in self.slices) > self.total_alpha + 1e-12:
            raise ValueError("error_budget_allocation.slices add up to more than total_alpha")
        return self


class TestInputTailDeclaration(_Card):
    """How long after a fold's test end its event-bounded test inputs may be available
    (``days``) and the label horizon their event bound may reach (``horizon_sessions``, which
    must equal ``label_horizon_sessions``). See docs/trading-fold-inputs.md."""

    __test__ = False  # not a pytest class despite its name

    days: Annotated[StrictInt, Field(ge=1, le=MAX_TAIL_DAYS)]
    horizon_sessions: Annotated[StrictInt, Field(ge=1, le=10_000)]


class TradingExperiment(_Card):
    """The format of a Trading plan experiment. Values belong to the instance.

    ``test_input_tail`` is optional and left out of the dump when unset, so a plan without it
    keeps its digest and its split policy."""

    status: Literal["EXAMPLE", "DRAFT", "LOCKED"]
    status_note: Text
    program: Text
    module_id: Literal["tessera.trading"]
    calendar: Text
    period: Text
    walk_forward: WalkForward
    purge: Text
    embargo_sessions: Annotated[int, Field(ge=0, le=10_000)]
    label_horizon_sessions: Annotated[int, Field(ge=1, le=10_000)]
    sealed_holdout: SealedHoldout
    universe: Text
    delisting: Text
    delisting_policy_ref: DelistingPolicyRef
    labels: Labels
    honest_evaluation: Text
    models: Models
    portfolio: Portfolio
    cost_model: Text
    scoring: Scoring
    deflated_sharpe: DeflatedSharpe
    error_budget: Text
    planted_signal_and_null: Text
    required_checks: list[Literal[REQUIRED_CHECKS]]  # type: ignore[valid-type]
    features: Annotated[list[Text], Field(min_length=1, max_length=10_000)]
    kill_rule: Text
    metric_categories: list[Text]
    # Further inputs every gate stage, and every stage feeding one, must receive, by the
    # sha256 of the delivered file (feature code, parameters, image manifest...). Core refuses
    # a gate score unless each such stage's final attempt listed every digest as an input (a
    # feeding stage that output a pin owes only the others). Left out of the dump when unset
    # or empty, so a plan without it keeps its digest.
    pinned_inputs: Annotated[dict[Identifier, Sha256], Field(max_length=32)] | None = None
    test_input_tail: TestInputTailDeclaration | None = None
    data_contract: DataContract | None = None
    error_budget_allocation: ErrorBudgetAllocation | None = None

    @model_validator(mode="after")
    def _coherent(self) -> TradingExperiment:
        walk = self.walk_forward
        first_year, last_year = int(walk.start[:4]), int(walk.end[:4])
        if walk.start >= walk.end:
            raise ValueError("walk_forward.start must be before walk_forward.end")
        if len(set(walk.test_years)) != len(walk.test_years):
            raise ValueError("walk_forward.test_years repeats a year")
        if any(year < first_year or year > last_year for year in walk.test_years):
            raise ValueError("walk_forward.test_years must lie within start..end")
        if self.embargo_sessions < self.label_horizon_sessions:
            raise ValueError("embargo_sessions must be at least label_horizon_sessions")
        if (
            self.sealed_holdout.start <= walk.end
            or self.sealed_holdout.end < self.sealed_holdout.start
        ):
            raise ValueError("sealed_holdout must start after walk_forward.end")
        if sorted(self.required_checks) != sorted(REQUIRED_CHECKS):
            raise ValueError("required_checks must be exactly the module's required checks")
        for name, digest in (self.pinned_inputs or {}).items():
            if name == DELISTING_PIN_NAME:
                raise ValueError(
                    f"pinned_inputs may not name {DELISTING_PIN_NAME}; delisting_policy_ref pins it"
                )
            if digest == PLACEHOLDER_DIGEST:
                raise ValueError(f"pinned_inputs.{name} is the placeholder digest")
        if self.test_input_tail is not None:
            tail = parse_test_input_tail(self.test_input_tail.model_dump())
            check_tail_matches_plan(tail, label_horizon_sessions=self.label_horizon_sessions)
        if self.scoring.unscored and self.sealed_holdout.claim_scope is not None:
            raise ValueError("an unscored plan authorises no sealed-holdout claim")
        problem = delisting_bounds_problem(
            {
                "delisting_policy_ref": self.delisting_policy_ref.model_dump(),
                "scoring": self.scoring.model_dump(),
            }
        )
        if problem is not None:
            raise ValueError(f"{DELISTING_BOUNDS_NOT_PLANNED}: {problem}")
        self._check_slices_and_code()
        self._check_replay_policy()
        return self

    def _check_slices_and_code(self) -> None:
        card = self.sealed_holdout.gate_card
        criteria = self.scoring.alpha_slices()
        used = [*criteria, *([] if card is None else [card.alpha_slice])]
        allocation = self.error_budget_allocation
        labels = set() if allocation is None else {item.label for item in allocation.slices}
        unknown = sorted(set(used) - labels)
        if unknown:
            raise ValueError(
                f"alpha_slice {unknown[0]!r} is not a label of error_budget_allocation.slices"
            )
        if card is None:
            return
        if card.alpha_slice in criteria:
            raise ValueError(
                f"sealed_holdout.gate_card.alpha_slice {card.alpha_slice!r} is already a"
                " scoring criterion's; a slice is spent once"
            )
        if not set(card.frozen_code or ()) <= set(self.pinned_inputs or ()):
            raise ValueError("sealed_holdout.gate_card.frozen_code names no pinned_inputs entry")

    def _check_replay_policy(self) -> None:
        policy = None if self.data_contract is None else self.data_contract.replay_policy
        if policy in (None, STRICT_SETTLED):
            return
        gated = self.scoring.gated_diagnostic(STRICT_SETTLED)
        if gated is None or gated.stage != self.scoring.gate_stage:
            raise ValueError(
                f"data_contract.replay_policy {policy} requires a scoring.prerequisites entry"
                f" for a {STRICT_SETTLED} diagnostic on scoring.gate_stage with detects_edge true"
            )

    @model_serializer(mode="wrap")
    def _omit_absent_optionals(self, handler: SerializerFunctionWrapHandler) -> dict[str, Any]:
        # One serializer for every omit-when-unset plan field: pydantic keeps only one
        # model_serializer per class, so a second one would silently replace this one.
        data = handler(self)
        if not data.get("pinned_inputs"):
            data.pop("pinned_inputs", None)
        for key in ("test_input_tail", "data_contract", "error_budget_allocation"):
            if data.get(key) is None:
                data.pop(key, None)
        return data


def experiment_json_schema() -> dict[str, Any]:
    """The JSON Schema shipped as ``experiment.schema.json``."""
    schema = TradingExperiment.model_json_schema()
    return {"$schema": "https://json-schema.org/draft/2020-12/schema", **schema}


class TradingModuleConfig(StrictResearchRequest):
    """Instance settings: the locked plan experiment the module reads (ADR 0194), or
    ``mode: data_only`` for an instance that has no locked plan yet.

    ``experiment_ref`` is ``rexp_<id>@<content digest>``. It must name the experiment's
    current locked version, whose ``trading`` extension is the experiment. The value is a
    reference; the experiment itself stays on the instance and is owner-only to read.

    ``mode`` has one value, ``data_only``, and excludes ``experiment_ref``: connectors and
    data reads work, while campaign admission, gate scoring and the holdout stay refused
    because no plan can be read. Exactly one of the two is set, and the unset one is left out
    of the dump, so a config naming a plan keeps its digest.
    """

    experiment_ref: ExperimentRef | None = None
    mode: Literal["data_only"] | None = None

    @model_validator(mode="after")
    def _one_of(self) -> TradingModuleConfig:
        if self.mode is not None and self.experiment_ref is not None:
            raise ValueError("mode data_only excludes experiment_ref: it reads no plan")
        if self.mode is None and self.experiment_ref is None:
            raise ValueError("experiment_ref is required unless mode is data_only")
        return self

    @model_serializer(mode="wrap")
    def _omit_unset(self, handler: SerializerFunctionWrapHandler) -> dict[str, Any]:
        return {key: value for key, value in handler(self).items() if value is not None}


def config_model() -> type[TradingModuleConfig]:
    return TradingModuleConfig


def experiment_extension_model() -> type[TradingExperiment]:
    """ADR 0194: the ``trading`` extension of a governed experiment is this experiment format."""
    return TradingExperiment


def manifest() -> ResearchModuleManifest:
    return ResearchModuleManifest(
        module_id=MODULE_ID,
        module_version="0.1.0",
        contract_version="1",
        display_name="Trading",
        domain="trading",
        interfaces=["MetricVocabulary", "SplitPolicy"],
        required_checks=list(REQUIRED_CHECKS),
        metric_vocabulary=[
            MetricVocabularyEntry(name=name, display_name=label, unit=unit)
            for name, (label, unit) in TRADING_METRIC_CATEGORIES.items()
        ],
    )


def _package_text(name: str) -> str:
    return files("tessera_trading").joinpath(name).read_text(encoding="utf-8")


def validate_experiment(data: Any) -> dict[str, Any]:
    """Validate an experiment against the format; returns the canonical JSON form."""
    return TradingExperiment.model_validate(data).model_dump(mode="json")


def example_experiment() -> dict[str, Any]:
    """The EXAMPLE experiment shipped with the package (illustrative values only)."""
    return validate_experiment(json.loads(_package_text(EXAMPLE_EXPERIMENT_FILE)))


ExperimentResolver = Callable[[str, str, str], dict[str, Any]]


def read_experiment_file(path: str | Path, expected_sha256: str | None = None) -> dict[str, Any]:
    """Read and validate a private experiment file, to propose it as a governed experiment's
    ``trading`` extension. A file is never a module config on its own."""
    try:
        raw = Path(path).read_bytes()
    except OSError as error:
        raise ValueError(f"plan experiment is unreadable: {error.strerror}") from None
    if len(raw) > MAX_EXPERIMENT_BYTES:
        raise ValueError("plan experiment is too large")
    if expected_sha256 is not None and hashlib.sha256(raw).hexdigest() != expected_sha256:
        raise ValueError("plan experiment does not match the expected sha256")
    experiment = validate_experiment(json.loads(raw))
    if experiment["status"] == "EXAMPLE":
        raise ValueError("a configured plan experiment must not be the EXAMPLE")
    return experiment


def load_experiment(
    config: TradingModuleConfig | dict | None, *, resolve: ExperimentResolver | None = None
) -> dict[str, Any]:
    """The instance's experiment: the ``trading`` extension of the locked plan the config names.

    ``resolve(experiment_id, content_digest, namespace)`` returns the extension of the
    experiment's current locked version
    (``tessera_control.research_experiments.experiment_resolver``) and refuses a missing,
    unlocked or superseded experiment. There is no default: no config, or no resolver, refuses.
    A ``data_only`` config names no plan and is refused with ``plan_not_configured_data_only``,
    so everything that reads the plan through here (split policy, pinned inputs) refuses too.
    """
    if config is None:
        raise ValueError("Trading needs a locked plan experiment (experiment_ref); none is set")
    if not isinstance(config, TradingModuleConfig):
        config = TradingModuleConfig.model_validate(config)
    if config.experiment_ref is None:
        raise InstanceConfigRefused(
            PLAN_NOT_CONFIGURED_DATA_ONLY,
            "the module is enabled data_only and reads no plan; configure it with a locked"
            " plan's experiment_ref first",
        )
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
    problem = delisting_pin_problem(experiment)
    if problem is not None:
        raise InstanceConfigRefused(
            problem,
            "a locked plan must pin an owner-approved delisting policy by digest,"
            " not the placeholder or the resolver default",
        )
    return experiment


def validate_instance_config(config: dict[str, Any], *, resolve: ExperimentResolver) -> None:
    """Instance-config hook (ADR 0192): run on propose, approve and every activation.

    Refuses unless ``experiment_ref`` names the current locked version of a plan experiment
    with a valid, non-EXAMPLE ``trading`` extension whose sealed holdout is pinned by a
    snapshot, or explicitly waived by ``sealed_holdout.seal_waiver``.

    ``{"mode": "data_only"}`` passes with no plan. It opens the data plane only: the hooks
    that read a plan refuse under it, and windows sealed by already LOCKED plans stay sealed
    (``plan_sealed_windows`` reads the locked versions, never this config).
    """
    if TradingModuleConfig.model_validate(config).mode == "data_only":
        return
    experiment = load_experiment(config, resolve=resolve)
    holdout = experiment["sealed_holdout"]
    if holdout.get("snapshot") is None and holdout.get("seal_waiver") is None:
        raise InstanceConfigRefused(
            "plan_holdout_not_sealed",
            "a locked plan must pin sealed_holdout.snapshot or set sealed_holdout.seal_waiver",
        )


def gate_pinned_inputs(
    config: TradingModuleConfig | dict | None = None, *, resolve: ExperimentResolver | None = None
) -> dict[str, str]:
    """Core gate-score hook (D-7): the input digests the gate stages must have received.

    The locked plan's delisting-policy file, by its digest, and every ``pinned_inputs`` entry.
    Core refuses a gate score unless the final attempt of every gate stage, and of every stage
    feeding one through stage inputs, listed each digest as an input (a feeding stage that
    output a pinned digest owes only the others); that proves the pinned file was delivered
    to the stage, not that the stage's code applied it."""
    return pinned_inputs(load_experiment(config, resolve=resolve))


def split_policy_kind() -> str:
    """The Research-base split kind this module parameterises (checked at registration)."""
    return "purged_walk_forward"


def split_policy(
    config: TradingModuleConfig | dict | None = None, *, resolve: ExperimentResolver | None = None
) -> dict:
    """SplitPolicy interface: the experiment's purged walk-forward parameters.

    The Research base builds day-keyed folds with
    ``tessera_control.split_policy.purged_walk_forward`` from these values. A declared
    ``test_input_tail`` adds core's ``test_input_tail_days`` entry; unset, nothing is added.
    A declared ``sealed_holdout.statistic`` adds ``holdout.statistic`` (ADR 0343); unset,
    nothing is added. ``sealed_holdout.gate_card``, ``data_contract`` and
    ``error_budget_allocation`` are added the same way, only when declared.
    """
    experiment = load_experiment(config, resolve=resolve)
    walk = experiment["walk_forward"]
    tail = split_policy_entries(parse_test_input_tail(experiment.get("test_input_tail")))
    holdout = experiment["sealed_holdout"]
    return {
        "kind": "purged_walk_forward",
        "key": "trading_day",
        "embargo_sessions": experiment["embargo_sessions"],
        "label_horizon_sessions": experiment["label_horizon_sessions"],
        "start": walk["start"],
        "end": walk["end"],
        "test_years": walk["test_years"],
        "holdout": {
            "start": holdout["start"],
            "end": holdout["end"],
            "snapshot": holdout.get("snapshot"),
            "claim_scope": holdout.get("claim_scope"),
            **{key: holdout[key] for key in ("statistic", "gate_card") if key in holdout},
        },
        **tail,
        **{
            key: experiment[key]
            for key in ("data_contract", "error_budget_allocation")
            if key in experiment
        },
    }


def plan_sealed_inputs(extension: dict) -> list[dict]:
    """Core plan-seal hook: the snapshots one plan extension pins as sealed inputs.

    Pure over the extension (this module's namespace of a plan experiment): no config, no
    resolver, and the plan need not be LOCKED; core decides which plan versions count. Returns
    ``[{"name": "sealed_holdout", "snapshot_id", "digest"}]`` when ``sealed_holdout.snapshot``
    is set, else ``[]``. An extension that is not a valid plan raises, so core fails closed."""
    experiment = TradingExperiment.model_validate(extension)
    snapshot = experiment.sealed_holdout.snapshot
    if snapshot is None:
        return []
    return [
        {"name": "sealed_holdout", "snapshot_id": snapshot.snapshot_id, "digest": snapshot.digest}
    ]


def plan_sealed_windows(extension: dict) -> list[dict]:
    """Core sealed-window hook (ADR 0345): the connectors one plan extension seals by date.

    Pure over the extension, like ``plan_sealed_inputs``; core decides which plan versions
    count (every LOCKED one). Returns one ``{"name": "sealed_holdout", "connector_id",
    "start", "end"}`` per ``sealed_holdout.connectors`` entry, the window being the inclusive
    UTC days ``sealed_holdout.start``..``end``; ``[]`` when ``connectors`` is unset. An
    extension that is not a valid plan raises, so core fails closed."""
    holdout = TradingExperiment.model_validate(extension).sealed_holdout
    return [
        {
            "name": "sealed_holdout",
            "connector_id": connector_id,
            "start": holdout.start,
            "end": holdout.end,
        }
        for connector_id in holdout.connectors or ()
    ]

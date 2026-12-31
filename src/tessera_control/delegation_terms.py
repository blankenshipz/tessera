"""The written terms of an owner-signed delegation (ADR 0122).

A delegation lets the control plane, or an agent holding the matching scope, make a decision a
person would otherwise make (approve a campaign, record a gate go or no-go) *only when the written
rule is met*. The terms are fixed when a person signs the record and are never edited; the rules
are evaluated by the platform from recorded data, never from an agent's claim. Anything outside the
terms fails closed and is escalated to the owner.
"""

from __future__ import annotations

from typing import Annotated, Literal

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    StringConstraints,
    field_validator,
    model_serializer,
    model_validator,
)

from .campaign_gate_models import BoundOutcomeRule

Identifier = Annotated[str, StringConstraints(min_length=1, max_length=200)]
Slug = Annotated[str, StringConstraints(pattern=r"^[a-z][a-z0-9_-]{0,63}$")]
Cents = Annotated[int, Field(strict=True, ge=1, le=10_000_000)]

TERMS_VERSION = 1
MAX_PROVIDERS = 16
MAX_GATE_RULES = 8
MAX_DELEGATION_DAYS = 30
MAX_APPROVALS = 1000


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)


class GateRule(_Strict):
    """A written rule for one kind of gate decision: the platform computes the pre-registered
    paired-delta outcome for the campaign being gated (never an agent's number) and maps it to a
    decision. ``on_pass`` / ``on_fail`` name the decision a pass / fail records; an unset one is
    left to the owner (the request is escalated, nothing is recorded as a decision)."""

    name: Slug
    bound_outcome: BoundOutcomeRule
    on_pass: Literal["go", "no_go"] | None = "go"
    on_fail: Literal["go", "no_go"] | None = "no_go"

    @model_validator(mode="after")
    def decides_something(self) -> GateRule:
        if self.on_pass is None and self.on_fail is None:
            raise ValueError("a gate rule needs on_pass or on_fail")
        return self


ReviewKind = Literal["source_assessment", "plan", "source_use"]
ProviderClass = Literal["salad_gpu", "salad_cpu"]
MAX_REVIEW_INTENTS = 16
MAX_REVIEW_SECONDS = 86_400


class ReviewRule(_Strict):
    """A written rule for the per-run Salad reviews (ADR 0150): which review kinds the platform
    may resolve for a campaign approved under this delegation, and the bounds every reviewed
    stage run must sit inside. Optional; absent, a delegation covers no review (ADR 0122)."""

    # The review kinds covered; any other kind stays with a person.
    kinds: Annotated[list[ReviewKind], Field(min_length=1, max_length=3)]
    # The most one reviewed stage run may hold (its ``max_exposure_cents``); never above the
    # delegation's ``per_run_cap_cents``.
    max_attempt_cents: Cents
    # The longest one reviewed stage run may last (its ``max_duration_seconds``).
    max_duration_seconds: Annotated[int, Field(strict=True, ge=1, le=MAX_REVIEW_SECONDS)]
    # The compute a reviewed stage run may buy: a Salad GPU or a Salad CPU-only container.
    provider_classes: Annotated[list[ProviderClass], Field(min_length=1, max_length=2)]
    # The program outcomes a source may be used for (the source-use review's ``outcome``).
    source_use_intents: Annotated[
        list[
            Annotated[
                str,
                StringConstraints(min_length=1, max_length=64, pattern=r"^[a-z][a-z0-9_]{0,63}$"),
            ]
        ],
        Field(min_length=1, max_length=MAX_REVIEW_INTENTS),
    ]

    @field_validator("kinds", "provider_classes", "source_use_intents")
    @classmethod
    def unique(cls, value: list[str]) -> list[str]:
        if len(set(value)) != len(value):
            raise ValueError("review rule entries must be unique")
        return value


SpecDigest = Annotated[str, StringConstraints(pattern=r"^[a-f0-9]{64}$")]
MAX_PLAN_ITEMS = 32
MAX_LAUNCHES_PER_DIGEST = 100
MAX_STARTING_LIMIT = 64  # the steering command's own bound (MAX_CONCURRENT_LIMIT)
StartingLimit = Annotated[int, Field(strict=True, ge=1, le=MAX_STARTING_LIMIT)]


class LaunchPlanItem(_Strict):
    """One pre-approved launch: the exact spec digest, how many campaigns with that digest the
    delegation may approve in total (cancelled ones included; a count is never given back), and
    optionally a starting concurrency limit for them that overrides the plan's."""

    spec_digest: SpecDigest
    max_launches: Annotated[int, Field(strict=True, ge=1, le=MAX_LAUNCHES_PER_DIGEST)]
    starting_max_concurrent_stages: StartingLimit | None = None


class LaunchPlan(_Strict):
    """An owner-signed launch plan (ADR 0272). With one, a delegated approval covers only a
    campaign whose spec digest is listed, only while that digest's count is not used up, and the
    approval's own transaction sets the campaign's starting concurrency limit, so the runner
    never reserves a stage before the limit is in place. It only narrows the delegation: every
    other term (ceiling, per-run cap, providers, approvals, review rule) still applies."""

    items: Annotated[list[LaunchPlanItem], Field(min_length=1, max_length=MAX_PLAN_ITEMS)]
    starting_max_concurrent_stages: StartingLimit = 1

    @field_validator("items")
    @classmethod
    def unique_digests(cls, value: list[LaunchPlanItem]) -> list[LaunchPlanItem]:
        digests = [item.spec_digest for item in value]
        if len(set(digests)) != len(digests):
            raise ValueError("launch plan spec digests must be unique")
        return value

    def item(self, digest: str) -> LaunchPlanItem | None:
        return next((item for item in self.items if item.spec_digest == digest), None)

    def starting_limit(self, digest: str) -> int | None:
        """The starting limit for a listed digest, or None when the digest is not listed."""
        item = self.item(digest)
        if item is None:
            return None
        if item.starting_max_concurrent_stages is not None:
            return item.starting_max_concurrent_stages
        return self.starting_max_concurrent_stages


MAX_MODULE_ACTIONS = 3
MAX_MODULE_IDS = 32
MAX_MODULE_CONFIGS = 32
ConfigDigestTerm = Annotated[str, StringConstraints(pattern=r"^[0-9a-f]{64}$")]
ModuleIdTerm = Annotated[
    str,
    StringConstraints(
        strip_whitespace=True,
        min_length=1,
        max_length=200,
        pattern=r"^[a-z][a-z0-9_]*(\.[a-z][a-z0-9_]*)*$",
    ),
]


class ModuleRule(_Strict):
    """Written rule for research-module enable, disable, or configure (ADR 0192).

    Optional; absent, a delegation covers no module change and fails closed.
    """

    actions: Annotated[
        list[Literal["enable", "disable", "configure"]],
        Field(min_length=1, max_length=MAX_MODULE_ACTIONS),
    ]
    module_ids: Annotated[list[ModuleIdTerm], Field(min_length=1, max_length=MAX_MODULE_IDS)]
    # Review 2, M-10: when set, an enable or configure may install only one of these config
    # digests (disable is unaffected). Omitted when absent, so existing rule digests hold.
    config_digests: (
        Annotated[list[ConfigDigestTerm], Field(min_length=1, max_length=MAX_MODULE_CONFIGS)] | None
    ) = None

    @field_validator("actions", "module_ids", "config_digests")
    @classmethod
    def unique_module_rule_entries(cls, value: list[str] | None) -> list[str] | None:
        if value is not None and len(set(value)) != len(value):
            raise ValueError("module rule entries must be unique")
        return value

    @model_serializer(mode="wrap")
    def _omit_absent_config_digests(self, handler):
        value = handler(self)
        if self.config_digests is None:
            value.pop("config_digests", None)
        return value


class ExperimentRule(_Strict):
    """Written rule for locking or rejecting experiment versions (ADR 0194).

    Optional; absent, a delegation decides no experiment and fails closed. ``amendments`` false
    (the default) covers only an experiment's first lock, never a change to a locked experiment.
    """

    kinds: Annotated[list[Literal["plan", "gate"]], Field(min_length=1, max_length=2)]
    amendments: bool = False
    # Review 2, M-10: optional scopes, omitted from the canonical form when absent.
    experiment_ids: (
        Annotated[
            list[Annotated[str, StringConstraints(pattern=r"^rexp_[0-9a-f]{32}$")]],
            Field(min_length=1, max_length=50),
        ]
        | None
    ) = None
    namespaces: (
        Annotated[
            list[Annotated[str, StringConstraints(pattern=r"^[a-z][a-z0-9_]{0,63}$")]],
            Field(min_length=1, max_length=8),
        ]
        | None
    ) = None

    @field_validator("kinds", "experiment_ids", "namespaces")
    @classmethod
    def unique_experiment_kinds(cls, value: list[str] | None) -> list[str] | None:
        if value is not None and len(set(value)) != len(value):
            raise ValueError("experiment rule lists must be unique")
        return value

    @model_serializer(mode="wrap")
    def _omit_absent_scopes(self, handler):
        value = handler(self)
        for name in ("experiment_ids", "namespaces"):
            if value.get(name) is None:
                value.pop(name, None)
        return value


MAX_TRADING_CONNECTORS = 16
MAX_TRADING_POLICIES = 32
MAX_TRADING_BYTES = 2**40


class TradingDataRule(_Strict):
    """Written rule for running a proposed trading data build.

    Optional; absent, a delegation decides no trading data proposal and fails closed. ``kinds``
    can name nothing but ``build``: approving a policy and resolving an identity or review item
    change how later data is read, so they stay with the owner and cannot be signed away here. No
    kind concerns orders.
    """

    kinds: Annotated[list[Literal["build"]], Field(min_length=1, max_length=1)]
    # Every connector the build fetches from must be listed.
    connectors: Annotated[
        list[
            Annotated[
                str,
                StringConstraints(
                    max_length=200, pattern=r"^[a-z][a-z0-9_-]*(\.[a-z][a-z0-9_-]*)*$"
                ),
            ]
        ],
        Field(min_length=1, max_length=MAX_TRADING_CONNECTORS),
    ]
    # The most one build may download. The proposal declares its own limit, which must be within
    # this one, and the build stops when it is passed.
    max_bytes: Annotated[int, Field(strict=True, ge=1, le=MAX_TRADING_BYTES)]
    # The most one build may cost, by its connectors' declared costs; 0 covers free ones only.
    max_cost_cents: Annotated[int, Field(strict=True, ge=0, le=10_000_000)]
    # The final-return policy in force, by content digest, must be one of these.
    policy_digests: Annotated[
        list[SpecDigest], Field(min_length=1, max_length=MAX_TRADING_POLICIES)
    ]

    @field_validator("kinds", "connectors", "policy_digests")
    @classmethod
    def unique_trading_rule_entries(cls, value: list[str]) -> list[str]:
        if len(set(value)) != len(value):
            raise ValueError("trading data rule entries must be unique")
        return value


class DelegationTerms(_Strict):
    version: Literal[1] = TERMS_VERSION
    # A program the operator configured (program budgets); when set, the campaign's project must
    # be covered by that program, and the program's own cap still applies at admission.
    program_id: Identifier | None = None
    # The most this delegation may commit in total over the campaigns approved under it, counted
    # under the write lock: a finished campaign, cancelled ones included, counts what it held and
    # settled; any other counts the larger of its budget cap and what it holds and settled.
    budget_ceiling_cents: Cents
    # The most one approved campaign may hold (its spec's budget cap).
    per_run_cap_cents: Cents
    # Every provider a stage names (its provider, alternates and reroute targets) must be listed.
    allowed_providers: Annotated[list[Identifier], Field(min_length=1, max_length=MAX_PROVIDERS)]
    max_approvals: Annotated[int, Field(strict=True, ge=1, le=MAX_APPROVALS)] | None = None
    gate_rules: Annotated[list[GateRule], Field(max_length=MAX_GATE_RULES)] = []  # noqa: RUF012
    # ADR 0150: the per-run Salad reviews this delegation may resolve. Absent from the
    # canonical form (and so from the terms digest) when unset: existing digests are unchanged.
    review_rule: ReviewRule | None = None
    # ADR 0272: an optional launch plan of exact spec digests. Absent from the canonical form
    # (and so from the terms digest) when unset, like the review rule.
    launch_plan: LaunchPlan | None = None
    # ADR 0192: module enable/disable/configure this delegation may decide.
    # Absent from the canonical form (and so from the terms digest) when unset.
    module_rule: ModuleRule | None = None
    # ADR 0194: experiment versions this delegation may lock or reject.
    # Absent from the canonical form (and so from the terms digest) when unset.
    experiment_rule: ExperimentRule | None = None
    # Trading data builds this delegation may run.
    # Absent from the canonical form (and so from the terms digest) when unset.
    trading_data_rule: TradingDataRule | None = None

    @model_serializer(mode="wrap")
    def _omit_absent_review_rule(self, handler):
        value = handler(self)
        if self.review_rule is None:
            value.pop("review_rule", None)
        if self.launch_plan is None:
            value.pop("launch_plan", None)
        if self.module_rule is None:
            value.pop("module_rule", None)
        if self.experiment_rule is None:
            value.pop("experiment_rule", None)
        if self.trading_data_rule is None:
            value.pop("trading_data_rule", None)
        return value

    @field_validator("allowed_providers")
    @classmethod
    def unique_providers(cls, value: list[str]) -> list[str]:
        if len(set(value)) != len(value):
            raise ValueError("allowed_providers must be unique")
        return value

    @field_validator("gate_rules")
    @classmethod
    def unique_rule_names(cls, value: list[GateRule]) -> list[GateRule]:
        names = [rule.name for rule in value]
        if len(set(names)) != len(names):
            raise ValueError("gate rule names must be unique")
        return value

    @model_validator(mode="after")
    def per_run_within_ceiling(self) -> DelegationTerms:
        if self.per_run_cap_cents > self.budget_ceiling_cents:
            raise ValueError("per_run_cap_cents cannot exceed budget_ceiling_cents")
        if self.review_rule is not None and (
            self.review_rule.max_attempt_cents > self.per_run_cap_cents
        ):
            # A review rule only narrows: it never lets one run hold more than the delegation.
            raise ValueError("review_rule.max_attempt_cents cannot exceed per_run_cap_cents")
        if self.trading_data_rule is not None and (
            self.trading_data_rule.max_cost_cents > self.per_run_cap_cents
        ):
            raise ValueError("trading_data_rule.max_cost_cents cannot exceed per_run_cap_cents")
        return self

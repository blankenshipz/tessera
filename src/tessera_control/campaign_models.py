"""Campaign specs v1 (ADR 0038) and v2 (ADR 0040): typed, digest-pinned DAGs of Tessera runs.

The runner and store read only the normal form (``normalize``); a spec is validated with the
registered compute provider of each stage and approval binds the spec as submitted.
"""

from __future__ import annotations

import dataclasses
import json
from collections.abc import Callable, Iterable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Annotated, Any, Literal, get_args

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    StrictBool,
    StringConstraints,
    TypeAdapter,
    ValidationError,
    WrapValidator,
    field_validator,
    model_serializer,
    model_validator,
)

from .artifact_limits import ABSOLUTE_MAX_ARTIFACT_BYTES
from .availability import AvailableAt, parse_available_at
from .campaign_problems import Problem, SpecProblems, distinct, safe_key
from .campaign_providers import TrustClass
from .campaign_seals import seal_problems
from .data_class import OUTPUT_DATA_CLASS, PRIVATE_DERIVED, PUBLIC, DataClass
from .egress_models import EgressPolicy
from .evaluation_models import MetricCategory, stored_metric_categories
from .gate_evidence_models import OutcomeId
from .input_limits import (
    ABSOLUTE_MAX_STAGE_DATA_INPUTS,
    DEFAULT_MAX_STAGE_DATA_INPUTS,
    ENV_MAX_STAGE_DATA_INPUTS,
    check_input_count,
    operator_input_limits,
)
from .models import RawString4000, Sha256Digest, StrictDuration
from .public_fetch_models import canonical_public_host, public_fetch_host
from .research_experiments import MAX_EXPERIMENT_BINDINGS, ExperimentBinding
from .research_models import NonBlank200, NonBlank4000
from .research_modules import ModuleId, check_spec_module, module_ids
from .salad_workload_contract import WorkloadContractV1
from .store import canonical_digest

# The campaign stage/output key pattern; a plan that names a stage reuses it.
KEY_PATTERN = r"^[a-z][a-z0-9_-]{0,31}$"
Key = Annotated[str, StringConstraints(pattern=KEY_PATTERN)]
MetricName = Annotated[str, StringConstraints(pattern=r"^[a-z][a-z0-9_.]{0,63}$")]
Identifier = Annotated[str, StringConstraints(min_length=1, max_length=200)]
PinnedImage = Annotated[
    str,
    StringConstraints(
        pattern=r"^[a-z0-9][a-z0-9._/:-]{0,254}@sha256:[0-9a-f]{64}$", max_length=330
    ),
]
Backend = Literal["docker-local-cpu-v1", "salad-gpu-v1"]
# A stage's scratch request (ADR 0059): 1 MiB to 64 GiB, granted only within the provider's
# operator ceiling. Absent means the operator's default.
ScratchBytes = Annotated[int, Field(strict=True, ge=1024 * 1024, le=64 * 1024**3)]
# A stage's declared working-set estimate (ADR 0088): read only by placement, to tell heavy stages
# from light ones. Neither a request nor a limit; the provider's own limits still apply.
MemoryBytes = Annotated[int, Field(strict=True, ge=1024 * 1024, le=2048 * 1024**3)]
Cents = Annotated[int, Field(strict=True, ge=0, le=5000)]
# A spec that leaves out its budget cap gets this one ($25), pinned into its digest.
DEFAULT_CAMPAIGN_BUDGET_CAP_CENTS = 2500

# Experiment budget ceiling (experiment_budget_models.py ceiling_cents le=5000): a stage's
# worst-case hold across all its attempts must fit under it.
EXPERIMENT_CEILING_CENTS = 5000
# A grant must outlive the stage's max duration by this much so a run can finish and settle
# (ADR 0048): admission refuses a shorter ``grant_ttl_seconds``.
GRANT_SETTLE_MARGIN_SECONDS = 300
# Total stage inputs across a spec: 32 stages x 8 inputs would be 256 edges; the cap keeps
# validation and composition bounded well below that dense worst case.
MAX_INPUT_EDGES = 256

LOCAL_CPU_BACKEND = "docker-local-cpu-v1"
SALAD_GPU_BACKEND = "salad-gpu-v1"
SALAD_BACKEND = SALAD_GPU_BACKEND
# The execution target a salad-gpu-v1 stage routes to (registered third_party_compute).
SALAD_TARGET = "salad_container"
# Provider ids and runtimes the v1 backends map to (ADR 0040 section 1).
LOCAL_DOCKER_PROVIDER = "local-docker"
DOCKER_CPU_RUNTIME = "docker-cpu-v1"
# A worker-grant container with GPUs from its operator's allowlist, and never a network.
DOCKER_GPU_RUNTIME = "docker-gpu-v1"
GPU_STAGE_REQUIRES_NO_NETWORK = "gpu_stage_requires_no_network"
SALAD_PROVIDER = "salad"
SALAD_RUNTIME = "salad-workload-v1"


from .campaign_gate_models import UnlockList  # noqa: E402


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class SnapshotSource(_Strict):
    kind: Literal["snapshot"]
    name: Key
    snapshot_id: Identifier
    digest: Sha256Digest
    data_class: DataClass


class StageSource(_Strict):
    kind: Literal["stage"]
    name: Key
    stage: Key
    paths: Annotated[list[RawString4000], Field(min_length=1, max_length=128)]


StageInput = Annotated[SnapshotSource | StageSource, Field(discriminator="kind")]


# Exit codes that mean the infrastructure killed the container (SIGKILL from the engine or
# the kernel's out-of-memory killer, ADR 0058) rather than the task failing.
DEFAULT_INFRA_EXIT_CODES = (137,)
DEFAULT_INFRA_RETRIES = 0
DEFAULT_REALLOCATION_RETRIES = 2
# ADR 0270: extra fresh attempts after a startup failure (a reallocation before custody, or an
# exit 1 whose output is empty or an already-seen crash), on top of ``max_reallocation_retries``.
DEFAULT_STARTUP_RETRIES = 0
MAX_STARTUP_RETRIES = 3
# ADR 0060 addendum: pre-start moves to the next approved class or candidate (``RetryPolicy``).
# One bound for both: a stage's profile plus at most ``MAX_ALTERNATE_PROFILES`` alternates
# (ADR 0151) gives at most that many moves on one candidate.
DEFAULT_CLASS_FALLBACKS = 0
MAX_CLASS_FALLBACKS = 4


# ADR 0278: bounds of a stage's ``checkpoint_every_seconds``, the reserved output paths it
# needs (``salad_workload_contract.CHECKPOINT_OUTPUT_NAME`` and ``DIAGNOSTIC_OUTPUT_NAME``) and the
# number of periodic checkpoint uploads the Salad runtime makes (``MAX_CHECKPOINT_UPLOADS`` less
# the final checkpoint and diagnostic uploads). Tests assert they equal the contract's values.
CHECKPOINT_EVERY_MIN_SECONDS = 60
CHECKPOINT_EVERY_MAX_SECONDS = 3600
CHECKPOINT_OUTPUT_PATH = "checkpoint.bin"
DIAGNOSTIC_OUTPUT_PATH = "runtime-diagnostic.log"
CHECKPOINT_PERIODIC_UPLOADS = 8


class RetryPolicy(_Strict):
    max_attempts: Annotated[int, Field(strict=True, ge=1, le=5)] = 1
    transient_exit_codes: Annotated[
        list[Annotated[int, Field(strict=True, ge=1, le=255)]], Field(max_length=16)
    ] = []
    # ADR 0058: extra attempts, beyond max_attempts, that an infrastructure failure (the
    # container killed, an infra exit code) may use. Off unless the spec says so, so an
    # approval never covers spend its approver did not see (ADR 0215: submit writes 2 into a
    # Salad stage that leaves it unset, before the digest): when enabled it is in the digest
    # and counted in the stage's worst-case exposure. Never for a task failure, a policy
    # refusal or a budget refusal. Each is a new attempt with its own hold and receipt.
    infra_retries: Annotated[int, Field(strict=True, ge=0, le=3)] = DEFAULT_INFRA_RETRIES
    # ADR 0179: fresh attempts, beyond max_attempts, after the provider reallocated the instance
    # before any custody work began. Each is a new attempt with its own hold and receipt, so the
    # budget cap bounds the spend; at its default it is not serialized, so existing digests hold.
    max_reallocation_retries: Annotated[int, Field(strict=True, ge=0, le=3)] = (
        DEFAULT_REALLOCATION_RETRIES
    )
    infra_exit_codes: Annotated[
        list[Annotated[int, Field(strict=True, ge=1, le=255)]], Field(min_length=1, max_length=8)
    ] = list(DEFAULT_INFRA_EXIT_CODES)  # noqa: RUF012 - pydantic copies defaults
    # Other registered providers an infrastructure retry may move to, in order. Each must
    # already be registered, run the same runtime and admit the stage's inputs (checked at
    # submit and approval); the campaign's own provider ban still applies.
    reroute_providers: Annotated[
        list[Annotated[str, StringConstraints(pattern=r"^[a-z][a-z0-9-]{0,63}$")]],
        Field(max_length=4),
    ] = []  # noqa: RUF012
    # ADR 0067: stage metrics that report the stage stopped on a resource limit (its time
    # budget, for example) when their recorded value is above zero. Such an attempt is an
    # infrastructure failure, retried under ``infra_retries`` like a killed container.
    resource_limit_metrics: Annotated[list[MetricName], Field(max_length=4)] = []  # noqa: RUF012
    # ADR 0060 addendum: how many times a stage may move to its next eligible class or
    # candidate after an attempt that provably never started and settled at zero
    # (``campaign_class_fallback``). Off unless the spec says so, like ``infra_retries``: each
    # move is a new attempt with its own hold, so it counts in the worst-case exposure the
    # approver sees (``worst_case_attempts``). Absent (0) keeps every earlier spec digest.
    max_class_fallbacks: Annotated[int, Field(strict=True, ge=0, le=MAX_CLASS_FALLBACKS)] = (
        DEFAULT_CLASS_FALLBACKS
    )
    # ADR 0270: fresh attempts after a startup failure, beyond ``max_reallocation_retries``
    # (the two form one startup pool). Off unless the spec says so (submit writes the Salad
    # default into a Salad stage that leaves it unset, before the digest); when on it is in the
    # digest and counted in every exposure bound below, like ``infra_retries``. Absent (0) keeps
    # every earlier spec digest and every earlier bound.
    startup_retries: Annotated[int, Field(strict=True, ge=0, le=MAX_STARTUP_RETRIES)] = (
        DEFAULT_STARTUP_RETRIES
    )
    # ADR 0278: a Salad attempt that did not pass, whose exact group the provider confirmed
    # stopped and which kept no output, may be retried as infrastructure
    # (``infra_salad_stopped_no_output``) within ``infra_retries`` instead of failing the stage.
    # Off unless the spec says so; it adds no attempts beyond ``worst_case_attempts``.
    retry_salad_stopped_no_output: StrictBool = False
    # v0.149.0: a Salad plan or source-use review the review delegation declines for a durable
    # money-cap reason fails the stage at 0 instead of waiting for a person; set this to keep
    # today's person wait. Absent unless set, so no existing digest changes.
    wait_for_person_on_declined_review: StrictBool = False

    @model_serializer(mode="wrap")
    def _omit_defaults(self, handler):
        """Absent stays absent: a spec written before ADR 0058 keeps its digest."""
        value = handler(self)
        if self.startup_retries == DEFAULT_STARTUP_RETRIES:
            value.pop("startup_retries", None)
        if not self.retry_salad_stopped_no_output:
            value.pop("retry_salad_stopped_no_output", None)
        if not self.wait_for_person_on_declined_review:
            value.pop("wait_for_person_on_declined_review", None)
        if self.max_class_fallbacks == DEFAULT_CLASS_FALLBACKS:
            value.pop("max_class_fallbacks", None)
        if self.infra_retries == DEFAULT_INFRA_RETRIES:
            value.pop("infra_retries", None)
        if self.max_reallocation_retries == DEFAULT_REALLOCATION_RETRIES:
            value.pop("max_reallocation_retries", None)
        if tuple(self.infra_exit_codes) == DEFAULT_INFRA_EXIT_CODES:
            value.pop("infra_exit_codes", None)
        if not self.reroute_providers:
            value.pop("reroute_providers", None)
        if not self.resource_limit_metrics:
            value.pop("resource_limit_metrics", None)
        return value

    @property
    def worst_case_attempts(self) -> int:
        """Attempts the spec's experiment-ceiling check counts: scientific, infrastructure
        (ADR 0058) and class fallback (ADR 0060 addendum) attempts. Reallocation retries
        (ADR 0179) default to on and stay out of this bound so existing specs keep validating;
        ``hold_attempts`` is the count every attempt's own hold is budgeted over. Startup
        retries (ADR 0270) are new and off by default, so they count here too."""
        return (
            self.max_attempts + self.infra_retries + self.max_class_fallbacks + self.startup_retries
        )

    @property
    def hold_attempts(self) -> int:
        """Every attempt that holds its own exposure: ``worst_case_attempts`` plus the
        pre-custody reallocation retries (ADR 0179). Alternate profiles / class fallbacks and
        reallocation retries are independent attempt-count dimensions."""
        return self.worst_case_attempts + self.max_reallocation_retries

    @property
    def startup_pool(self) -> int:
        """ADR 0270: fresh attempts the stage may take after startup failures, both kinds
        together (pre-custody reallocations and startup exit-1 crashes). Every one is inside
        ``hold_attempts``. Exit-1 retries take at most ``startup_retries`` of it, the part the
        experiment-ceiling check counts in ``worst_case_attempts``."""
        return self.max_reallocation_retries + self.startup_retries


class MetricSpec(_Strict):
    name: MetricName
    # Must be one of the stage's output_paths.
    path: RawString4000
    json_pointer: Annotated[str, StringConstraints(max_length=512, pattern=r"^(/[^/]*)*$")]
    # ADR 0239: absent means "required iff something in this spec reads the metric" (a gate,
    # a stop rule, a resource limit, a completion check or an evaluation stage); ``true`` and
    # ``false`` are explicit. A required metric that is missing, not finite or out of range
    # makes the stage fail instead of succeed. Absent keeps every earlier spec digest.
    required: bool | None = None
    minimum: Annotated[float, Field(allow_inf_nan=False)] | None = None
    maximum: Annotated[float, Field(allow_inf_nan=False)] | None = None

    @model_serializer(mode="wrap")
    def _omit_absent_verification(self, handler):
        value = handler(self)
        for name in ("required", "minimum", "maximum"):
            if value.get(name) is None:
                value.pop(name, None)
        return value

    @model_validator(mode="after")
    def _ordered_range(self):
        if self.minimum is not None and self.maximum is not None and self.minimum > self.maximum:
            raise ValueError("metric minimum must not exceed maximum")
        return self


class CompletionCheck(_Strict):
    """ADR 0239: one clause of a stage's completion predicate, over its recorded metrics.

    ``metric <op> value`` or ``metric <op> other`` (another metric of the stage), for example
    ``epochs_completed ge epochs_expected``. Every clause must hold for the stage to succeed;
    a clause over a metric that was not recorded does not hold."""

    metric: MetricName
    op: Literal["lt", "le", "gt", "ge", "eq"]
    value: Annotated[float, Field(allow_inf_nan=False)] | None = None
    other: MetricName | None = None

    @model_validator(mode="after")
    def _one_operand(self):
        if (self.value is None) == (self.other is None):
            raise ValueError("a completion check names exactly one of value and other")
        if self.other == self.metric:
            raise ValueError("a completion check cannot compare a metric with itself")
        return self

    @model_serializer(mode="wrap")
    def _omit_absent_operand(self, handler):
        value = handler(self)
        for name in ("value", "other"):
            if value.get(name) is None:
                value.pop(name, None)
        return value


class StopRule(_Strict):
    metric: MetricName
    op: Literal["lt", "le", "gt", "ge", "eq"]
    value: float


class SaladBriefTemplate(_Strict):
    """Program brief fields a spec supplies; the runner fills compute and source ids."""

    objective: NonBlank4000
    hypothesis: NonBlank4000
    success_gate: NonBlank4000
    failure_gate: NonBlank4000
    stop_gate: NonBlank4000
    target_domain: NonBlank4000
    provenance_policy: NonBlank4000
    dataset_recommendation: NonBlank4000
    representation_recommendation: NonBlank4000
    split_recommendation: NonBlank4000
    metric_recommendation: NonBlank4000
    uncertainty: NonBlank4000


class SaladSourceTemplate(_Strict):
    uri: Annotated[str, StringConstraints(min_length=1, max_length=2000)]
    quoted_passage: NonBlank4000
    content_digest: Sha256Digest
    locator: Annotated[str, StringConstraints(min_length=1, max_length=1000)] | None = None


class SaladGateTemplate(_Strict):
    """Version-2 bound gate fields; the runner fills every id, split and variant binding."""

    category: MetricCategory
    metric: NonBlank200
    unit: NonBlank200
    procedure: NonBlank4000
    comparison: Literal["ge", "gt", "le", "lt", "eq"]
    threshold: Annotated[float, Field(allow_inf_nan=False)]
    statistic: Literal["mean", "ci_low", "ci_high"]
    minimum_replicates: Annotated[int, Field(strict=True, ge=2, le=1000)]
    minimum_samples: Annotated[int, Field(strict=True, ge=1, le=10**9)]
    allowed_sources: Annotated[
        list[Literal["derived", "human_entered"]], Field(min_length=1, max_length=2)
    ] = ["derived"]  # noqa: RUF012 - pydantic copies defaults


class SaladProgramTemplate(_Strict):
    outcome: OutcomeId
    brief: SaladBriefTemplate
    source: SaladSourceTemplate
    gate: SaladGateTemplate


# ADR 0151: further operator profiles a Salad stage may fall back to, in order.
MAX_ALTERNATE_PROFILES = 4
AlternateProfiles = Annotated[list[Key], Field(min_length=1, max_length=MAX_ALTERNATE_PROFILES)]


def _check_alternate_profiles(profile: str, alternates: list[str] | None) -> None:
    """ADR 0151: alternates are distinct and never repeat the stage's own profile."""
    if alternates is None:
        return
    if len(set(alternates)) != len(alternates):
        raise ValueError("alternate_profiles must be distinct")
    if profile in alternates:
        raise ValueError("alternate_profiles must not repeat profile")


class SaladStageSpec(_Strict):
    """Salad-specific stage fields; every policy value comes from the operator profile."""

    profile: Key
    # ADR 0151 / ADR 0060 addendum: further operator profiles (for example other GPU
    # classes), tried in this order after ``profile``. A move happens only before any possible
    # start (an attempt that provably never started and settled at zero, bounded by
    # ``retry.max_class_fallbacks``); never after a possible start or spend (the strict rule).
    # Each is checked at submit exactly as ``profile`` is, under the same per-run cap; a
    # profile not listed is never used. Absent (never an empty list) keeps every existing spec
    # digest unchanged. The one definition and length cap of the field.
    alternate_profiles: AlternateProfiles | None = None
    worker_principal_id: Identifier
    workload: WorkloadContractV1
    program: SaladProgramTemplate
    grant_ttl_seconds: Annotated[int, Field(strict=True, ge=3600, le=43200)] = 21600
    # Whether the stage needs a GPU. The default is True, which is every existing Salad stage;
    # ``false`` declares a CPU-only stage that may run only on an operator CPU profile (and a GPU
    # stage never on one). Absent when True, so existing spec digests are unchanged.
    gpu: bool = True
    # ADR 0076: the workload carries a local-docker stage's own argv (an image entry in its
    # manifest) instead of equalling it. Set only by the stage adapter's expansion; absent when
    # False, so every existing spec digest is unchanged.
    adapted: bool = False

    @model_validator(mode="after")
    def _distinct_profiles(self):
        _check_alternate_profiles(self.profile, self.alternate_profiles)
        return self

    @model_serializer(mode="wrap")
    def _omit_default_gpu(self, handler):
        value = handler(self)
        if self.gpu:
            value.pop("gpu", None)
        if not self.adapted:
            value.pop("adapted", None)
        if self.alternate_profiles is None:
            value.pop("alternate_profiles", None)
        return value


class SaladAdapterBody(_Strict):
    profile: Key
    # ADR 0151: the adapted stage's alternate profiles, carried to the expanded config.
    alternate_profiles: AlternateProfiles | None = None

    @model_validator(mode="after")
    def _distinct_profiles(self):
        _check_alternate_profiles(self.profile, self.alternate_profiles)
        return self


class SaladAdapterRequest(_Strict):
    """``provider_config`` of a Salad candidate that asks for the stage adapter (ADR 0076).

    Expanded to a full ``SaladStageSpec`` at submit; never stored, never run."""

    adapt: SaladAdapterBody


def is_adapter_request(config: Any) -> bool:
    return isinstance(config, dict) and "adapt" in config


class StageSpec(_Strict):
    key: Key
    backend: Backend
    image: PinnedImage
    argv: Annotated[list[RawString4000], Field(min_length=1, max_length=128)]
    # Refused for docker-local-cpu-v1: ExecutionSpec has no environment.
    env: dict[str, RawString4000] | None = None
    output_paths: Annotated[list[RawString4000], Field(min_length=1, max_length=128)]
    max_output_bytes: Annotated[int, Field(strict=True, ge=1, le=ABSOLUTE_MAX_ARTIFACT_BYTES)]
    max_duration_seconds: StrictDuration
    egress: EgressPolicy | None = None
    max_exposure_cents: Cents = 0
    grant_ttl_seconds: Annotated[int, Field(strict=True, ge=60, le=43200)] = 900
    retry: RetryPolicy = RetryPolicy()
    scratch_bytes: ScratchBytes | None = None
    inputs: Annotated[list[StageInput], Field(min_length=1, max_length=8)]
    metrics: Annotated[list[MetricSpec], Field(max_length=16)] = []
    stop_when: Annotated[list[StopRule], Field(max_length=8)] = []
    # ADR 0239: absent keeps every earlier spec digest.
    completion: Annotated[list[CompletionCheck], Field(max_length=8)] = []
    # ADR 0039: outputs are always private_derived, and no stage declaration can make a
    # snapshot public (only a human staging declaration with evidence does). The field is
    # kept so the spec shape is stable, but only the one value is accepted.
    output_data_class: Literal["private_derived"] = "private_derived"
    # Present iff backend is salad-gpu-v1; absent keeps every CPU spec digest unchanged.
    salad: SaladStageSpec | None = None

    @model_serializer(mode="wrap")
    def _omit_absent_salad(self, handler):
        value = handler(self)
        if self.salad is None:
            value.pop("salad", None)
        if not self.completion:
            value.pop("completion", None)
        if self.scratch_bytes is None:
            value.pop("scratch_bytes", None)
        return value


def metric_read_by(stage: Any, *, include_resource_limits: bool = True) -> frozenset[str]:
    """Metric names something in the stage's own spec reads (ADR 0239): a gate-evidence
    declaration, a stop rule, a completion check and (unless excluded) a resource limit.
    Works on a spec stage or a normalised one."""
    names: set[str] = {rule.metric for rule in stage.stop_when}
    if include_resource_limits:
        names.update(stage.retry.resource_limit_metrics)
    for check in stage.completion:
        names.add(check.metric)
        if check.other is not None:
            names.add(check.other)
    gate = getattr(stage, "gate_evidence", None)
    if gate is not None:
        names.update(m.name for m in gate.metrics)
    return frozenset(names)


def required_metric_names(stage: Any) -> frozenset[str]:
    """The stage's metrics that must be recorded, finite and in range for it to succeed
    (ADR 0239): explicitly ``required: true``, or unset and read by the spec itself (including
    every metric of an evaluation stage, whose scored values are its metrics).

    A metric read only by ``retry.resource_limit_metrics`` is not defaulted to required: its
    absence still means "no limit hit" and a spent bound never turns a success into a failure
    (ADR 0067). The same metric is required when a stop rule, completion clause or gate also
    reads it, or when it says ``required: true``."""
    read = metric_read_by(stage, include_resource_limits=False)
    scored = getattr(stage, "evaluation", None) is not None
    return frozenset(
        m.name
        for m in stage.metrics
        if m.required is True or (m.required is None and (scored or m.name in read))
    )


# A campaign's own bound on stages running at once. Absent (or 1) keeps today's behaviour:
# a provider whose attempts may still be spending blocks every new positive hold of the
# campaign, so Salad stages run one at a time. Above 1, every stage whose inputs are complete
# may be dispatched while fewer than this many stages hold an unfinished attempt; a running
# sibling no longer holds a new stage back (an unresolved cost still does), and the campaign
# cap must cover every in-flight hold together. 64 matches the steering limit and route width.
MAX_PARALLEL_STAGES = 64
MaxParallelStages = Annotated[int, Field(strict=True, ge=1, le=MAX_PARALLEL_STAGES)]


class CampaignSpec(_Strict):
    """Spec version 1: unchanged shape and digests (ADR 0038)."""

    version: Literal[1]
    name: Annotated[str, StringConstraints(min_length=1, max_length=200)]
    budget_cap_cents: Cents = DEFAULT_CAMPAIGN_BUDGET_CAP_CENTS
    currency: Literal["USD"] = "USD"
    deadline_seconds: Annotated[int, Field(strict=True, ge=60, le=7 * 86_400)]
    worker_principal_id: Identifier
    stages: Annotated[list[StageSpec], Field(min_length=1, max_length=32)]
    # How many of this campaign's stages may hold an unfinished attempt at once. Absent keeps
    # every existing digest and today's behaviour (see ``MaxParallelStages``).
    max_parallel_stages: MaxParallelStages | None = None

    @model_serializer(mode="wrap")
    def _omit_absent_parallel(self, handler):
        value = handler(self)
        if self.max_parallel_stages is None:
            value.pop("max_parallel_stages", None)
        return value

    @model_validator(mode="after")
    def _structure(self) -> CampaignSpec:
        shape = [
            problem
            for index, stage in enumerate(self.stages)
            for problem in _v1_shape_problems(stage, f"stages[{index}]")
        ]
        _raise_structure(normalize(self), shape)
        return self


CampaignSpecV1 = CampaignSpec


# -- spec version 2 (ADR 0040) --------------------------------------------------------

ProviderId = Annotated[str, StringConstraints(pattern=r"^[a-z][a-z0-9-]{0,63}$")]
# ADR 0234: what a stage's failure or unknown outcome does to the rest of its campaign.
StageFailurePolicy = Literal["continue", "stop"]
STAGE_FAILURE_CONTINUE = "continue"
STAGE_FAILURE_STOP = "stop"

OutputKind = Literal[
    "dataset", "model", "cache", "metrics", "code", "log", "evidence_rows", "other"
]
MAX_EVIDENCE_CELLS = 5000
MAX_STAGES_V2 = 64
MAX_INPUT_EDGES_V2 = 512
# Data inputs per v2 stage. ADR 0121: the stage's ADR 0095 ``code_input`` (one pinned snapshot
# input it names) is not a data input, so a stage that names one may hold one more input.
# 8 unless the operator raises it (TESSERA_MAX_STAGE_DATA_INPUTS, at most 64).
MAX_STAGE_DATA_INPUTS = operator_input_limits().max_stage_data_inputs
MAX_SPEC_BYTES_V2 = 1024 * 1024
MAX_OUTPUT_BYTES = ABSOLUTE_MAX_ARTIFACT_BYTES


class EvidenceRowsSpec(_Strict):
    """The pre-registered grid an ``evidence_rows`` output must fill exactly (ADR 0052).

    The human approves the split lock, the variants, the seeds, the metrics (with their
    units) and the partitions with the spec digest. The platform ingests the stage's rows only
    if they cover this grid with no gap and no extra cell, so a result can neither be
    cherry-picked nor padded after it is seen.
    """

    split_lock_id: Identifier
    variants: Annotated[list[Identifier], Field(min_length=1, max_length=8)]
    seeds: Annotated[
        list[Annotated[int, Field(strict=True, ge=0, le=2**63 - 1)]],
        Field(min_length=1, max_length=64),
    ]
    metrics: Annotated[dict[MetricName, Identifier], Field(min_length=1, max_length=8)]
    partitions: Annotated[list[Identifier], Field(min_length=1, max_length=8)]

    @model_validator(mode="after")
    def _grid(self) -> EvidenceRowsSpec:
        for label, values in (
            ("variants", self.variants),
            ("seeds", self.seeds),
            ("partitions", self.partitions),
        ):
            if len(set(values)) != len(values):
                raise ValueError(f"evidence {label} must be unique")
        cells = len(self.variants) * len(self.seeds) * len(self.metrics) * len(self.partitions)
        if cells > MAX_EVIDENCE_CELLS:
            raise ValueError(f"evidence grid exceeds {MAX_EVIDENCE_CELLS} cells")
        return self


class OutputSpec(_Strict):
    name: Key
    path: RawString4000
    kind: OutputKind = "other"
    media_type: Annotated[str, StringConstraints(min_length=1, max_length=200)] | None = None
    max_bytes: Annotated[int, Field(strict=True, ge=1, le=MAX_OUTPUT_BYTES)]
    # Present iff kind is evidence_rows; absent keeps every existing spec digest unchanged.
    evidence: EvidenceRowsSpec | None = None

    @model_validator(mode="after")
    def _evidence_matches_kind(self) -> OutputSpec:
        if (self.kind == "evidence_rows") != (self.evidence is not None):
            raise ValueError("evidence is required for, and only for, kind evidence_rows")
        return self

    @model_serializer(mode="wrap")
    def _omit_absent_evidence(self, handler):
        value = handler(self)
        if self.evidence is None:
            value.pop("evidence", None)
        return value


class StageOutputSource(_Strict):
    kind: Literal["stage"]
    name: Key
    stage: Key
    outputs: Annotated[list[Key], Field(min_length=1, max_length=128)]


class ReceiptLineage(_Strict):
    """Where a pinned artifact input came from (ADR 0080), recorded by submit.

    ``predecessor`` is the chain name the author used (absent when the source campaign was
    named by id); ``source_receipt_sha256`` is the digest of the predecessor's terminal
    receipt as read at submit. It is part of the spec the approver reviews."""

    predecessor: Key | None = None
    source_receipt_sha256: Sha256Digest

    @model_serializer(mode="wrap")
    def _omit_absent_predecessor(self, handler):
        value = handler(self)
        if self.predecessor is None:
            value.pop("predecessor", None)
        return value


class ArtifactSource(_Strict):
    kind: Literal["artifact"]
    name: Key
    campaign_id: Identifier
    stage: Key
    output: Key
    sha256: Sha256Digest
    # Present only when submit resolved a ``receipt_output`` reference; absent keeps every
    # existing spec digest unchanged.
    resolved_from: ReceiptLineage | None = None
    # An artifact is a run output, so it is always private_derived (ADR 0039). A spec may say
    # so explicitly; it can never declare a less restrictive class. The default is omitted from
    # the serialized spec, so existing spec digests are unchanged.
    data_class: DataClass = PRIVATE_DERIVED

    @field_validator("data_class")
    @classmethod
    def _never_downgraded(cls, value: DataClass) -> DataClass:
        if value != OUTPUT_DATA_CLASS:
            raise ValueError("an artifact input is a run output and stays private_derived")
        return value

    @model_serializer(mode="wrap")
    def _omit_absent_lineage(self, handler):
        value = handler(self)
        if self.resolved_from is None:
            value.pop("resolved_from", None)
        if self.data_class == PRIVATE_DERIVED and "data_class" in value:
            # Keep an explicit declaration visible only when the spec stated it.
            if "data_class" not in self.model_fields_set:
                value.pop("data_class")
        return value


def folder_path_problem(path: str) -> str | None:
    """Why ``path`` cannot be a file of a pinned folder (ADR 0209), or None.

    A folder path is relative, POSIX, non-empty, with no empty, ``.`` or ``..`` segment and no
    backslash, so the mount stays inside the input's own directory."""
    if not path or path.startswith("/") or "\\" in path or "\x00" in path:
        return "must be a non-empty relative path"
    if any(part in {"", ".", ".."} for part in path.split("/")):
        return "must not contain an empty, '.' or '..' segment"
    return None


class FolderFile(_Strict):
    """One file of an ``artifact_folder`` input: the producing stage's output, its declared
    relative path (the mount is ``<input name>/<path>``) and its digest (ADR 0209)."""

    output: Key
    path: RawString4000
    sha256: Sha256Digest

    @field_validator("path")
    @classmethod
    def _safe_path(cls, value: str) -> str:
        problem = folder_path_problem(value)
        if problem is not None:
            raise ValueError(f"a folder file path {problem}")
        return value


class ArtifactFolderSource(_Strict):
    """Several outputs of one stage of a finished campaign, pinned under one input name (ADR 0209).

    The folder mounts each file at ``<name>/<path>``, exactly the layout a ``stage`` input that
    reads several outputs had. Every file is resolved like an ``artifact`` input (succeeded
    attempt listed by a terminal receipt, custody-released and retained manifest, that sha256)
    and its ``path`` must equal the producing stage's declared output path. Always
    ``private_derived``. A single output is pinned as an ordinary ``artifact`` input instead."""

    kind: Literal["artifact_folder"]
    name: Key
    campaign_id: Identifier
    stage: Key
    files: Annotated[list[FolderFile], Field(min_length=2, max_length=128)]

    @model_validator(mode="after")
    def _distinct(self) -> ArtifactFolderSource:
        outputs = [f.output for f in self.files]
        if len(set(outputs)) != len(outputs):
            raise ValueError("a folder names each output once")
        paths = [f.path for f in self.files]
        if len(set(paths)) != len(paths):
            raise ValueError("folder file paths must be unique")
        for path in paths:
            if any(other.startswith(path + "/") for other in paths):
                raise ValueError("a folder file path cannot also be a directory of another file")
        return self


class ReceiptOutputSource(_Strict):
    """A reference to an output a finished campaign's receipt lists (ADR 0080).

    Accepted only in a submit request: submit resolves it to a pinned ``artifact`` input
    (campaign id and sha256 read from the predecessor's succeeded receipt) before the spec
    is digested, stored or approved, so approval binds the exact bytes. Name the source
    campaign by ``campaign_id`` or, within a submit that carries ``predecessors``, by the
    ``predecessor`` name."""

    kind: Literal["receipt_output"]
    name: Key
    campaign_id: Identifier | None = None
    predecessor: Key | None = None
    stage: Key
    output: Key

    @model_validator(mode="after")
    def _one_source(self) -> ReceiptOutputSource:
        if (self.campaign_id is None) == (self.predecessor is None):
            raise ValueError("name exactly one of campaign_id and predecessor")
        return self


class ImageFromSource(_Strict):
    """A reference to the image a finished build stage's receipt reports (ADR 0123).

    Accepted only in a submit request, in place of a literal ``image``: submit resolves it, before
    the spec is digested, to the predecessor's succeeded build-stage receipt (the provider-reported
    ``produced_image``) and records ``image_resolved_from``. The stored spec never holds it. The
    resolved image is not thereby runnable: dispatch still checks it against the operator's
    worker ``--allowed-image`` and Salad profile allowlists."""

    kind: Literal["receipt_image"]
    campaign_id: Identifier | None = None
    predecessor: Key | None = None
    stage: Key

    @model_validator(mode="after")
    def _one_source(self) -> ImageFromSource:
        if (self.campaign_id is None) == (self.predecessor is None):
            raise ValueError("name exactly one of campaign_id and predecessor")
        return self


class ImageLineage(_Strict):
    """Where a resolved ``image_from`` came from: the build stage and the receipt digest read."""

    campaign_id: Identifier
    stage: Key
    source_receipt_sha256: Sha256Digest


# A pinned public artifact (ADR 0097): large public inputs (model weights, public datasets) that
# the control plane does not need are fetched ON the executing provider, never downloaded to the
# control plane and shipped out. The spec names each file's https source, content digest and size
# bound; the provider fetches, verifies the digest before use and fails closed on a mismatch.
PUBLIC_FILE_MAX_BYTES = 8 * 1024**3  # the Salad workload contract's per-fetch bound
PublicFileName = Annotated[str, StringConstraints(pattern=r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")]
PublicHost = Annotated[
    str, StringConstraints(pattern=r"^[a-z0-9]+(?:[.-][a-z0-9]+)*$", max_length=253)
]


class PublicFile(_Strict):
    name: PublicFileName
    url: Annotated[str, StringConstraints(max_length=2048)]
    sha256: Sha256Digest
    max_bytes: Annotated[int, Field(strict=True, ge=1, le=PUBLIC_FILE_MAX_BYTES)]

    @model_validator(mode="after")
    def _https_public_host(self) -> PublicFile:
        host = public_fetch_host(self.url)
        if host is None:
            raise ValueError(
                "a public file source is an https URL on a public fully qualified host "
                "(no credentials, no port, no query or fragment)"
            )
        return self


class PublicArtifactSource(_Strict):
    """Pinned public files fetched on the executing provider (ADR 0097).

    ``redirect_hosts`` are the only other hosts a download may be redirected to (a content
    network behind the pinned host); ``cache`` lets the provider keep the verified bytes by
    digest so a rerun does not refetch (the digest is still verified on every use)."""

    kind: Literal["public_artifact"]
    name: Key
    files: Annotated[list[PublicFile], Field(min_length=1, max_length=32)]
    redirect_hosts: Annotated[list[PublicHost], Field(max_length=8)] = Field(default_factory=list)
    cache: bool = False

    @model_validator(mode="after")
    def _consistent(self) -> PublicArtifactSource:
        names = [f.name for f in self.files]
        if len(set(names)) != len(names):
            raise ValueError("public file names must be unique within an input")
        for host in self.redirect_hosts:
            if canonical_public_host(host) != host:
                raise ValueError("redirect hosts are canonical public fully qualified hosts")
        if len(set(self.redirect_hosts)) != len(self.redirect_hosts):
            raise ValueError("redirect hosts must be unique")
        return self

    @property
    def hosts(self) -> list[str]:
        """Every host a fetch may contact: the pinned hosts, then the redirect hosts."""
        found = {public_fetch_host(f.url) for f in self.files} - {None}
        return sorted(found | set(self.redirect_hosts))

    @model_serializer(mode="wrap")
    def _omit_defaults(self, handler):
        value = handler(self)
        if not self.redirect_hosts:
            value.pop("redirect_hosts", None)
        if not self.cache:
            value.pop("cache", None)
        return value


StageInputV2 = Annotated[
    SnapshotSource
    | StageOutputSource
    | ArtifactSource
    | ArtifactFolderSource
    | ReceiptOutputSource
    | PublicArtifactSource,
    Field(discriminator="kind"),
]


class GateMetricDeclaration(_Strict):
    """A stage metric (by name) that becomes a gate metric record on a pre-registered split."""

    name: MetricName
    partition: Identifier
    unit: Identifier


class GateEvidenceSpec(_Strict):
    """Pre-registered split lock, seed and metrics a stage's attempt is bound to (ADR 0049).

    The human approves these with the spec digest, so a seed, partition or unit can never be
    relabelled after results are seen. The split lock must already exist in the project.

    Exactly one of ``split_lock_id`` (one fold) or ``split_lock_ids`` (a stage that measures
    every fold: 2 to 64 ids, unique and ascending, so each set has one canonical form) is
    set. The absent one is omitted from the dump, so a single-lock spec keeps its digest.
    Readers use ``lock_ids``; ``anchor_lock_id`` is the first listed lock.

    ``test_inputs`` (optional, single-lock stages only, 1 to 8 unique names) names the
    stage's snapshot inputs that hold this fold's test-window rows, for evaluation. Each is
    bounded by the fold's test end instead of its training end, and it is omitted from the
    dump when absent, so a spec that does not use it keeps its digest.
    """

    split_lock_id: Identifier | None = None
    split_lock_ids: Annotated[list[Identifier], Field(min_length=2, max_length=64)] | None = None
    seed: Annotated[int, Field(strict=True, ge=0, le=2**63 - 1)]
    metrics: Annotated[list[GateMetricDeclaration], Field(min_length=1, max_length=16)]
    # At most as many as a stage may hold data inputs: 8, or TESSERA_MAX_STAGE_DATA_INPUTS.
    test_inputs: (
        Annotated[
            list[Key],
            Field(
                min_length=1,
                max_length=ABSOLUTE_MAX_STAGE_DATA_INPUTS,
                json_schema_extra={"maxItems": MAX_STAGE_DATA_INPUTS},
            ),
        ]
        | None
    ) = None

    @field_validator("test_inputs")
    @classmethod
    def _test_input_count(cls, value):
        if value is not None:
            check_input_count(
                len(value), MAX_STAGE_DATA_INPUTS, DEFAULT_MAX_STAGE_DATA_INPUTS, "test inputs"
            )
        return value

    @model_validator(mode="after")
    def _one_lock_form(self):
        if (self.split_lock_id is None) == (self.split_lock_ids is None):
            raise ValueError("gate_evidence needs exactly one of split_lock_id or split_lock_ids")
        ids = self.split_lock_ids
        if ids is not None and ids != sorted(set(ids)):
            raise ValueError("gate_evidence split_lock_ids must be unique and ascending")
        names = self.test_inputs
        if names is not None:
            if len(set(names)) != len(names):
                raise ValueError("gate_evidence test_inputs must be unique")
            if ids is not None:
                raise ValueError("gate_evidence test_inputs need a single split_lock_id")
        return self

    @model_serializer(mode="wrap")
    def _omit_absent_lock_form(self, handler):
        value = handler(self)
        if self.split_lock_id is None:
            value.pop("split_lock_id", None)
        if self.split_lock_ids is None:
            value.pop("split_lock_ids", None)
        if self.test_inputs is None:
            value.pop("test_inputs", None)
        return value

    @property
    def lock_ids(self) -> tuple[str, ...]:
        if self.split_lock_ids is not None:
            return tuple(self.split_lock_ids)
        return (self.split_lock_id,)  # type: ignore[return-value]

    @property
    def anchor_lock_id(self) -> str:
        return self.lock_ids[0]


# ADR 0068: the purpose a sealed partition is opened for; one claim per (digest, scope).
ClaimScope = Annotated[str, StringConstraints(pattern=r"^[a-z0-9][a-z0-9._:/-]{0,127}$")]


class HoldoutClaimSpec(_Strict):
    """A sealed partition the stage opens once (ADR 0068).

    ``input`` names one of the stage's own inputs: a ``snapshot`` or ``artifact`` input whose
    pinned digest equals ``partition_digest``. The platform records at most one claim per
    (project, ``partition_digest``, ``claim_scope``) and refuses every later one."""

    input: Key
    partition_digest: Sha256Digest
    claim_scope: ClaimScope


class EvaluationSpec(_Strict):
    """An evaluation stage: it runs the spec's scorer image on custody inputs (ADR 0068).

    ``final`` marks the stage the spec designates as final: no other stage may consume its
    outputs, so a score on a sealed partition can never feed back into selection. Only a
    final stage may declare ``holdout``. The scored values are the stage's ``metrics``."""

    final: bool = False
    holdout: HoldoutClaimSpec | None = None

    @model_serializer(mode="wrap")
    def _omit_absent(self, handler):
        value = handler(self)
        if self.holdout is None:
            value.pop("holdout", None)
        return value


# ADR 0164: the role a sealed input or artifact is opened for (for example ``evaluation``).
SealRole = Annotated[str, StringConstraints(pattern=r"^[a-z][a-z0-9_-]{0,31}$")]
MAX_SEALS = 32
MAX_STAGE_ROLES = 8


class SealSpec(_Strict):
    """Data a v2 spec seals for one role (ADR 0164).

    Name exactly one target: ``digest``, the pinned digest of a ``snapshot`` or ``artifact``
    input (sealed wherever any stage mounts it), or ``stage`` and ``output``, one output of a
    stage in this spec. Only a stage whose ``roles`` include ``role`` may mount the sealed data
    or anything derived from it inside the spec; parsing refuses every other stage."""

    name: Key
    role: SealRole
    digest: Sha256Digest | None = None
    stage: Key | None = None
    output: Key | None = None

    @model_validator(mode="after")
    def _one_target(self) -> SealSpec:
        if (self.stage is None) != (self.output is None):
            raise ValueError(f"Seal {self.name!r}: stage and output go together")
        if (self.digest is None) == (self.stage is None):
            raise ValueError(f"Seal {self.name!r}: name exactly one of digest and stage/output")
        return self

    @model_serializer(mode="wrap")
    def _omit_absent(self, handler):
        value = handler(self)
        for key in ("digest", "stage", "output"):
            if value.get(key) is None:
                value.pop(key, None)
        return value


# ADR 0060: a stage may name further provider candidates after its own, in order.
MAX_ALTERNATE_PROVIDERS = 4
# ADR 0070: a stage's placement tags, matched by an operator placement preference.
MAX_PLACEMENT_TAGS = 8
PlacementTag = Annotated[str, StringConstraints(pattern=r"^[a-z][a-z0-9_-]{0,31}$")]


class ProviderCandidate(_Strict):
    """One more place a stage may run (ADR 0060). Approved with the spec digest.

    ``max_exposure_cents`` is this candidate's cost estimate, held while it runs; absent, the
    stage's own ``max_exposure_cents`` is used. It may never exceed the stage's value, which
    stays the per-run cap a person approved."""

    provider: ProviderId
    runtime: ProviderId
    provider_config: dict[str, Any] = {}  # noqa: RUF012 - pydantic copies defaults
    max_exposure_cents: Cents | None = None

    @model_serializer(mode="wrap")
    def _omit_absent(self, handler):
        value = handler(self)
        if self.max_exposure_cents is None:
            value.pop("max_exposure_cents", None)
        return value


# ADR 0141: what submit did about a heavy stage that listed no remote candidate. Tessera writes
# it (a submitted value is discarded and recomputed); ``added`` with the reason
# ``operator_heavy_remote_candidate`` means the first alternate is the candidate Tessera added,
# otherwise ``reason`` says why none was added. It is part of the digest a person approves.
HEAVY_REMOTE_ADDED = "operator_heavy_remote_candidate"
HEAVY_REMOTE_REFUSED = "candidate_refused"
ReasonCode = Annotated[str, StringConstraints(pattern=r"^[a-z][a-z0-9_]{0,63}$")]


class HeavyRemoteRecord(_Strict):
    added: StrictBool
    reason: ReasonCode
    provider: ProviderId
    signals: Annotated[list[Annotated[str, StringConstraints(max_length=64)]], Field(max_length=16)]
    profile: Key | None = None
    max_exposure_cents: Cents | None = None
    detail: Annotated[str, StringConstraints(max_length=500)] | None = None
    # Amendment 2026-11-23c: why a refused candidate (``candidate_refused``) was refused, in
    # structured form: ``license_label`` (with the effective ``labels``), ``data_class`` (with
    # the class not admitted), ``input_not_admitted`` or ``other``. Absent on every other record.
    cause: ReasonCode | None = None
    labels: (
        Annotated[
            list[Annotated[str, StringConstraints(pattern=r"^[a-z][a-z0-9_-]{0,31}$")]],
            Field(max_length=64),
        ]
        | None
    ) = None
    data_class: TrustClass | None = None

    @model_validator(mode="after")
    def _consistent(self) -> HeavyRemoteRecord:
        if self.added != (self.reason == HEAVY_REMOTE_ADDED):
            raise ValueError("heavy_remote_candidate: added and reason disagree")
        if self.added and (self.profile is None or self.max_exposure_cents is None):
            raise ValueError("heavy_remote_candidate: an added candidate names its profile and cap")
        # A record stored before the amendment has no cause; only a refused one may name it.
        if self.cause is not None and self.reason != HEAVY_REMOTE_REFUSED:
            raise ValueError("heavy_remote_candidate: only a refused candidate names its cause")
        if self.labels is not None and self.cause != "license_label":
            raise ValueError("heavy_remote_candidate: labels belong to a license_label cause")
        if self.data_class is not None and self.cause != "data_class":
            raise ValueError("heavy_remote_candidate: data_class belongs to a data_class cause")
        return self

    @model_serializer(mode="wrap")
    def _omit_absent(self, handler):
        value = handler(self)
        for name in ("profile", "max_exposure_cents", "detail", "cause", "labels", "data_class"):
            if getattr(self, name) is None:
                value.pop(name, None)
        return value


# ADR 0123: a stage that BUILDS an image from a pinned, public build context and pushes it to a
# registry the operator allows. The builder image is the stage's own (pinned) ``image``; the
# provider derives the builder's arguments, so an author supplies no argv, env or egress.
BUILD_RUNTIME = "docker-build-v1"
BUILD_ARGV = ("tessera-image-build",)
# The builder's egress byte budget is an EgressPolicy.max_egress_bytes, capped at 2 GiB.
BUILD_MAX_TRANSFER_BYTES = 2 * 1024**3
DockerfilePath = Annotated[
    str, StringConstraints(pattern=r"^[A-Za-z0-9][A-Za-z0-9._/-]{0,198}$", max_length=200)
]
# host[:port]/path, lowercase; the host is checked with the shared public-host rule.
RegistryRepository = Annotated[
    str,
    StringConstraints(
        pattern=r"^[a-z0-9]+(?:[.-][a-z0-9]+)*(?::[0-9]{1,5})?/[a-z0-9]+(?:[._/-][a-z0-9]+)*$",
        max_length=255,
    ),
]


def registry_host(repository: str) -> str | None:
    """The canonical host of ``host[:port]/path`` when it is a public registry host on 443."""
    head = repository.split("/", 1)[0]
    host, _, port = head.partition(":")
    if port not in ("", "443"):
        return None
    return canonical_public_host(host)


def image_registry_host(image: str) -> str | None:
    """The registry host of a pinned ``host/path@sha256:...`` image reference, if it names one."""
    name = image.split("@", 1)[0]
    if "/" not in name:
        return None  # a bare name resolves against the builder's own default registry
    head = name.split("/", 1)[0]
    if "." not in head and ":" not in head and head != "localhost":
        return None  # ``org/name`` is a path on the default registry, not a host
    return registry_host(name)


class BuildSpec(_Strict):
    """What an image-build stage builds (ADR 0123)."""

    context_input: Key  # a pinned, public ``snapshot`` input of the stage: the build context
    dockerfile: DockerfilePath = "Dockerfile"  # a path inside the context
    base_images: Annotated[list[PinnedImage], Field(min_length=1, max_length=8)]
    repository: RegistryRepository  # where the built image is pushed (a registered destination)
    push: bool = True
    max_transfer_bytes: Annotated[int, Field(strict=True, ge=1, le=BUILD_MAX_TRANSFER_BYTES)] = (
        BUILD_MAX_TRANSFER_BYTES
    )

    @model_validator(mode="after")
    def _consistent(self) -> BuildSpec:
        if any(part in {"", ".", ".."} for part in self.dockerfile.split("/")):
            raise ValueError("the Dockerfile path is a plain path inside the build context")
        if registry_host(self.repository) is None:
            raise ValueError("the repository host is a public registry host on port 443")
        if len(set(self.base_images)) != len(self.base_images):
            raise ValueError("base images must be distinct")
        return self


class StageV2(_Strict):
    key: Key
    provider: ProviderId
    runtime: ProviderId
    # Validated by the provider's strict config model; part of the digest; never secrets.
    provider_config: dict[str, Any] = {}  # noqa: RUF012 - pydantic copies defaults
    # Exactly one of ``image`` and ``image_from`` (ADR 0123); a stored spec always has ``image``.
    image: PinnedImage | None = None
    argv: Annotated[list[RawString4000], Field(min_length=1, max_length=128)]
    env: dict[str, RawString4000] | None = None
    egress: EgressPolicy | None = None
    max_duration_seconds: StrictDuration
    max_exposure_cents: Cents = 0
    grant_ttl_seconds: Annotated[int, Field(strict=True, ge=60, le=43200)] = 900
    retry: RetryPolicy = RetryPolicy()
    scratch_bytes: ScratchBytes | None = None
    # At most MAX_STAGE_DATA_INPUTS data inputs plus the code input (ADR 0121, ``_input_limit``).
    # ``max_length`` is the absolute ceiling; ``_input_count`` applies the configured limit, which
    # the published schema shows.
    inputs: Annotated[
        list[StageInputV2],
        Field(
            min_length=1,
            max_length=ABSOLUTE_MAX_STAGE_DATA_INPUTS + 1,
            json_schema_extra={"maxItems": MAX_STAGE_DATA_INPUTS + 1},
        ),
    ]
    outputs: Annotated[list[OutputSpec], Field(min_length=1, max_length=128)]
    metrics: Annotated[list[MetricSpec], Field(max_length=16)] = []
    stop_when: Annotated[list[StopRule], Field(max_length=8)] = []
    # ADR 0239: absent keeps every earlier spec digest.
    completion: Annotated[list[CompletionCheck], Field(max_length=8)] = []
    # Narrows the provider's trust setting for this stage; never widens it (ADR 0040 section 4).
    send_classes: Annotated[list[TrustClass], Field(min_length=1, max_length=3)] | None = None
    # Absent keeps every existing spec digest unchanged.
    gate_evidence: GateEvidenceSpec | None = None
    # ADR 0060: ordered further candidates after ``provider``; absent keeps the digest.
    alternate_providers: (
        Annotated[list[ProviderCandidate], Field(min_length=1, max_length=MAX_ALTERNATE_PROVIDERS)]
        | None
    ) = None
    # ADR 0068: an evaluation stage and its one-time holdout claim; absent keeps the digest.
    evaluation: EvaluationSpec | None = None
    # ADR 0070: declarative labels an operator placement preference may match (for example
    # ``heavy``). They never name a destination or change a check; absent keeps the digest.
    placement_tags: (
        Annotated[list[PlacementTag], Field(min_length=1, max_length=MAX_PLACEMENT_TAGS)] | None
    ) = None
    # ADR 0088: the stage's declared memory and expected runtime estimates, read only by default
    # placement (neither is a request or a limit; ``max_duration_seconds`` stays the cap). Absent
    # keeps the digest.
    memory_bytes: MemoryBytes | None = None
    expected_duration_seconds: Annotated[int, Field(strict=True, ge=1, le=7 * 86_400)] | None = None
    # ADR 0095: the name of one of this stage's pinned ``snapshot`` inputs that carries the
    # stage's code (a content-addressed input mounted like any other, run by a generic deps-only
    # image). Naming it makes the code's digest and files part of the receipt. Absent keeps the
    # digest.
    code_input: Key | None = None
    # ADR 0123: this stage builds and pushes an image (see ``BuildSpec``); absent keeps the digest.
    build: BuildSpec | None = None
    # ADR 0123: submit-time lineage of the image (request form and resolution record).
    image_from: ImageFromSource | None = None
    image_resolved_from: ImageLineage | None = None
    # ADR 0141: set by submit only (see ``HeavyRemoteRecord``): a submitted value is discarded
    # and recomputed there, never trusted. Absent keeps the digest.
    heavy_remote_candidate: HeavyRemoteRecord | None = None
    # ADR 0164: the roles this stage acts in; only a stage declaring a seal's role may read the
    # sealed data. Absent keeps the digest.
    roles: Annotated[list[SealRole], Field(min_length=1, max_length=MAX_STAGE_ROLES)] | None = None
    # ADR 0234: what this stage's own failure (or unknown outcome) does to the rest of the
    # campaign; overrides the campaign-level value. Absent keeps the digest.
    on_stage_failure: StageFailurePolicy | None = None
    # ADR 0278: how often the Salad runtime uploads the stage's latest complete checkpoint
    # (its declared ``checkpoint.bin`` output) while the entry runs. Absent keeps the runtime's
    # fixed interval and every earlier spec digest. The interval must let the runtime's bounded
    # periodic uploads (CHECKPOINT_PERIODIC_UPLOADS) span the whole ``max_duration_seconds``, so a
    # lost node never loses more than one interval of work to an exhausted upload budget.
    checkpoint_every_seconds: (
        Annotated[
            int,
            Field(strict=True, ge=CHECKPOINT_EVERY_MIN_SECONDS, le=CHECKPOINT_EVERY_MAX_SECONDS),
        ]
        | None
    ) = None
    # GPUs a docker-gpu-v1 container gets; which ones is the worker operator's choice. Required
    # when the stage or one of its alternates runs on docker-gpu-v1 and refused otherwise.
    # Absent keeps the digest.
    gpu_count: Annotated[int, Field(strict=True, ge=1, le=8)] | None = None

    @model_validator(mode="after")
    def _gpu_runtime(self) -> StageV2:
        runtimes = {self.runtime, *(item.runtime for item in self.alternate_providers or ())}
        if DOCKER_GPU_RUNTIME not in runtimes:
            if self.gpu_count is not None:
                raise ValueError(
                    f"Stage {self.key}: gpu_count is only for runtime {DOCKER_GPU_RUNTIME}"
                )
            return self
        if self.gpu_count is None:
            raise ValueError(f"Stage {self.key}: runtime {DOCKER_GPU_RUNTIME} requires gpu_count")
        if self.egress is not None:
            raise ValueError(
                f"{GPU_STAGE_REQUIRES_NO_NETWORK}: stage {self.key} runs on "
                f"{DOCKER_GPU_RUNTIME}, which never has a network, so it cannot declare egress"
            )
        return self

    @model_validator(mode="after")
    def _checkpoint_interval(self) -> StageV2:
        every = self.checkpoint_every_seconds
        if every is None:
            return self
        paths = {output.path for output in self.outputs}
        if CHECKPOINT_OUTPUT_PATH not in paths or DIAGNOSTIC_OUTPUT_PATH not in paths:
            raise ValueError(
                f"Stage {self.key} checkpoint_every_seconds needs declared outputs "
                f"{CHECKPOINT_OUTPUT_PATH!r} and {DIAGNOSTIC_OUTPUT_PATH!r}"
            )
        seconds = int(self.max_duration_seconds)
        if every > seconds:
            raise ValueError(
                f"Stage {self.key} checkpoint_every_seconds exceeds its max_duration_seconds"
            )
        if every * CHECKPOINT_PERIODIC_UPLOADS < seconds:
            minimum = -(-seconds // CHECKPOINT_PERIODIC_UPLOADS)
            raise ValueError(
                f"Stage {self.key} checkpoint_every_seconds {every} leaves the end of the run "
                f"without checkpoints: the runtime makes at most {CHECKPOINT_PERIODIC_UPLOADS} "
                f"periodic uploads, so use at least {minimum} for max_duration_seconds {seconds}"
            )
        return self

    @model_validator(mode="after")
    def _one_image(self) -> StageV2:
        if (self.image is None) == (self.image_from is None):
            raise ValueError(f"Stage {self.key} names exactly one of image and image_from")
        if self.image_resolved_from is not None and self.image_from is not None:
            raise ValueError(f"Stage {self.key}: image_resolved_from is set by submit only")
        return self

    @model_validator(mode="after")
    def _distinct_tags(self) -> StageV2:
        if self.placement_tags is not None and len(set(self.placement_tags)) != len(
            self.placement_tags
        ):
            raise ValueError(f"Stage {self.key} placement_tags must be distinct")
        if self.expected_duration_seconds is not None and self.expected_duration_seconds > int(
            self.max_duration_seconds
        ):
            raise ValueError(
                f"Stage {self.key} expected_duration_seconds exceeds its max_duration_seconds"
            )
        return self

    @field_validator("inputs")
    @classmethod
    def _input_count(cls, value):
        check_input_count(
            len(value),
            MAX_STAGE_DATA_INPUTS + 1,
            DEFAULT_MAX_STAGE_DATA_INPUTS + 1,
            "stage inputs, the code input included",
        )
        return value

    @model_validator(mode="after")
    def _input_limit(self) -> StageV2:
        # ADR 0121: the one named code input sits outside the data-input limit; any other input
        # beyond it is refused, so a stage holds at most one input more than the limit.
        code = [
            item
            for item in self.inputs
            if self.code_input is not None
            and item.name == self.code_input
            and item.kind == "snapshot"
        ]
        if len(self.inputs) - min(len(code), 1) > MAX_STAGE_DATA_INPUTS:
            configured = MAX_STAGE_DATA_INPUTS != DEFAULT_MAX_STAGE_DATA_INPUTS
            raise ValueError(
                f"Stage {self.key} has more than {MAX_STAGE_DATA_INPUTS} data inputs (only a "
                "code_input naming one of its pinned snapshot inputs is outside that limit)"
                + (f"; {ENV_MAX_STAGE_DATA_INPUTS} sets it" if configured else "")
            )
        return self

    @model_serializer(mode="wrap")
    def _omit_absent(self, handler):
        value = handler(self)
        if self.on_stage_failure is None:
            value.pop("on_stage_failure", None)
        if self.checkpoint_every_seconds is None:
            value.pop("checkpoint_every_seconds", None)
        if self.gpu_count is None:
            value.pop("gpu_count", None)
        if self.placement_tags is None:
            value.pop("placement_tags", None)
        if self.memory_bytes is None:
            value.pop("memory_bytes", None)
        if self.expected_duration_seconds is None:
            value.pop("expected_duration_seconds", None)
        if self.code_input is None:
            value.pop("code_input", None)
        if self.build is None:
            value.pop("build", None)
        if self.image is None:
            value.pop("image", None)
        if self.image_from is None:
            value.pop("image_from", None)
        if self.image_resolved_from is None:
            value.pop("image_resolved_from", None)
        if self.heavy_remote_candidate is None:
            value.pop("heavy_remote_candidate", None)
        if self.roles is None:
            value.pop("roles", None)
        if not self.completion:
            value.pop("completion", None)
        if self.evaluation is None:
            value.pop("evaluation", None)
        if self.send_classes is None:
            value.pop("send_classes", None)
        if self.gate_evidence is None:
            value.pop("gate_evidence", None)
        if self.scratch_bytes is None:
            value.pop("scratch_bytes", None)
        if self.alternate_providers is None:
            value.pop("alternate_providers", None)
        return value


# G-06: the one timestamp form a spec may carry, so the digested text is canonical.
NOT_BEFORE_PATTERN = r"^[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}Z$"
NotBefore = Annotated[str, StringConstraints(pattern=NOT_BEFORE_PATTERN)]


def parse_not_before(value: str | None) -> datetime | None:
    """The UTC instant of a spec's ``not_before`` text, or None when absent."""
    if value is None:
        return None
    return datetime.strptime(value, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=UTC)


PREFLIGHT_DEFAULT_SECONDS = 120
PREFLIGHT_MIN_SECONDS = 60
PREFLIGHT_MAX_SECONDS = 900
PREFLIGHT_DEFAULT_CENTS = 50
PREFLIGHT_DEFAULT_ARGV = ("--preflight",)
# Why a stage of a spec has no preflight stage: it is scored (evaluation or gate evidence), reads
# sealed data (preflight never touches either), builds and pushes an image, or reads such a
# stage's output.
PreflightExclusion = Literal["evaluation", "sealed", "build", "upstream_excluded"]


class PreflightPolicy(_Strict):
    """A campaign that asks for a preflight (opt-in): it is admitted only after a preflight
    campaign derived from its exact stored spec digest has succeeded. Each distinct stage type
    runs once for at most ``seconds`` with ``append_argv`` added to its argv, under a campaign cap
    of ``budget_cap_cents`` (counted against the same program budget as any campaign)."""

    seconds: Annotated[
        int, Field(strict=True, ge=PREFLIGHT_MIN_SECONDS, le=PREFLIGHT_MAX_SECONDS)
    ] = PREFLIGHT_DEFAULT_SECONDS
    budget_cap_cents: Annotated[int, Field(strict=True, ge=1, le=5000)] = PREFLIGHT_DEFAULT_CENTS
    append_argv: Annotated[list[RawString4000], Field(max_length=16)] = Field(
        default_factory=lambda: list(PREFLIGHT_DEFAULT_ARGV)
    )
    # False: stages whose argv and env differ only in numbers (and that may differ in inputs,
    # metrics or durations) are one type; True: the argv and env must match exactly.
    split_by_argv: bool = False


class PreflightCover(_Strict):
    stage: Key
    covers: Annotated[list[Key], Field(min_length=1, max_length=MAX_STAGES_V2)]


class PreflightExcluded(_Strict):
    stage: Key
    reason: PreflightExclusion


class PreflightMark(_Strict):
    """Marks a campaign as the preflight of another spec. Written by the derivation only; such a
    campaign can never be scored: it may not declare seals, evaluation, gate evidence or roles,
    and its outputs may not be referenced by another campaign."""

    source_spec_digest: Sha256Digest
    seconds: Annotated[int, Field(strict=True, ge=PREFLIGHT_MIN_SECONDS, le=PREFLIGHT_MAX_SECONDS)]
    stages: Annotated[list[PreflightCover], Field(min_length=1, max_length=MAX_STAGES_V2)]
    excluded: Annotated[list[PreflightExcluded], Field(max_length=MAX_STAGES_V2)] = []  # noqa: RUF012

    @model_serializer(mode="wrap")
    def _omit_empty(self, handler):
        value = handler(self)
        if not self.excluded:
            value.pop("excluded", None)
        return value


WAVE_LABEL_PATTERN = r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$"
MAX_WAVE_BUDGET_CENTS = 1_000_000


class CampaignMetadata(_Strict):
    """Descriptive labels of a campaign: which wave it belongs to and which arm and seed it is.

    Labels only. No check, approval, placement or budget rule reads them, so
    ``wave_budget_ceiling`` (cents) states what the submitter asked the wave to stay within; it
    is not an approval and does not bind one campaign's cap. They are part of the spec digest."""

    wave_label: Annotated[str, StringConstraints(pattern=WAVE_LABEL_PATTERN)] | None = None
    arm: Annotated[str, StringConstraints(pattern=WAVE_LABEL_PATTERN)] | None = None
    seed: Annotated[int, Field(strict=True, ge=0, le=2**63 - 1)] | None = None
    wave_budget_ceiling: (
        Annotated[int, Field(strict=True, ge=0, le=MAX_WAVE_BUDGET_CENTS)] | None
    ) = None

    @model_validator(mode="after")
    def _not_empty(self) -> CampaignMetadata:
        if all(value is None for value in self.__dict__.values()):
            raise ValueError("metadata must set at least one field")
        return self

    @model_serializer(mode="wrap")
    def _omit_absent(self, handler):
        return {key: value for key, value in handler(self).items() if value is not None}


class CampaignSpecV2(_Strict):
    version: Literal[2]
    name: Annotated[str, StringConstraints(min_length=1, max_length=200)]
    budget_cap_cents: Cents = DEFAULT_CAMPAIGN_BUDGET_CAP_CENTS
    currency: Literal["USD"] = "USD"
    deadline_seconds: Annotated[int, Field(strict=True, ge=60, le=7 * 86_400)]
    # Providers this campaign must never use (narrows; a stage naming one is refused).
    forbid_providers: Annotated[list[ProviderId], Field(max_length=16)] = []  # noqa: RUF012
    # G-06: nothing runs before this UTC instant (``YYYY-MM-DDTHH:MM:SSZ``). An approved campaign
    # waits for it; the approval's own expiry still bounds the wait. Part of the spec digest when
    # present; absent keeps every existing digest.
    not_before: NotBefore | None = None
    stages: Annotated[list[StageV2], Field(min_length=1, max_length=MAX_STAGES_V2)]
    # ADR 0164: inputs and artifacts sealed for a role; absent keeps every existing digest.
    seals: Annotated[list[SealSpec], Field(min_length=1, max_length=MAX_SEALS)] | None = None
    # ADR 0234: ``continue`` (the default when absent): a failed or unknown stage holds only its
    # transitive dependants; ``stop``: the fail-fast stop of ADR 0038. Absent keeps the digest.
    on_stage_failure: StageFailurePolicy | None = None
    # Opt-in preflight requirement; absent keeps every existing digest and today's admission.
    preflight: PreflightPolicy | None = None
    # Set only on a derived preflight campaign; absent keeps every existing digest.
    preflight_of: PreflightMark | None = None
    # See ``MaxParallelStages``; absent keeps every existing digest and today's behaviour.
    max_parallel_stages: MaxParallelStages | None = None

    # ADR 0192: optional research-module pin. Omitted when absent, so existing digests stay.
    # Approval binds the pin next to spec_digest: a change of either field changes the digest,
    # and submit/approve (providers=True) also checks the live registry.
    module_id: ModuleId | None = None
    module_digest: Sha256Digest | None = None
    # Optional instance config pin; omitted when absent so existing digests stay.
    config_digest: Sha256Digest | None = None
    # ADR 0192: the point in time this campaign reasons as of (``YYYY-MM-DDTHH:MM:SSZ``).
    # Admission refuses a dataset snapshot input declared available after it. Omitted when
    # absent so existing digests stay.
    as_of: AvailableAt | None = None
    # ADR 0194: locked experiments this campaign is bound to (plan and gate).
    # Admission refuses a missing, unlocked or superseded experiment. Omitted when absent so
    # existing digests stay.
    experiments: (
        Annotated[list[ExperimentBinding], Field(min_length=1, max_length=MAX_EXPERIMENT_BINDINGS)]
        | None
    ) = None
    # Wave, arm and seed labels; absent keeps every existing digest.
    metadata: CampaignMetadata | None = None

    def _preflight_problems(self) -> Iterator[Problem]:
        if self.preflight_of is None:
            if self.preflight is not None and self.preflight.budget_cap_cents > (
                self.budget_cap_cents
            ):
                yield Problem(
                    "preflight_cap_exceeds_campaign",
                    "preflight.budget_cap_cents",
                    "preflight.budget_cap_cents exceeds the campaign budget_cap_cents",
                )
            return
        if self.preflight is not None:
            yield Problem(
                "preflight_of_preflight",
                "preflight",
                "A preflight campaign cannot itself ask for a preflight",
            )
        if self.seals is not None:
            yield Problem("preflight_sealed", "seals", "A preflight campaign cannot declare seals")
        for index, stage in enumerate(self.stages):
            if (
                stage.evaluation is not None
                or stage.gate_evidence is not None
                or stage.roles is not None
            ):
                yield Problem(
                    "preflight_scored",
                    f"stages[{index}]",
                    f"Preflight stage {stage.key} cannot declare evaluation, gate_evidence or "
                    "roles: preflight outputs are never scored",
                )

    def _binding_problems(self) -> Iterator[Problem]:
        """The research module, experiment and size rules of the spec as a whole."""
        if (self.module_id is None) != (self.module_digest is None):
            yield Problem(
                "module_pin_incomplete",
                "module_id" if self.module_id is None else "module_digest",
                "module_id and module_digest must be set together",
            )
        if self.experiments is not None:
            for index in _repeats([binding.experiment_id for binding in self.experiments]):
                yield Problem(
                    "duplicate_experiment",
                    f"experiments[{index}].experiment_id",
                    "experiments must name each experiment once",
                )
            gated = {stage.key for stage in self.stages if stage.gate_evidence is not None}
            for index, binding in enumerate(self.experiments):
                for position, key in enumerate(binding.stage_keys or ()):
                    if key not in gated:
                        yield Problem(
                            "experiment_stage_not_gated",
                            f"experiments[{index}].stage_keys[{position}]",
                            f"experiment {binding.experiment_id} names stage {key}, which has "
                            "no gate_evidence",
                        )
        if self.config_digest is not None and self.module_id is None:
            yield Problem(
                "config_without_module",
                "config_digest",
                "config_digest requires module_id and module_digest",
            )
        encoded = json.dumps(self.model_dump(mode="json"), sort_keys=True, separators=(",", ":"))
        if len(encoded.encode()) > MAX_SPEC_BYTES_V2:
            yield Problem("spec_too_large", "spec", "Campaign spec exceeds 1 MiB of canonical JSON")

    @field_validator("not_before")
    @classmethod
    def _real_instant(cls, value: str | None) -> str | None:
        try:
            parse_not_before(value)
        except ValueError:
            raise ValueError(
                "not_before must be a real UTC time like 2026-12-01T09:00:00Z"
            ) from None
        return value

    @field_validator("as_of")
    @classmethod
    def _real_as_of(cls, value: str | None) -> str | None:
        try:
            parse_available_at(value)
        except ValueError:
            raise ValueError("as_of must be a real UTC time like 2026-12-01T09:00:00Z") from None
        return value

    @model_serializer(mode="wrap")
    def _omit_absent_not_before(self, handler):
        value = handler(self)
        if self.as_of is None:
            value.pop("as_of", None)
        if self.not_before is None:
            value.pop("not_before", None)
        if self.seals is None:
            value.pop("seals", None)
        if self.on_stage_failure is None:
            value.pop("on_stage_failure", None)
        if self.preflight is None:
            value.pop("preflight", None)
        if self.preflight_of is None:
            value.pop("preflight_of", None)
        if self.max_parallel_stages is None:
            value.pop("max_parallel_stages", None)
        if self.module_id is None:
            value.pop("module_id", None)
        if self.module_digest is None:
            value.pop("module_digest", None)
        if self.config_digest is None:
            value.pop("config_digest", None)
        if self.experiments is None:
            value.pop("experiments", None)
        if self.metadata is None:
            value.pop("metadata", None)
        return value

    @model_validator(mode="after")
    def _structure(self) -> CampaignSpecV2:
        found = [*self._preflight_problems(), *self._binding_problems()]
        _raise_structure(_normalize_v2(self, found), found)
        if self.preflight is not None:
            # ADR 0276: refused here rather than stranded at admission: some stage must be
            # derivable into a valid preflight spec.
            from .campaign_preflight import PreflightError, derive_preflight

            try:
                derive_preflight(self)
            except PreflightError as error:
                raise SpecProblems(
                    [Problem("preflight_underivable", "preflight", str(error))]
                ) from None
        return self


AnyCampaignSpec = Annotated[CampaignSpec | CampaignSpecV2, Field(discriminator="version")]
_SPEC_ADAPTER: TypeAdapter[Any] = TypeAdapter(AnyCampaignSpec)


@contextmanager
def submitted_metric_categories(spec: Any) -> Iterator[None]:
    """Read a submitted spec whose pinned module is not active without needing its categories.

    Only an active module registers its metric categories, so a strict read would call them
    invalid and hide the reason. This admits nothing: the module check of every submission
    refuses a pin of a module that is not active."""
    pin = spec.get("module_id") if isinstance(spec, dict) else getattr(spec, "module_id", None)
    if not isinstance(pin, str) or pin in module_ids():
        yield
        return
    with stored_metric_categories():
        yield


def _read_submitted(value: Any, handler: Callable[[Any], Any]) -> Any:
    with submitted_metric_categories(value):
        return handler(value)


# The spec of a request that submits a campaign or approves its submission.
SubmittedCampaignSpec = Annotated[AnyCampaignSpec, WrapValidator(_read_submitted)]


def parse_spec(value: Any) -> CampaignSpec | CampaignSpecV2:
    """Validate a spec of either version from a mapping or a spec model."""
    if isinstance(value, CampaignSpec | CampaignSpecV2):
        return value
    return _SPEC_ADAPTER.validate_python(value)


# Provider validation (runtimes, config, output limits) reads the mutable provider registry,
# so it runs only where a spec enters or is approved: a stored, approved spec is parsed
# structurally and a registry change never stops an in-flight campaign from parsing.
_PROVIDER_CHECKS: ContextVar[bool] = ContextVar("campaign_provider_checks", default=True)


def parse_spec_json(text: str, *, providers: bool = False) -> CampaignSpec | CampaignSpecV2:
    """Parse a stored spec. Structural only unless ``providers`` (submit and approve)."""
    token = _PROVIDER_CHECKS.set(providers)
    try:
        if providers:
            spec = _SPEC_ADAPTER.validate_json(text)
        else:
            # ADR 0192: a stored spec re-reads its namespaced metric categories
            # structurally, so a disabled module never makes it unreadable.
            with stored_metric_categories():
                spec = _SPEC_ADAPTER.validate_json(text)
    finally:
        _PROVIDER_CHECKS.reset(token)
    if isinstance(spec, CampaignSpecV2) and any(
        isinstance(item, ReceiptOutputSource) for stage in spec.stages for item in stage.inputs
    ):
        raise ValueError("A stored spec cannot hold an unresolved receipt_output input.")
    if isinstance(spec, CampaignSpecV2) and any(
        stage.image_from is not None or stage.image is None for stage in spec.stages
    ):
        raise ValueError("A stored spec cannot hold an unresolved image_from reference.")
    if providers:
        check_spec_module(spec)
    return spec


def _v1_shape_problems(stage: StageSpec, at: str) -> Iterator[Problem]:
    """v1 field rules tied to its two backends (v2 stages are checked by their provider)."""
    label = f"Stage {stage.key}"
    if stage.backend == LOCAL_CPU_BACKEND and stage.env is not None:
        yield Problem(
            "env_unsupported", f"{at}.env", f"{label}: env is not supported for {LOCAL_CPU_BACKEND}"
        )
    if stage.scratch_bytes is not None and stage.backend != LOCAL_CPU_BACKEND:
        yield Problem(
            "scratch_unsupported",
            f"{at}.scratch_bytes",
            f"{label}: scratch_bytes is supported only for {LOCAL_CPU_BACKEND}",
        )
    if stage.egress is not None and stage.backend != LOCAL_CPU_BACKEND:
        yield Problem(
            "egress_unsupported",
            f"{at}.egress",
            f"{label}: egress is supported only for {LOCAL_CPU_BACKEND}",
        )
    if (stage.salad is not None) != (stage.backend == SALAD_BACKEND):
        yield Problem(
            "salad_backend_mismatch",
            f"{at}.salad",
            f"{label}: salad is required for, and only for, {SALAD_BACKEND}",
        )


# -- normal form -----------------------------------------------------------------------


@dataclass(frozen=True)
class NormalInput:
    kind: Literal["snapshot", "stage", "artifact", "artifact_folder", "public_artifact"]
    name: str
    # snapshot
    snapshot_id: str | None = None
    digest: str | None = None
    data_class: str | None = None
    # stage: upstream stage and its resolved output paths
    stage: str | None = None
    paths: tuple[str, ...] = ()
    # artifact
    campaign_id: str | None = None
    output: str | None = None
    sha256: str | None = None
    # public_artifact (ADR 0097): (name, url, sha256, max_bytes) per file, the redirect hosts
    # and whether the provider may cache the verified bytes by digest
    public_files: tuple[tuple[str, str, str, int], ...] = ()
    redirect_hosts: tuple[str, ...] = ()
    cache: bool = False
    # artifact_folder (ADR 0209): (output, path, sha256) per file, with campaign_id and stage
    files: tuple[tuple[str, str, str], ...] = ()


def pinned_artifacts(item: Any) -> tuple[NormalInput, ...]:
    """The per-file ``artifact`` view of a pinned input: the input itself for an ``artifact``,
    one entry per file of an ``artifact_folder`` (ADR 0209), nothing for any other kind. Every
    per-file check (resolution, custody, size, holdout, seals, licences) runs on these."""
    kind = getattr(item, "kind", None)
    if kind == "artifact":
        return (item,)
    if kind != "artifact_folder":
        return ()
    return tuple(
        NormalInput(
            "artifact",
            item.name,
            campaign_id=item.campaign_id,
            stage=item.stage,
            output=output,
            sha256=sha256,
            data_class=PRIVATE_DERIVED,
        )
        for output, _path, sha256 in item.files
    )


def input_digests(item: Any) -> tuple[str, ...]:
    """Every content digest a pinned input mounts: a snapshot's digest, an artifact's sha256,
    each file of an artifact folder; nothing for stage or public inputs."""
    if getattr(item, "kind", None) == "snapshot":
        return (item.digest,) if item.digest else ()
    return tuple(pin.sha256 for pin in pinned_artifacts(item) if pin.sha256)


@dataclass(frozen=True)
class NormalOutput:
    name: str
    path: str
    kind: str
    media_type: str | None
    max_bytes: int
    evidence: EvidenceRowsSpec | None = None


@dataclass(frozen=True)
class NormalCandidate:
    provider: str
    runtime: str
    provider_config: dict[str, Any]
    max_exposure_cents: int | None = None


@dataclass(frozen=True)
class NormalStage:
    key: str
    provider: str
    runtime: str
    provider_config: dict[str, Any]
    image: str
    argv: tuple[str, ...]
    env: dict[str, str] | None
    egress: EgressPolicy | None
    max_duration_seconds: Any
    max_exposure_cents: int
    grant_ttl_seconds: int
    retry: RetryPolicy
    inputs: tuple[NormalInput, ...]
    outputs: tuple[NormalOutput, ...]
    metrics: tuple[MetricSpec, ...]
    stop_when: tuple[StopRule, ...]
    max_output_bytes: int
    completion: tuple[CompletionCheck, ...] = ()
    send_classes: tuple[str, ...] | None = None
    gate_evidence: GateEvidenceSpec | None = None
    # v1 only: the spec-level (or Salad block) worker; v2 stages take the provider's.
    worker_principal_id: str | None = None
    scratch_bytes: int | None = None
    # ADR 0060: further provider candidates, in order, after ``provider``.
    alternates: tuple[NormalCandidate, ...] = ()
    # ADR 0068: an evaluation stage (and its one-time holdout claim).
    evaluation: EvaluationSpec | None = None
    # ADR 0070: labels an operator placement preference may match; never a destination.
    placement_tags: tuple[str, ...] = ()
    # ADR 0088: declared memory and expected-runtime estimates (v2 only); placement reads them,
    # nothing enforces them.
    memory_bytes: int | None = None
    expected_duration_seconds: int | None = None
    # ADR 0095: the pinned snapshot input that carries the stage's code, or None.
    code_input: str | None = None
    # ADR 0234: the stage's own ``on_stage_failure`` override, or None (the spec's applies).
    on_stage_failure: str | None = None
    # ADR 0123: the image-build plan (``BuildSpec`` as a dict) or None.
    build: dict[str, Any] | None = None
    # ADR 0164: the roles the stage acts in (a sealed input needs its role here).
    roles: tuple[str, ...] = ()
    # ADR 0278: v2 only; the Salad runtime's checkpoint upload interval, or None.
    checkpoint_every_seconds: int | None = None
    # v2 only; GPUs on a docker-gpu-v1 candidate, unused on any other.
    gpu_count: int | None = None

    @property
    def holdout(self) -> HoldoutClaimSpec | None:
        return None if self.evaluation is None else self.evaluation.holdout

    @property
    def output_paths(self) -> list[str]:
        return [item.path for item in self.outputs]

    @property
    def placement_ids(self) -> tuple[str, ...]:
        """The stage's own provider and its ``alternate_providers``: any attempt may use them."""
        return (self.provider, *(item.provider for item in self.alternates))

    @property
    def reroute_ids(self) -> tuple[str, ...]:
        """ADR 0058 ``retry.reroute_providers``: one candidate list with the others (ADR 0060
        section 5a), usable only by an infrastructure retry and under ADR 0058's limits."""
        return tuple(self.retry.reroute_providers)

    @property
    def candidate_ids(self) -> tuple[str, ...]:
        """Every provider the approved spec lets this stage run on, in candidate order."""
        return (*self.placement_ids, *self.reroute_ids)

    @property
    def has_candidates(self) -> bool:
        """True when the runner places this stage (it names more than one provider)."""
        return len(self.candidate_ids) > 1


def stage_on_candidate(stage: NormalStage, provider_id: str) -> NormalStage:
    """The stage as it runs on one of its approved candidates (ADR 0060).

    The candidate's runtime, provider_config and cost estimate replace the stage's; the
    candidate list is kept so the stage can be placed again. A provider id the stage does not
    name is a programming error (KeyError): nothing outside the approved list is reachable."""
    if provider_id == stage.provider:
        return stage
    if provider_id in stage.reroute_ids and provider_id not in stage.placement_ids:
        # ADR 0058: another worker-grant instance of the same runtime. It runs with its own
        # worker principal and without the stage's provider_config, at the stage's own hold.
        return dataclasses.replace(
            stage, provider=provider_id, worker_principal_id=None, provider_config={}
        )
    for item in stage.alternates:
        if item.provider == provider_id:
            return dataclasses.replace(
                stage,
                provider=item.provider,
                runtime=item.runtime,
                provider_config=dict(item.provider_config),
                max_exposure_cents=(
                    stage.max_exposure_cents
                    if item.max_exposure_cents is None
                    else item.max_exposure_cents
                ),
                worker_principal_id=None,
            )
    raise KeyError(f"Stage {stage.key} has no candidate provider {provider_id!r}")


def stage_candidates(stage: NormalStage) -> tuple[NormalStage, ...]:
    """Each approved candidate of a stage, as the stage would run on it, in order."""
    return tuple(stage_on_candidate(stage, pid) for pid in stage.candidate_ids)


def placement_candidates(stage: NormalStage) -> tuple[NormalStage, ...]:
    """The stage's own provider and alternates as it would run on each (reroute targets are
    checked by ADR 0058's ``check_reroute`` instead)."""
    return tuple(stage_on_candidate(stage, pid) for pid in stage.placement_ids)


@dataclass(frozen=True)
class NormalSpec:
    version: int
    name: str
    budget_cap_cents: int
    deadline_seconds: int
    forbid_providers: tuple[str, ...]
    stages: tuple[NormalStage, ...]
    worker_principal_id: str | None = None
    not_before: str | None = None
    # ADR 0164: the spec's seals (v2 only); empty when the spec declares none.
    seals: tuple[SealSpec, ...] = ()
    # ADR 0234: the spec-level ``on_stage_failure``. A v1 spec keeps the fail-fast stop of
    # ADR 0038 (its shape is frozen); a v2 spec that omits the field continues.
    on_stage_failure: str = "continue"
    # ``MaxParallelStages``: 1 (the default, also when the spec omits it) is today's behaviour.
    max_parallel_stages: int = 1
    # ADR 0192: optional research-module pin; None when the spec declares none.
    module_id: str | None = None
    module_digest: str | None = None
    config_digest: str | None = None

    @property
    def parallel(self) -> bool:
        """The campaign opted into running several stages at once."""
        return self.max_parallel_stages > 1

    def failure_policy(self, key: str) -> str:
        """The ``on_stage_failure`` that governs a failure (or unknown outcome) of ``key``."""
        own = self.stage(key).on_stage_failure
        return own if own is not None else self.on_stage_failure

    def stage(self, key: str) -> NormalStage:
        return next(item for item in self.stages if item.key == key)

    @property
    def max_edges(self) -> int:
        return MAX_INPUT_EDGES if self.version == 1 else MAX_INPUT_EDGES_V2


def _normalize_v1(spec: CampaignSpec) -> NormalSpec:
    stages = []
    for stage in spec.stages:
        is_salad = stage.backend == SALAD_BACKEND
        inputs: list[NormalInput] = []
        for item in stage.inputs:
            if isinstance(item, SnapshotSource):
                inputs.append(
                    NormalInput(
                        "snapshot",
                        item.name,
                        snapshot_id=item.snapshot_id,
                        digest=item.digest,
                        data_class=item.data_class,
                    )
                )
            else:
                inputs.append(
                    NormalInput("stage", item.name, stage=item.stage, paths=tuple(item.paths))
                )
        config = stage.salad.model_dump(mode="json") if stage.salad is not None else {}
        stages.append(
            NormalStage(
                key=stage.key,
                provider=SALAD_PROVIDER if is_salad else LOCAL_DOCKER_PROVIDER,
                runtime=SALAD_RUNTIME if is_salad else DOCKER_CPU_RUNTIME,
                provider_config=config,
                image=stage.image or "",
                argv=tuple(stage.argv),
                env=None if stage.env is None else dict(stage.env),
                egress=stage.egress,
                max_duration_seconds=stage.max_duration_seconds,
                max_exposure_cents=stage.max_exposure_cents,
                grant_ttl_seconds=(
                    stage.salad.grant_ttl_seconds if stage.salad else stage.grant_ttl_seconds
                ),
                retry=stage.retry,
                inputs=tuple(inputs),
                outputs=tuple(
                    NormalOutput(f"out{index}", path, "other", None, stage.max_output_bytes)
                    for index, path in enumerate(stage.output_paths)
                ),
                metrics=tuple(stage.metrics),
                stop_when=tuple(stage.stop_when),
                completion=tuple(stage.completion),
                max_output_bytes=stage.max_output_bytes,
                worker_principal_id=(
                    stage.salad.worker_principal_id if stage.salad else spec.worker_principal_id
                ),
                scratch_bytes=stage.scratch_bytes,
            )
        )
    return NormalSpec(
        1,
        spec.name,
        spec.budget_cap_cents,
        spec.deadline_seconds,
        (),
        tuple(stages),
        spec.worker_principal_id,
        on_stage_failure=STAGE_FAILURE_STOP,
        max_parallel_stages=spec.max_parallel_stages or 1,
    )


def _normalize_v2(spec: CampaignSpecV2, problems: list[Problem] | None = None) -> NormalSpec:
    """A stage input whose source does not resolve raises, or with ``problems`` is recorded
    there and kept without the outputs it could not resolve, so the other checks still run."""

    def refuse(problem: Problem) -> None:
        if problems is None:
            raise SpecProblems([problem])
        problems.append(problem)

    declared = {stage.key: {out.name: out.path for out in stage.outputs} for stage in spec.stages}
    stages = []
    for index, stage in enumerate(spec.stages):
        inputs: list[NormalInput] = []
        for position, item in enumerate(stage.inputs):
            if isinstance(item, SnapshotSource):
                inputs.append(
                    NormalInput(
                        "snapshot",
                        item.name,
                        snapshot_id=item.snapshot_id,
                        digest=item.digest,
                        data_class=item.data_class,
                    )
                )
            elif isinstance(item, StageOutputSource):
                at = f"stages[{index}].inputs[{position}]"
                upstream = declared.get(item.stage)
                missing = [name for name in item.outputs if name not in (upstream or {})]
                if upstream is None:
                    upstream = {}
                    refuse(
                        Problem(
                            "unknown_stage",
                            f"{at}.stage",
                            f"Stage {stage.key} input {item.name} names unknown stage",
                        )
                    )
                elif missing:
                    refuse(
                        Problem(
                            "undeclared_output",
                            f"{at}.outputs",
                            f"Stage {stage.key} input {item.name} uses undeclared outputs "
                            f"of {item.stage}: {sorted(missing)}",
                        )
                    )
                inputs.append(
                    NormalInput(
                        "stage",
                        item.name,
                        stage=item.stage,
                        paths=tuple(upstream[name] for name in item.outputs if name in upstream),
                    )
                )
            elif isinstance(item, PublicArtifactSource):
                inputs.append(
                    NormalInput(
                        "public_artifact",
                        item.name,
                        public_files=tuple(
                            (f.name, f.url, f.sha256, f.max_bytes) for f in item.files
                        ),
                        redirect_hosts=tuple(item.redirect_hosts),
                        cache=item.cache,
                    )
                )
            elif isinstance(item, ArtifactFolderSource):
                inputs.append(
                    NormalInput(
                        "artifact_folder",
                        item.name,
                        campaign_id=item.campaign_id,
                        stage=item.stage,
                        data_class=PRIVATE_DERIVED,
                        files=tuple((f.output, f.path, f.sha256) for f in item.files),
                    )
                )
            elif isinstance(item, ReceiptOutputSource):
                # Structure checks of a submit request see the reference as an artifact
                # input; submit replaces it before anything is stored (ADR 0080) and
                # parse_spec_json refuses a stored spec that still holds one.
                # The all-zero sha256 below is a placeholder that is unreachable for a stored
                # spec: every store path resolves the reference first or refuses, and
                # parse_spec_json guards the stored case.
                inputs.append(
                    NormalInput(
                        "artifact",
                        item.name,
                        campaign_id=item.campaign_id or "",
                        stage=item.stage,
                        output=item.output,
                        sha256="0" * 64,
                    )
                )
            else:
                inputs.append(
                    NormalInput(
                        "artifact",
                        item.name,
                        campaign_id=item.campaign_id,
                        stage=item.stage,
                        output=item.output,
                        sha256=item.sha256,
                        data_class=item.data_class,
                    )
                )
        stages.append(
            NormalStage(
                key=stage.key,
                provider=stage.provider,
                runtime=stage.runtime,
                provider_config=dict(stage.provider_config),
                image=stage.image or "",
                argv=tuple(stage.argv),
                env=None if stage.env is None else dict(stage.env),
                egress=stage.egress,
                max_duration_seconds=stage.max_duration_seconds,
                max_exposure_cents=stage.max_exposure_cents,
                grant_ttl_seconds=stage.grant_ttl_seconds,
                retry=stage.retry,
                inputs=tuple(inputs),
                outputs=tuple(
                    NormalOutput(o.name, o.path, o.kind, o.media_type, o.max_bytes, o.evidence)
                    for o in stage.outputs
                ),
                metrics=tuple(stage.metrics),
                stop_when=tuple(stage.stop_when),
                completion=tuple(stage.completion),
                max_output_bytes=sum(o.max_bytes for o in stage.outputs),
                send_classes=None if stage.send_classes is None else tuple(stage.send_classes),
                gate_evidence=stage.gate_evidence,
                scratch_bytes=stage.scratch_bytes,
                alternates=tuple(
                    NormalCandidate(
                        item.provider,
                        item.runtime,
                        dict(item.provider_config),
                        item.max_exposure_cents,
                    )
                    for item in stage.alternate_providers or ()
                ),
                evaluation=stage.evaluation,
                placement_tags=tuple(stage.placement_tags or ()),
                memory_bytes=stage.memory_bytes,
                expected_duration_seconds=stage.expected_duration_seconds,
                code_input=stage.code_input,
                build=None if stage.build is None else stage.build.model_dump(mode="json"),
                roles=tuple(stage.roles or ()),
                on_stage_failure=stage.on_stage_failure,
                checkpoint_every_seconds=stage.checkpoint_every_seconds,
                gpu_count=stage.gpu_count,
            )
        )
    return NormalSpec(
        2,
        spec.name,
        spec.budget_cap_cents,
        spec.deadline_seconds,
        tuple(spec.forbid_providers),
        tuple(stages),
        None,
        spec.not_before,
        tuple(spec.seals or ()),
        spec.on_stage_failure or STAGE_FAILURE_CONTINUE,
        max_parallel_stages=spec.max_parallel_stages or 1,
        module_id=spec.module_id,
        module_digest=spec.module_digest,
        config_digest=spec.config_digest,
    )


def normalize(spec: CampaignSpec | CampaignSpecV2 | NormalSpec) -> NormalSpec:
    """Pure: either spec version to the in-memory form only the runner reads.

    The normal form is never digested or stored; approval binds the spec as submitted.
    """
    if isinstance(spec, NormalSpec):
        return spec
    if isinstance(spec, CampaignSpec):
        return _normalize_v1(spec)
    return _normalize_v2(spec)


# -- providers -------------------------------------------------------------------------


def stage_provider(provider_id: str) -> Any:
    """The registered provider; raises KeyError for an unknown id."""
    from .campaign_providers import BUILTIN_MODULES, get_provider, load_builtin_providers

    try:
        load_builtin_providers()
    except ModuleNotFoundError as error:
        if error.name not in BUILTIN_MODULES:
            raise
    return get_provider(provider_id)


def _provider(provider_id: str) -> Any:
    try:
        return stage_provider(provider_id)
    except KeyError:
        raise ValueError(f"Unknown compute provider: {provider_id!r}") from None


def topological_order(spec: CampaignSpec | CampaignSpecV2 | NormalSpec) -> list[str]:
    """Kahn's algorithm with ties broken by key; raises ValueError on a cycle."""
    normal = normalize(spec)
    depends = {
        stage.key: {item.stage for item in stage.inputs if item.kind == "stage"}
        for stage in normal.stages
    }
    order: list[str] = []
    ready = sorted(key for key, deps in depends.items() if not deps)
    remaining = {key: set(deps) for key, deps in depends.items() if deps}
    while ready:
        key = ready.pop(0)
        order.append(key)
        for other, deps in list(remaining.items()):
            deps.discard(key)
            if not deps:
                del remaining[other]
                ready.append(other)
        ready.sort()
    if remaining:
        raise ValueError(f"Campaign stages form a cycle: {sorted(remaining)}")
    return order


def stage_classes(
    spec: CampaignSpec | CampaignSpecV2 | NormalSpec,
) -> dict[str, tuple[DataClass, DataClass]]:
    """(input_class, output_class) per stage.

    A stage input is public only when every source is a snapshot the spec declares public;
    a ``public_artifact`` (ADR 0097) is public data fetched on the provider and never changes the
    class; any stage-output or artifact source (outputs are always private_derived, ADR 0039) or
    any private_derived snapshot makes the stage input private_derived. This is the spec's
    own claim; the control plane additionally checks it against the recorded class.
    """
    normal = normalize(spec)
    topological_order(normal)  # raises ValueError on a cycle
    return _declared_classes(normal)


def _declared_classes(normal: NormalSpec) -> dict[str, tuple[DataClass, DataClass]]:
    classes: dict[str, tuple[DataClass, DataClass]] = {}
    for stage in normal.stages:
        restricted = any(
            (item.kind not in ("snapshot", "public_artifact")) or item.data_class == PRIVATE_DERIVED
            for item in stage.inputs
        )
        classes[stage.key] = (PRIVATE_DERIVED if restricted else PUBLIC, OUTPUT_DATA_CLASS)
    return classes


def stage_input_class(spec: CampaignSpec | CampaignSpecV2 | NormalSpec, key: str) -> DataClass:
    """Most restrictive class among a stage's sources."""
    return stage_classes(spec)[key][0]


def stage_output_class(spec: CampaignSpec | CampaignSpecV2 | NormalSpec, key: str) -> DataClass:
    """Outputs never become less restrictive than their inputs."""
    return stage_classes(spec)[key][1]


def custody_inputs(stage: NormalStage) -> tuple[NormalInput, ...]:
    """The inputs the control plane holds and composes; a public_artifact is fetched by the
    provider and is never part of a snapshot (ADR 0097)."""
    return tuple(item for item in stage.inputs if item.kind != "public_artifact")


def needs_composition(stage: NormalStage) -> bool:
    custody = custody_inputs(stage)
    return len(custody) > 1 or any(item.kind != "snapshot" for item in custody)


MAX_PUBLIC_INPUTS_PER_STAGE = 4
MAX_PUBLIC_FILES_PER_STAGE = 32


def build_policy(stage: NormalStage) -> dict[str, Any] | None:
    """What the builder may do for an image-build stage (ADR 0123), or None for any other stage.

    ``hosts`` are the registry the image is pushed to and the registries its pinned base images
    come from, sorted: the only outbound reach the builder gets (through the allowlist proxy)."""
    if stage.build is None:
        return None
    plan = stage.build
    hosts = {registry_host(plan["repository"])}
    hosts.update(image_registry_host(image) for image in plan["base_images"])
    hosts.discard(None)
    return {
        "builder_image": stage.image,
        "context_input": plan["context_input"],
        "dockerfile": plan["dockerfile"],
        "base_images": list(plan["base_images"]),
        "repository": plan["repository"],
        "registry_host": registry_host(plan["repository"]),
        "hosts": sorted(hosts),
        "push": plan["push"],
        "max_transfer_bytes": plan["max_transfer_bytes"],
    }


def public_fetch_policy(stage: NormalStage) -> dict[str, Any] | None:
    """What the provider may fetch for a stage (ADR 0097), or None without a public_artifact.

    ``hosts`` are the pinned and redirect hosts, sorted: the only outbound reach the provider's
    pre-stage fetch gets. ``files`` carry the input name, file name, url, digest and size bound."""
    items = [item for item in stage.inputs if item.kind == "public_artifact"]
    if not items:
        return None
    hosts: set[str] = set()
    files: list[dict[str, Any]] = []
    total = 0
    for item in sorted(items, key=lambda i: i.name):
        hosts.update(item.redirect_hosts)
        for name, url, sha256, max_bytes in item.public_files:
            host = public_fetch_host(url)
            if host is not None:
                hosts.add(host)
            total += max_bytes
            files.append(
                {
                    "input": item.name,
                    "name": name,
                    "url": url,
                    "sha256": sha256,
                    "max_bytes": max_bytes,
                }
            )
    return {
        "hosts": sorted(hosts),
        "files": files,
        "max_bytes_total": total,
        "cache": any(item.cache for item in items),
    }


def stage_execution_spec(
    spec: CampaignSpec | CampaignSpecV2 | NormalSpec, key: str, input_digest: str
) -> dict[str, Any]:
    stage = normalize(spec).stage(key)
    return _provider(stage.provider).execution_spec(stage, input_digest)


def _repeats(values: Iterable[Any]) -> list[int]:
    """The positions of values already seen earlier in the list."""
    seen: set[Any] = set()
    found = []
    for index, value in enumerate(values):
        if value in seen:
            found.append(index)
        seen.add(value)
    return found


def _build_problems(spec: NormalSpec, stage: NormalStage, at: str) -> Iterator[Problem]:
    """ADR 0123: the shape of an image-build stage; every rule here fails closed."""
    label = f"Stage {stage.key}"
    if stage.build is None:
        if stage.runtime == BUILD_RUNTIME:
            yield Problem(
                "build_required",
                f"{at}.build",
                f"{label}: runtime {BUILD_RUNTIME} requires a build section",
            )
        return
    if stage.runtime != BUILD_RUNTIME:
        yield Problem(
            "build_runtime",
            f"{at}.runtime",
            f"{label}: a build stage's runtime is {BUILD_RUNTIME}",
        )
    if list(stage.argv) != list(BUILD_ARGV):
        yield Problem(
            "build_argv",
            f"{at}.argv",
            f"{label}: a build stage's argv is exactly {list(BUILD_ARGV)}",
        )
    if stage.env is not None:
        yield Problem("build_env", f"{at}.env", f"{label}: a build stage declares no env")
    if stage.egress is not None:
        yield Problem(
            "build_egress",
            f"{at}.egress",
            f"{label}: a build stage must not declare egress (the provider derives the narrow "
            "allowlist from the registry hosts of the build)",
        )
    if stage.code_input is not None:
        yield Problem(
            "build_code_input",
            f"{at}.code_input",
            f"{label}: a build stage has no code_input (its context is the build)",
        )
    if stage.alternates or stage.retry.reroute_providers:
        yield Problem(
            "build_alternates",
            f"{at}.alternate_providers" if stage.alternates else f"{at}.retry.reroute_providers",
            f"{label}: a build stage has no alternate_providers or reroute",
        )
    if stage.gate_evidence is not None or stage.evaluation is not None:
        yield Problem(
            "build_scored",
            f"{at}.gate_evidence" if stage.gate_evidence is not None else f"{at}.evaluation",
            f"{label}: a build stage has no gate_evidence or evaluation",
        )
    if len(stage.outputs) != 1 or stage.outputs[0].kind != "log":
        yield Problem(
            "build_outputs",
            f"{at}.outputs",
            f"{label}: a build stage declares exactly one output, of kind log",
        )
    context = stage.build["context_input"]
    named = [item for item in stage.inputs if item.name == context]
    pinned = bool(named) and named[0].kind == "snapshot"
    if not pinned:
        yield Problem(
            "build_context_input",
            f"{at}.build.context_input",
            f"{label}: build context_input {context!r} must name a pinned snapshot input",
        )
    elif named[0].data_class != PUBLIC:
        yield Problem(
            "build_context_private",
            f"{at}.build.context_input",
            f"{label}: the build context must be a public snapshot (it is baked into the pushed "
            "image layers, so private data is never a build context)",
        )
    if len(stage.inputs) != 1:
        yield Problem(
            "build_inputs",
            f"{at}.inputs",
            f"{label}: a build stage has exactly its one context input",
        )
    for other in spec.stages if pinned else ():
        if other.key == stage.key or other.code_input is None:
            continue
        code = next((i for i in other.inputs if i.name == other.code_input), None)
        if (
            code is not None
            and code.kind == "snapshot"
            and code.snapshot_id == named[0].snapshot_id
        ):
            yield Problem(
                "build_context_is_code",
                f"{at}.build.context_input",
                f"{label}: its build context snapshot is stage {other.key}'s code_input; "
                "private code is never baked into a pushed image",
            )


def validate_structure(spec: NormalSpec) -> None:
    """Raise ``SpecProblems`` (a ValueError) with every problem when the DAG is not well formed.

    The order is fixed: stage by stage in spec order, then the rules over the whole spec."""
    _raise_structure(spec, ())


def _raise_structure(spec: NormalSpec, earlier: Iterable[Problem]) -> None:
    """``validate_structure`` with the problems already found on the way to the normal form."""
    found = list(earlier)
    try:
        found.extend(_structure_problems(spec, frozenset(item.path for item in found)))
    except Exception:
        # A check that breaks on a malformed spec must not hide why it is malformed.
        if not found:
            raise
    if found:
        raise SpecProblems(distinct(found))


def _structure_problems(spec: NormalSpec, earlier: frozenset[str]) -> Iterator[Problem]:
    v1 = spec.version == 1
    outputs_field = "output_paths" if v1 else "outputs"
    provider_field = "backend" if v1 else "provider"
    for index in _repeats(stage.key for stage in spec.stages):
        yield Problem(
            "duplicate_stage_key", f"stages[{index}].key", "Campaign stage keys must be unique"
        )
    stages = {stage.key: stage for stage in spec.stages}
    for index, stage in enumerate(spec.stages):
        at = f"stages[{index}]"
        label = f"Stage {stage.key}"
        for position in _repeats(item.name for item in stage.inputs):
            yield Problem(
                "duplicate_input_name",
                f"{at}.inputs[{position}].name",
                f"{label} input names must be unique",
            )
        if len({o.name for o in stage.outputs}) != len(stage.outputs) or len(
            {o.path for o in stage.outputs}
        ) != len(stage.outputs):
            yield Problem(
                "duplicate_output",
                f"{at}.{outputs_field}",
                f"{label} output names and paths must be unique",
            )
        if stage.code_input is not None:
            named = [item for item in stage.inputs if item.name == stage.code_input]
            if not named:
                yield Problem(
                    "unknown_code_input",
                    f"{at}.code_input",
                    f"{label} code_input {stage.code_input!r} names no input of the stage",
                )
            elif named[0].kind != "snapshot":
                yield Problem(
                    "code_input_not_snapshot",
                    f"{at}.code_input",
                    f"{label} code_input {stage.code_input!r} must be a pinned snapshot "
                    f"input, not a {named[0].kind} input (its digest is not known at submit)",
                )
        yield from _build_problems(spec, stage, at)
        public = [item for item in stage.inputs if item.kind == "public_artifact"]
        if public:
            if len(public) > MAX_PUBLIC_INPUTS_PER_STAGE:
                yield Problem(
                    "too_many_public_inputs",
                    f"{at}.inputs",
                    f"{label} declares more than {MAX_PUBLIC_INPUTS_PER_STAGE} "
                    "public_artifact inputs",
                )
            if sum(len(item.public_files) for item in public) > MAX_PUBLIC_FILES_PER_STAGE:
                yield Problem(
                    "too_many_public_files",
                    f"{at}.inputs",
                    f"{label} fetches more than {MAX_PUBLIC_FILES_PER_STAGE} public files in total",
                )
            if stage.egress is not None:
                yield Problem(
                    "egress_with_public_inputs",
                    f"{at}.egress",
                    f"{label}: a stage with public_artifact inputs must not declare "
                    "egress (the provider derives the fetch allowlist from the pinned hosts)",
                )
        for position, item in enumerate(stage.inputs):
            if item.kind != "stage":
                continue
            source = f"{at}.inputs[{position}]"
            if item.stage == stage.key:
                yield Problem(
                    "self_input", f"{source}.stage", f"{label} cannot consume its own outputs"
                )
            elif item.stage not in stages:
                yield Problem(
                    "unknown_stage",
                    f"{source}.stage",
                    f"{label} input {item.name} names unknown stage",
                )
            elif undeclared := set(item.paths) - set(stages[item.stage].output_paths):
                yield Problem(
                    "undeclared_output",
                    f"{source}.paths",
                    f"{label} input {item.name} uses undeclared outputs "
                    f"of {item.stage}: {sorted(undeclared)}",
                )
        metric_names = [metric.name for metric in stage.metrics]
        for position in _repeats(metric_names):
            yield Problem(
                "duplicate_metric",
                f"{at}.metrics[{position}].name",
                f"{label} metric names must be unique",
            )
        for position, metric in enumerate(stage.metrics):
            if metric.path not in stage.output_paths:
                yield Problem(
                    "metric_path_not_output",
                    f"{at}.metrics[{position}].path",
                    f"{label} metric {metric.name} path is not an output",
                )
        if stage.gate_evidence is not None:
            # A retry re-admits the same variant, and one seed binds once per variant and
            # lock (no seed shopping), so a retry could never bind. Refuse the combination.
            if stage.retry.max_attempts > 1:
                yield Problem(
                    "gate_evidence_retry",
                    f"{at}.retry.max_attempts",
                    f"{label} gate_evidence requires retry.max_attempts of 1",
                )
            declared = [m.name for m in stage.gate_evidence.metrics]
            if len(set(declared)) != len(declared) or not set(declared) <= set(metric_names):
                yield Problem(
                    "gate_evidence_metrics",
                    f"{at}.gate_evidence.metrics",
                    f"{label} gate_evidence metrics must be unique stage metrics",
                )
            # A test-window input is bound by its fold's test end (gate-v2 12.1), which only a
            # pinned snapshot of this stage can carry; anything else fails closed.
            snapshots = {item.name for item in stage.inputs if item.kind == "snapshot"}
            for position, name in enumerate(stage.gate_evidence.test_inputs or ()):
                if name not in snapshots:
                    yield Problem(
                        "gate_evidence_test_input",
                        f"{at}.gate_evidence.test_inputs[{position}]",
                        f"{label} gate_evidence test_inputs must name snapshot inputs of the stage",
                    )
        for position, rule in enumerate(stage.stop_when):
            if rule.metric not in metric_names:
                yield Problem(
                    "unknown_metric",
                    f"{at}.stop_when[{position}].metric",
                    f"{label} stop rule names unknown metric",
                )
        for position, check in enumerate(stage.completion):
            for field in ("metric", "other"):
                name = getattr(check, field)
                if name is not None and name not in metric_names:
                    yield Problem(
                        "unknown_metric",
                        f"{at}.completion[{position}].{field}",
                        f"{label} completion check names unknown metric",
                    )
        for position, metric in enumerate(stage.metrics):
            if metric.required is False and metric.name in metric_read_by(stage):
                yield Problem(
                    "optional_metric_is_read",
                    f"{at}.metrics[{position}].required",
                    f"{label} metric {metric.name} is read by a gate, stop rule, "
                    "resource limit or completion check, so it cannot be required: false",
                )
        limits = stage.retry.resource_limit_metrics
        if len(set(limits)) != len(limits) or not set(limits) <= set(metric_names):
            yield Problem(
                "resource_limit_metrics",
                f"{at}.retry.resource_limit_metrics",
                f"{label}: resource_limit_metrics must be distinct metrics of the stage",
            )
        stopping = {rule.metric for rule in stage.stop_when} & set(limits)
        if stopping:
            yield Problem(
                "resource_limit_is_stop_metric",
                f"{at}.retry.resource_limit_metrics",
                f"{label}: resource_limit_metrics must not also be stop_when metrics "
                f"({', '.join(sorted(stopping))}): one meaning per metric (ADR 0067)",
            )
        if stage.evaluation is not None:
            yield from _evaluation_problems(spec, index, stage)
        reroutes = stage.retry.reroute_providers
        if len(set(reroutes)) != len(reroutes) or stage.provider in reroutes:
            yield Problem(
                "duplicate_reroute",
                f"{at}.retry.reroute_providers",
                f"{label}: reroute_providers must be distinct from it",
            )
        banned = set(reroutes) & set(spec.forbid_providers)
        if banned:
            yield Problem(
                "forbidden_provider",
                f"{at}.retry.reroute_providers",
                f"{label}: reroute provider {sorted(banned)[0]} is forbidden",
            )
        # An enabled infrastructure retry or class fallback is another attempt with its own
        # hold, so it counts (billable providers included); with both off this is the formula
        # as it always was.
        worst_hold = stage.max_exposure_cents * stage.retry.worst_case_attempts
        if worst_hold > EXPERIMENT_CEILING_CENTS:
            yield Problem(
                "worst_case_over_ceiling",
                f"{at}.max_exposure_cents",
                f"{label} max_exposure_cents x (max_attempts + infra_retries"
                f"{' + max_class_fallbacks' if stage.retry.max_class_fallbacks else ''}"
                f"{' + startup_retries' if stage.retry.startup_retries else ''}) = "
                f"{worst_hold} "
                f"exceeds the experiment budget ceiling of {EXPERIMENT_CEILING_CENTS} cents",
            )
        if stage.max_exposure_cents > spec.budget_cap_cents:
            yield Problem(
                "hold_over_campaign_cap",
                f"{at}.max_exposure_cents",
                f"{label} hold exceeds the campaign budget cap",
            )
        if stage.provider in spec.forbid_providers:
            yield Problem(
                "forbidden_provider",
                f"{at}.{provider_field}",
                f"{label}: provider {stage.provider} is forbidden",
            )
        if len(set(stage.candidate_ids)) != len(stage.candidate_ids):
            yield Problem(
                "duplicate_candidate",
                f"{at}.alternate_providers",
                f"{label}: provider candidates must be distinct",
            )
        for position, item in enumerate(stage.alternates):
            if item.provider in spec.forbid_providers:
                yield Problem(
                    "forbidden_provider",
                    f"{at}.alternate_providers[{position}].provider",
                    f"{label}: provider {item.provider} is forbidden",
                )
            if (
                item.max_exposure_cents is not None
                and item.max_exposure_cents > stage.max_exposure_cents
            ):
                # The stage's own value is the per-run cap the approver saw (ADR 0060).
                yield Problem(
                    "candidate_over_stage_cap",
                    f"{at}.alternate_providers[{position}].max_exposure_cents",
                    f"{label}: candidate {item.provider} estimate exceeds the "
                    "stage's max_exposure_cents",
                )
    # ADR 0121: a stage's code input is not a data edge, as it is outside the per-stage limit.
    data_edges = sum(len(stage.inputs) - (stage.code_input is not None) for stage in spec.stages)
    if data_edges > spec.max_edges:
        yield Problem(
            "too_many_inputs",
            "stages",
            f"Campaign declares more than {spec.max_edges} stage inputs in total",
        )
    # ADR 0164: no stage reads sealed data, directly or through lineage, without its role.
    yield from seal_problems(spec)
    try:
        topological_order(_resolved_edges(spec, stages))
    except ValueError as error:
        yield Problem("stage_cycle", "stages", str(error))
    classes = _declared_classes(spec)
    for index, stage in enumerate(spec.stages):
        at = f"stages[{index}]"
        label = f"Stage {stage.key}"
        input_class = classes[stage.key][0]
        if stage.egress is not None and input_class == "private_derived":
            yield Problem(
                "egress_with_private_inputs",
                f"{at}.egress",
                f"{label}: private-derived inputs cannot use egress",
            )
        if (
            stage.send_classes is not None
            and input_class == "private_derived"
            and "private_derived" not in stage.send_classes
        ):
            yield Problem(
                "send_classes_exclude_inputs",
                f"{at}.send_classes",
                f"{label}: send_classes excludes private_derived but the stage "
                "has non-public inputs",
            )
        # A v1 stage whose fields do not fit its backend has nothing its provider could judge.
        misshapen = v1 and any(path.startswith(f"{at}.") for path in earlier)
        if _PROVIDER_CHECKS.get() and not misshapen:
            for position, candidate in enumerate(placement_candidates(stage)):
                yield from _provider_problems(candidate, candidate_path(index, position), v1)


def candidate_path(index: int, position: int) -> str:
    """Where a stage's placement candidate is written: the stage itself, then each entry of
    its ``alternate_providers``."""
    at = f"stages[{index}]"
    return at if position == 0 else f"{at}.alternate_providers[{position - 1}]"


def _resolved_edges(spec: NormalSpec, stages: dict[str, NormalStage]) -> NormalSpec:
    """``spec`` without the stage inputs already reported as naming no other stage, so they are
    not reported again as a cycle."""
    return dataclasses.replace(
        spec,
        stages=tuple(
            dataclasses.replace(
                stage,
                inputs=tuple(
                    item
                    for item in stage.inputs
                    if item.kind != "stage" or (item.stage in stages and item.stage != stage.key)
                ),
            )
            for stage in spec.stages
        ),
    )


def _evaluation_problems(spec: NormalSpec, index: int, stage: NormalStage) -> Iterator[Problem]:
    """ADR 0068: the shape of an evaluation stage and its one-time holdout claim."""
    at = f"stages[{index}]"
    label = f"Stage {stage.key}"
    evaluation = stage.evaluation
    assert evaluation is not None
    if not stage.metrics:
        yield Problem(
            "evaluation_without_metrics",
            f"{at}.metrics",
            f"{label}: an evaluation stage must declare the metrics it scores",
        )
    if evaluation.final:
        consumers = sorted(
            other.key
            for other in spec.stages
            if any(item.kind == "stage" and item.stage == stage.key for item in other.inputs)
        )
        if consumers:
            yield Problem(
                "final_evaluation_consumed",
                f"{at}.evaluation.final",
                f"{label}: a final evaluation stage's outputs cannot feed another stage "
                f"({consumers[0]})",
            )
    holdout = evaluation.holdout
    if holdout is None:
        return
    claim = f"{at}.evaluation.holdout"
    if not evaluation.final:
        yield Problem(
            "holdout_not_final",
            f"{at}.evaluation.final",
            f"{label}: only a stage designated final may open a holdout claim",
        )
    source = next((item for item in stage.inputs if item.name == holdout.input), None)
    if source is None or source.kind not in {"snapshot", "artifact"}:
        yield Problem(
            "holdout_input",
            f"{claim}.input",
            f"{label}: holdout input {holdout.input!r} must name a snapshot or artifact input",
        )
    else:
        pinned = source.digest if source.kind == "snapshot" else source.sha256
        if pinned != holdout.partition_digest:
            yield Problem(
                "holdout_digest_mismatch",
                f"{claim}.partition_digest",
                f"{label}: holdout partition_digest does not match its input's digest",
            )
        if source.kind == "snapshot" and source.data_class == PUBLIC:
            yield Problem(
                "holdout_public",
                f"{claim}.input",
                f"{label}: a sealed partition cannot be declared public",
            )
    # One-time means one scorer run: a retry, including an infrastructure retry, would let a
    # scorer that exits on purpose see the partition again (no score shopping).
    if stage.retry.max_attempts != 1 or stage.retry.infra_retries:
        yield Problem(
            "holdout_retry",
            f"{at}.retry",
            f"{label}: a holdout claim requires retry.max_attempts of 1 and no infra_retries",
        )
    if stage.retry.startup_retries:
        # ADR 0270: a startup retry is another attempt; a holdout keeps its single attempt.
        yield Problem(
            "holdout_startup_retry",
            f"{at}.retry.startup_retries",
            f"{label}: a holdout claim allows no startup_retries",
        )
    shared = False
    for position, other in enumerate(spec.stages):
        if other.key == stage.key:
            continue
        for item_position, item in enumerate(other.inputs):
            if holdout.partition_digest in input_digests(item):
                shared = True
                yield Problem(
                    "sealed_partition_shared",
                    f"stages[{position}].inputs[{item_position}]",
                    f"Stage {other.key}: input {item.name!r} is the sealed partition of "
                    f"{stage.key}; only its holdout stage may read it",
                )
    claims = [
        (other.holdout.partition_digest, other.holdout.claim_scope)
        for other in spec.stages
        if other.holdout is not None
    ]
    if not shared and claims.count((holdout.partition_digest, holdout.claim_scope)) > 1:
        yield Problem(
            "duplicate_holdout_claim",
            claim,
            f"{label}: two stages claim the same sealed partition and scope",
        )


def _validate_provider(stage: NormalStage) -> None:
    """Raise ValueError when the stage's provider cannot run it as written."""
    problems = list(_provider_problems(stage, "stage", False))
    if problems:
        raise SpecProblems(problems)


def _provider_problems(stage: NormalStage, at: str, v1: bool) -> Iterator[Problem]:
    label = f"Stage {stage.key}"
    provider_path = f"{at}.{'backend' if v1 else 'provider'}"
    config_path = f"{at}.{'salad' if v1 else 'provider_config'}"
    try:
        provider = _provider(stage.provider)
    except ValueError as error:
        yield Problem("unknown_provider", provider_path, str(error))
        return
    descriptor = provider.descriptor
    fits = True
    if stage.runtime not in descriptor.runtimes:
        fits = False
        yield Problem(
            "runtime_unsupported",
            f"{at}.runtime",
            f"{label}: provider {stage.provider} has no runtime {stage.runtime}",
        )
    if is_adapter_request(stage.provider_config):
        # ADR 0076: a request, expanded by submit before anything is digested or stored. A
        # request that is still here when a stage is run is refused by the full model.
        try:
            SaladAdapterRequest.model_validate(stage.provider_config)
        except ValidationError:
            yield Problem(
                "invalid_provider_config", config_path, f"{label}: invalid salad adapter request"
            )
        if stage.provider != SALAD_PROVIDER or stage.runtime != SALAD_RUNTIME:
            yield Problem(
                "adapter_provider",
                config_path,
                f"{label}: only a salad candidate takes the stage adapter",
            )
        return
    model = provider.config_model
    if model is None:
        if stage.provider_config:
            fits = False
            yield Problem(
                "invalid_provider_config",
                config_path,
                f"{label}: provider {stage.provider} takes no provider_config",
            )
    else:
        try:
            model.model_validate(stage.provider_config)
        except ValidationError as error:
            fits = False
            for item in error.errors():
                parts = [p if isinstance(p, int) else safe_key(p) for p in item.get("loc", ())]
                where = ".".join(str(part) for part in parts)
                yield Problem(
                    "invalid_provider_config",
                    config_path
                    + "".join(f"[{p}]" if isinstance(p, int) else f".{p}" for p in parts),
                    f"{label}: invalid provider_config {where}: {str(item.get('msg', ''))[:200]}",
                )
    limits = descriptor.output_limits
    outputs_path = f"{at.split('.')[0]}.{'output_paths' if v1 else 'outputs'}"
    if len(stage.outputs) > limits.max_files:
        yield Problem(
            "too_many_outputs",
            outputs_path,
            f"{label}: provider {stage.provider} allows {limits.max_files} outputs",
        )
    if stage.max_output_bytes > limits.max_total_bytes:
        yield Problem(
            "outputs_too_large",
            outputs_path,
            f"{label}: outputs exceed the provider's {limits.max_total_bytes} bytes",
        )
    if any(item.max_bytes > limits.max_file_bytes for item in stage.outputs):
        yield Problem(
            "output_too_large",
            outputs_path,
            f"{label}: an output exceeds the provider's per-file limit",
        )
    if any(item.evidence is not None for item in stage.outputs) and (
        "ingest_evidence_rows" not in descriptor.delegable_steps
    ):
        # Fail closed at submission and approval: a provider that cannot take the ingest step
        # would otherwise run a stage whose rows could never reach a gate (ADR 0052).
        yield Problem(
            "evidence_rows_unsupported",
            outputs_path,
            f"{label}: provider {stage.provider} cannot deliver evidence_rows outputs",
        )
    if not fits:
        return  # the provider's own rules read the runtime and config refused above
    try:
        provider.validate_stage(stage)
        provider.execution_spec(stage, "0" * 64)
    except ValueError as error:
        yield Problem("provider_refused_stage", at, str(error))


def spec_digest(spec: CampaignSpec | CampaignSpecV2) -> str:
    """Digest of the spec exactly as submitted (v1 digests are unchanged)."""
    return canonical_digest(spec.model_dump(mode="json"))


# API request bodies


class SubmitCampaign(_Strict):
    spec: SubmittedCampaignSpec
    # ADR 0080: chain names for ``receipt_output`` references (name -> earlier campaign id).
    predecessors: dict[Key, Identifier] = Field(default_factory=dict, max_length=16)

    @model_serializer(mode="wrap")
    def _omit_empty_predecessors(self, handler):
        # Absent when empty, so a request digest from before ADR 0080 is unchanged.
        value = handler(self)
        if not self.predecessors:
            value.pop("predecessors", None)
        return value


class ProfilePlanPreapproval(_Strict):
    """ADR 0151: the plan-review digest a human binds for one alternate profile of a stage.

    Only the plan review depends on the profile (its compute window); the source assessment
    and source-use digests of the entry cover every profile it names."""

    profile: Key
    plan_digest: Sha256Digest


class StagePreapproval(_Strict):
    """Opt-in Salad review pre-approval for one stage (ADR 0044); approve body only."""

    stage_key: Annotated[str, StringConstraints(min_length=1, max_length=200)]
    # The Salad candidate this covers when it is not the stage's own provider: one of the
    # stage's ``alternate_providers`` (ADR 0066). Absent keeps every earlier body's digest.
    provider: ProviderId | None = None
    source_assessment_digest: Sha256Digest
    plan_digest: Sha256Digest
    source_use_digest: Sha256Digest
    max_attempt_cents: Annotated[int, Field(strict=True, ge=1, le=5000)]
    max_total_cents: Annotated[int, Field(strict=True, ge=1, le=5000)]
    expires_at: Annotated[str, StringConstraints(min_length=1, max_length=40)] | None = None
    # ADR 0151: the plan digest of each alternate profile of the covered candidate, one entry
    # per profile it lists (``plan_digest`` is the candidate's own profile). Required, complete,
    # when that candidate lists alternate profiles; absent keeps every earlier body's digest.
    alternate_profiles: (
        Annotated[
            list[ProfilePlanPreapproval], Field(min_length=1, max_length=MAX_ALTERNATE_PROFILES)
        ]
        | None
    ) = None

    @model_validator(mode="after")
    def _distinct_profiles(self):
        names = [item.profile for item in self.alternate_profiles or ()]
        if len(set(names)) != len(names):
            raise ValueError("alternate_profiles must name each profile once")
        return self


class ApproveCampaign(_Strict):
    expected_revision: Annotated[int, Field(strict=True, ge=1)]
    expected_spec_digest: Sha256Digest
    preapprovals: Annotated[list[StagePreapproval], Field(max_length=64)] = Field(
        default_factory=list
    )
    # Conditional unlock (ADR 0045): checked in the admission transaction, fail closed.
    unlock: UnlockList | None = None
    # ADR 0150 amendment (2026-11-25): the approving owner names one of their own active
    # owner-signed delegations (ADR 0122) carrying a review rule, so the per-run Salad reviews
    # of this approval are resolved by the platform under it instead of waiting for a person.
    # Absent keeps every earlier approve digest; never combined with ``preapprovals``.
    review_delegation_id: Identifier | None = None
    # ADR 0302: a forward approval naming neither a review delegation nor pre-approvals is
    # refused while the approver holds a covering one, unless this states a deliberate manual
    # review. False is omitted from the recorded payload, so earlier digests are unchanged.
    no_review_delegation: StrictBool = False


def approve_payload(body: ApproveCampaign) -> dict[str, Any]:
    """The recorded approve payload: unset optional parts are omitted, so an approval that
    uses neither pre-approvals (ADR 0044) nor an unlock (ADR 0045) keeps its old digest."""
    payload = body.model_dump(mode="json", exclude_none=True)
    if not payload.get("preapprovals"):
        payload.pop("preapprovals", None)
    if not payload.get("no_review_delegation"):
        payload.pop("no_review_delegation", None)
    return payload


class CancelCampaign(_Strict):
    expected_revision: Annotated[int, Field(strict=True, ge=1)]
    reason: Annotated[str, StringConstraints(min_length=1, max_length=1000)]


CAMPAIGN_STATUSES = (
    "submitted",
    "running",
    "paused_delegation_lapsed",
    "stopping",
    "cancel_requested",
    "blocked",
    "succeeded",
    "stopped",
    "failed",
    "cancelled",
)
TERMINAL_CAMPAIGN = frozenset({"succeeded", "stopped", "failed", "cancelled"})
STAGE_STATUSES = (
    "pending",
    "preparing",
    "running",
    "succeeded",
    "failed",
    "refused_budget",
    "blocked_unknown",
    "cancelled",
    "skipped",
)
ATTEMPT_STATUSES = (
    "reserved",
    "granted",
    "admitted",
    "running",
    "exited",
    "collected",
    "resolved",
    "measured",
    "reconciled",
    "succeeded",
    "failed_transient",
    "failed_permanent",
    "unknown",
    "refused_budget",
    "cancelled",
)
# Where a failure came from; ``unknown`` is said, never guessed (``campaign_failure_origin``).
FailureOrigin = Literal["infrastructure", "workload", "spec", "platform_bookkeeping", "unknown"]
FAILURE_ORIGINS: tuple[FailureOrigin, ...] = get_args(FailureOrigin)
# What the ``salad_not_passed`` catch-all was split into. The old name stays valid for attempts
# recorded before the split; nothing emits it. None starts with ``infra_``: these end the attempt
# permanently and spend no infrastructure retry.
SALAD_NOT_PASSED_SPLIT = (
    "salad_workload_exit_nonzero",
    "salad_workload_killed",
    "salad_workload_failed",
    "salad_run_timeout",
    "salad_runtime_failed",
    "salad_cost_cap_reached",
    "salad_total_cap_reached",
    "salad_allocation_changed",
    "salad_safety_stopped",
    "salad_start_failed",
    "salad_launch_failed",
    "salad_create_rejected",
    "salad_control_cancelled",
    "salad_stop_cause_unrecorded",
)
SALAD_NOT_PASSED_CLASSES = frozenset({"salad_not_passed", *SALAD_NOT_PASSED_SPLIT})
# The same for ``step_refused``.
STEP_REFUSED_SPLIT = (
    "step_refused_conflict",
    "step_refused_forbidden",
    "step_refused_data_policy",
    "step_refused_holdout",
    "step_refused_concurrency",
    "step_refused_spec_invalid",
    "step_refused_image_policy",
    "step_refused_input_unavailable",
    "step_refused_input_unsupported",
    "step_refused_output_missing",
    "step_refused_input_changed",
    "step_refused_record_missing",
    "step_refused_capability",
    "step_refused_release_unavailable",
    "step_refused_operator_config",
    "step_refused_lease_fenced",
    "step_refused_service_unavailable",
    "step_refused_request_invalid",
    "step_refused_intent_mismatch",
    "step_refused_settlement",
    "step_refused_unclassified",
)
STEP_REFUSED_CLASSES = frozenset({"step_refused", *STEP_REFUSED_SPLIT})
FAILURE_CLASSES = (
    "t1_grant_expired_unleased",
    "t2_declared_exit_code",
    "undeclared_exit_code",
    "salad_not_passed",
    "route_deadline_reached",
    "observed_unknown",
    "quarantine_failed",
    "missing_receipt",
    "missing_manifest",
    "step_refused",
    "budget_refused",
    "exposure_unknown",
    "t1_salad_unclaimed",
    "infra_salad_create_not_sent",
    "infra_container_killed",
    "infra_resource_limit",
    "infra_allocation_timeout",
    "infra_salad_reallocated",
    "infra_salad_provisioning_overrun",
    "infra_salad_start_silent",
    "infra_salad_guardian_unavailable",
    "infra_salad_provider_read_unavailable",
    "infra_salad_safety_stop",
    "infra_salad_reconciled_no_output",
    "infra_reconciled_retryable",
    "infra_salad_executor_lost",
    "infra_salad_provider_read_failed",
    "infra_salad_guardian_late",
    # ADR 0315: a reported input/custody failure with the guardian's own custody-side trouble.
    "infra_salad_custody_unavailable",
    "infra_salad_custody_unexplained",
    "infra_salad_never_allocated",
    # ADR 0300: an exit 1 before any custody work, on the guardian's own record.
    "infra_salad_exit_before_custody",
    # ADR 0303: the guardian's record shows nothing ran after the claim (startup pool).
    "infra_salad_startup_no_work",
    # ADR 0278: a not-passed Salad run whose exact group the provider confirmed stopped, with
    # no output kept, in a stage that opted in (``retry.retry_salad_stopped_no_output``).
    "infra_salad_stopped_no_output",
    "start_failure_suspected",
    "salad_container_exited_nonzero",
    "provider_reallocated_before_custody",
    "salad_interrupted",
    "not_started",
    "exit_confirmed_unresolved",
    "exited_without_report",
    "cancelled",
    "holdout_already_claimed",
    "sealed_partition",
    "public_fetch_unreported",
    "egress_violation",
    # ADR 0239: the run exited cleanly but a required metric is missing, not finite or out of
    # declared range, or the stage's completion predicate does not hold. A stage failure.
    "metrics_incomplete",
    # ADR 0060 addendum: never started on its candidate, settled at zero; the stage moved on.
    "prestart_no_spend",
    # The provider reported a failure class this control does not know.
    "observed_class_unrecognized",
    *SALAD_NOT_PASSED_SPLIT,
    *STEP_REFUSED_SPLIT,
)
# ADR 0097: a worker-grant attempt whose stage declares public_artifact pins exited without a
# fetch report recorded before its run receipt; it fails closed instead of succeeding with
# every file ``declared_only``.
PUBLIC_FETCH_UNREPORTED = "public_fetch_unreported"

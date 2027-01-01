"""Control API for attempt programs, enrollments, attempts, budgets and scores (ADR 0341).

Paths are under ``/attempt-programs`` so they stay distinct from ``/experiments``
(experiment definitions; list filters use ``?type=`` in the unified naming).
Spending a reserved test and approving an enrollment are owner-only. Agents may
read and propose through the matching MCP tools (``experiments:read`` /
``experiments:propose``).

reads take ``as_of_cursor`` and answer with ``cursor`` (``research_read_cursor``);
scoring is split into a deterministic, read-class ``POST .../scores/compute`` and the
propose-level record ``POST .../scores``, which recomputes and, given
``expected_result_digest``, refuses a different result with ``score_result_changed``.
A gate compute changes no research state but appends one compute record (ADR 0344), listed
by ``GET .../score-computes``; a diagnostic compute writes nothing.
"""

from __future__ import annotations

from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends, Query, Request
from fastapi.responses import JSONResponse
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    StringConstraints,
    model_serializer,
    model_validator,
)

from .attempt_ledger import AttemptLedgerRefused
from .attempt_ledger_commands import AttemptLedgerStore
from .execution_api import Key, result
from .external_agent_api import Actor
from .research_api_errors import CodedErrorRoute, RefusalOut
from .research_read_cursor import (
    CURSOR_MOVED,
    CURSOR_UNSTABLE,
    LEDGER_DOMAIN,
    AsOfCursor,
    domain_revision,
    pinned_read,
)
from .route_access import declare_routes
from .score_terms import MAX_COST_BUCKETS, MAX_CRITERIA, TRIAL_COUNT

router = APIRouter(route_class=CodedErrorRoute)
ProgramId = Annotated[str, StringConstraints(pattern=r"^rprog_[0-9a-f]{32}$")]
EntryId = Annotated[str, StringConstraints(pattern=r"^rattempt_[0-9a-f]{32}$")]
ProposalId = Annotated[str, StringConstraints(pattern=r"^renroll_[0-9a-f]{32}$")]
ScoreId = Annotated[str, StringConstraints(pattern=r"^rscore_[0-9a-f]{32}$")]
ExperimentId = Annotated[str, StringConstraints(pattern=r"^rexp_[0-9a-f]{32}$")]
Reason = Annotated[str, StringConstraints(min_length=1, max_length=2000)]


SliceLabel = Annotated[str, StringConstraints(pattern=r"^[a-z][a-z0-9_]{0,63}$")]
Alpha = Annotated[float, Field(gt=0, lt=1, allow_inf_nan=False)]


class BudgetSlice(BaseModel):
    """One labelled slice of a program's error budget."""

    model_config = ConfigDict(extra="forbid")

    label: SliceLabel
    alpha: Alpha


class CreateProgram(BaseModel):
    """Without ``slices`` the program has the frozen front-loaded 10% / six-test budget. With
    them it has exactly those labelled slices of ``total_alpha`` (0.10 when omitted), each
    spent by its label; what they leave of ``total_alpha`` can never be spent."""

    model_config = ConfigDict(extra="forbid")

    name: Annotated[str, StringConstraints(min_length=1, max_length=200)]
    module_id: Annotated[str, StringConstraints(min_length=1, max_length=200)] | None = None
    family: Annotated[str, StringConstraints(min_length=1, max_length=200)] | None = None
    total_alpha: Alpha | None = None
    slices: Annotated[list[BudgetSlice], Field(min_length=1, max_length=32)] | None = None


class EnrollExperiment(BaseModel):
    model_config = ConfigDict(extra="forbid")

    experiment_id: ExperimentId


class ProposeEnrollment(BaseModel):
    model_config = ConfigDict(extra="forbid")

    experiment_id: ExperimentId
    reason: Reason | None = None


class DecideEnrollment(BaseModel):
    model_config = ConfigDict(extra="forbid")

    decision: Literal["approved", "rejected"]


class SpendTest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    experiment_id: ExperimentId | None = None
    campaign_id: Annotated[str, StringConstraints(min_length=1, max_length=200)] | None = None
    # The slice to spend; required for a program with labelled slices, refused for any other.
    slice_label: SliceLabel | None = None
    reason: Reason | None = None


class ExcludeAttempt(BaseModel):
    model_config = ConfigDict(extra="forbid")

    reason: Reason
    entry_id: EntryId | None = None
    version_id: Annotated[str, StringConstraints(pattern=r"^rexver_[0-9a-f]{32}$")] | None = None


class RecordAttempt(BaseModel):
    model_config = ConfigDict(extra="forbid")

    kind: Literal["diagnostic", "attempt", "receipt_note"]
    experiment_id: ExperimentId | None = None
    campaign_id: Annotated[str, StringConstraints(min_length=1, max_length=200)] | None = None
    reason: Reason | None = None
    payload: dict[str, Any] | None = None


class PeriodReturnBody(BaseModel):
    """One period's returns. ``reference_return`` and ``reference_scale`` are the reference leg
    of a reference-adjusted series (the locked plan's ``scoring.series``); omit both for an
    absolute series."""

    model_config = ConfigDict(extra="forbid")

    period: Annotated[str, StringConstraints(min_length=1, max_length=64)]
    gross_return: float
    turnover: Annotated[float, Field(ge=0)]
    reference_return: Annotated[float, Field(allow_inf_nan=False)] | None = None
    reference_scale: Annotated[float, Field(allow_inf_nan=False, ge=-100, le=100)] | None = None


# Every series a plan can read: two per criterion (a loss test's pair), the buys and sells of
# the cost contract and of each of its buckets, and the capacity term's participation.
MAX_EVIDENCE_SERIES = 2 * MAX_CRITERIA + 2 + 2 * MAX_COST_BUCKETS + 1
SeriesName = Annotated[str, StringConstraints(pattern=r"^[a-z][a-z0-9_]{0,63}$")]


class SeriesValueBody(BaseModel):
    """One period's value of a named evidence series (a plan criterion's statistic)."""

    model_config = ConfigDict(extra="forbid")

    period: Annotated[str, StringConstraints(min_length=1, max_length=64)]
    value: Annotated[float, Field(allow_inf_nan=False)]


Sha256Hex = Annotated[str, StringConstraints(pattern=r"^[0-9a-f]{64}$")]
DeclarationText = Annotated[str, StringConstraints(min_length=1, max_length=200)]


class DeclarationBody(BaseModel):
    """A gate stage's declaration file, as written (``score_terms.declaration_bytes``): its
    ``declaration_digest`` must be an output of that stage's final succeeded attempt.

    A ``trial_count`` declaration carries ``configurations_tried`` and
    ``configurations_digest``; every other kind carries the row counts and
    ``excluded_digest``."""

    model_config = ConfigDict(extra="forbid")

    version: DeclarationText
    kind: DeclarationText
    name: DeclarationText
    rule_id: DeclarationText
    stage_key: DeclarationText
    candidate_rows: Annotated[int, Field(strict=True, ge=0)] | None = None
    excluded_rows: Annotated[int, Field(strict=True, ge=0)] | None = None
    excluded_digest: Sha256Hex | None = None
    basis_digest: Sha256Hex | None = None
    configurations_tried: Annotated[int, Field(strict=True, ge=1)] | None = None
    configurations_digest: Sha256Hex | None = None

    @model_validator(mode="after")
    def _keys_of_its_kind(self) -> DeclarationBody:
        rows = (self.candidate_rows, self.excluded_rows, self.excluded_digest)
        trials = (self.configurations_tried, self.configurations_digest)
        if self.kind == TRIAL_COUNT:
            needed, other = trials, (*rows, self.basis_digest)
        else:
            needed, other = rows, trials
        if any(value is None for value in needed) or any(value is not None for value in other):
            raise ValueError("a declaration carries exactly the fields of its kind")
        return self


class ComputeScore(BaseModel):
    """Inputs of a score (compute; the record takes the same plus a digest).

    A ``gate`` score (the default role) names its ``campaign_id`` and takes cost, kill threshold,
    evidence class, annualisation and the bootstrap's ``n_resamples`` and ``seed`` from the locked
    plan: omit them, or repeat them exactly. A ``diagnostic`` score may choose them
    (``bps_per_turn`` is then required; the bootstrap defaults to 1000 resamples, seed 0) and is
    never gate evidence. Which series a gate score scores is the plan's ``scoring.series``, not
    the request's: every period carries both reference fields, or none does.

    ``evidence_series`` maps each series the locked plan reads to its per-period values (the
    periods of the returns, in order): the ``scoring.criteria`` names and any ``loss_b``, the
    ``scoring.cost`` legs, their ``<leg>__<bucket id>`` split when the plan declares a stress, and
    ``max_participation`` for ``scoring.capacity``. The criterion's level, block length,
    threshold and the bootstrap's resamples and seed are the plan's; the request carries only the
    values, which must be an output of the attempt that produced the returns.

    The cost contract, stress, capacity, deflated-Sharpe bar, trial floor and concentration rule
    are the locked plan's alone; a request has no field for them. A criterion that names an
    ``alpha_slice`` is tested at the alpha this program spent on that slice for this campaign.

    ``declarations`` (``trial_count`` ones raise *N* by the configurations they add) carries one
    declaration file per (plan ``scoring.declarations`` entry,
    gate stage of the campaign); each must be an output of its own stage's final succeeded
    attempt and match the plan's kind, rule and pinned basis.

    A ``diagnostic`` may carry a ``label`` (never ``"gate"``) and choose its ``series``
    (``absolute`` by default). It never carries a binding; its stored result records
    ``diagnostic: {label, planned, source_bound}`` when it has a label or a campaign, plus
    ``source_stage`` and ``source_output`` (where the returns are bound, else null) when the
    locked plan declares ``scoring.prerequisites`` (ADR 0344). A label the
    campaign's locked plan declares under ``scoring.diagnostics`` is a planned diagnostic: its
    cost and series are the plan diagnostic's and its other terms the plan's (omit them, or repeat
    them exactly), and ``bps_per_turn`` may then be omitted. Any other label is ad hoc.

    Nothing scores under an unscored plan (``scoring.unscored``): a gate or diagnostic score of a
    run whose receipt binds one, of any run while the module's current plan is one, or a
    campaign-less diagnostic in such a module's program, is ``score_plan_unscored`` (409).

    Returns that are an output of a plan-sealed holdout stage take no score of any role, with or
    without ``campaign_id``: ``score_source_is_holdout`` (409, ADR 0343)."""

    model_config = ConfigDict(extra="forbid")

    periods: Annotated[list[PeriodReturnBody], Field(min_length=3, max_length=10000)]
    evidence_class: Literal["live", "replay", "revised"] | None = None
    bps_per_turn: Annotated[float, Field(ge=0)] | None = None
    role: Literal["gate", "diagnostic"] = "gate"
    campaign_id: Annotated[str, StringConstraints(min_length=1, max_length=200)] | None = None
    n_resamples: Annotated[int, Field(strict=True, ge=20, le=5000)] | None = None
    seed: Annotated[int, Field(strict=True, ge=0)] | None = None
    kill_threshold: float | None = None
    periods_per_year: Annotated[int, Field(strict=True, ge=1, le=100000)] | None = None
    evidence_series: (
        Annotated[
            dict[
                SeriesName,
                Annotated[list[SeriesValueBody], Field(min_length=3, max_length=10000)],
            ],
            Field(min_length=1, max_length=MAX_EVIDENCE_SERIES),
        ]
        | None
    ) = None
    declarations: Annotated[list[DeclarationBody], Field(min_length=1, max_length=256)] | None = (
        None
    )
    label: SeriesName | None = None
    series: Literal["absolute", "reference_adjusted", "reference_unit_scale"] | None = None

    @model_validator(mode="after")
    def _gate_names_its_campaign(self) -> ComputeScore:
        if self.role == "gate" and self.campaign_id is None:
            raise ValueError("a gate score needs a campaign_id")
        if self.role == "gate" and self.label is not None:
            raise ValueError("only a diagnostic score carries a label")
        if self.label == "gate":
            raise ValueError("a diagnostic label may not be 'gate'")
        if self.role == "gate" and self.series is not None:
            raise ValueError("a gate score scores the locked plan's series; omit series")
        if (
            self.role == "diagnostic"
            and self.bps_per_turn is None
            and (self.label is None or self.campaign_id is None)
        ):
            # A labelled diagnostic of a campaign may take its cost from the locked plan; the
            # command refuses it when the plan declares no such label.
            raise ValueError("a diagnostic score needs bps_per_turn, or a label and campaign_id")
        carried = {
            (row.reference_return is not None, row.reference_scale is not None)
            for row in self.periods
        }
        if carried - {(True, True)} and carried - {(False, False)}:
            raise ValueError(
                "every period carries both reference_return and reference_scale, or none does"
            )
        return self


class ProposeScore(ComputeScore):
    """Record a score. ``expected_result_digest`` is a compute's ``result_digest``: the record
    recomputes and refuses a different result (``score_result_changed``)."""

    expected_result_digest: Annotated[str, StringConstraints(pattern=r"^[a-f0-9]{64}$")] | None = (
        None
    )


# -- response models (every route declares its output for agent-loop tools) ---------


class _Out(BaseModel):
    # Responses keep fields added later; the declared fields are the contract.
    model_config = ConfigDict(extra="allow")


class _LabelledOut(_Out):
    # Present only for a program with labelled slices, in the order of ``slices``.
    slice_labels: list[str] | None = None
    # The part of ``total_alpha`` no slice holds; it can never be spent.
    unallocated_alpha: float | None = None

    @model_serializer(mode="wrap")
    def _omit_unlabelled(self, handler):
        dumped = handler(self)
        for key in ("slice_labels", "unallocated_alpha"):
            if dumped.get(key) is None:
                dumped.pop(key, None)
        return dumped


class BudgetOut(_LabelledOut):
    total_alpha: float
    max_tests: int
    scheme: str
    slices: list[float]
    spent_index: list[int]
    spent_alpha: float
    remaining_alpha: float
    remaining_tests: int
    n_trials: int


class BudgetReadOut(BudgetOut):
    cursor: str


class ProgramOut(_LabelledOut):
    id: str
    org_id: str
    name: str
    total_alpha: float
    max_tests: int
    scheme: str
    slices: list[float]
    created_at: str
    created_by: str
    module_id: str | None
    family: str | None
    enrolled_experiment_ids: list[str]
    family_program_ids: list[str]
    budget: BudgetOut


class ProgramListOut(_Out):
    programs: list[ProgramOut]
    cursor: str


class AttemptEntryOut(_Out):
    """One hash-chained ledger entry (``entry_hash`` covers every other field)."""

    id: str
    program_id: str
    seq: int
    kind: str
    counts_toward_n: bool
    experiment_id: str | None
    content_digest: str | None
    campaign_id: str | None
    receipt_digest: str | None
    test_index: int | None
    slice_spent: float | None
    reason: str | None
    payload: dict[str, Any]
    prev_hash: str
    entry_hash: str
    created_at: str
    created_by: str


class AttemptEntryListOut(_Out):
    attempts: list[AttemptEntryOut]
    cursor: str


class EnrollmentProposalOut(_Out):
    id: str
    program_id: str
    experiment_id: str
    status: Literal["proposed", "approved", "rejected"]
    reason: str | None
    created_at: str
    created_by: str
    decided_at: str | None
    decided_by: str | None


class EnrollmentProposalListOut(_Out):
    proposals: list[EnrollmentProposalOut]
    cursor: str


class ScoreBindingOut(_Out):
    """The locked plan a gate score was bound to (R-7)."""

    # Both null, with ``plan_ref_withheld`` true, for a caller who is not the instance owner when
    # the plan is private (it carries a module extension). ``result_digest`` covers the stored
    # binding, so it cannot be recomputed from a withheld one.
    plan_digest: str | None
    experiment_id: str | None
    plan_ref_withheld: bool | None = None
    # ``{series name: series digest}``; present only when the plan reads evidence series.
    evidence: dict[str, str] | None = None
    # ``{slice label: {alpha, entry_id}}``: the spends a slice criterion was tested at; present
    # only when the plan declares one.
    slices: dict[str, dict[str, Any]] | None = None
    # ``[{name, stage_key, digest, rule_id, candidate_rows, excluded_rows}]`` (a ``trial_count``
    # has ``configurations_tried`` and ``configurations_digest`` instead of the rows); present
    # only when the plan declares stage declarations.
    declarations: list[dict[str, Any]] | None = None
    # The scored stage; present only when the plan names it (``scoring.gate_stage``).
    stage_key: str | None = None
    # ``[{lock_id, membership_digest}]`` in listed order; present only when the scored stage
    # names a lock set (``split_lock_ids``).
    split_locks: list[dict[str, str]] | None = None
    # ``[{label, score_id, result_digest, stage_key, output}]``: the stored diagnostics that
    # met the plan's ``scoring.prerequisites``; present only when the plan declares them.
    prerequisites: list[dict[str, Any]] | None = None

    @model_serializer(mode="wrap")
    def _omit_absent(self, handler):
        # The response shows the stored binding: a key it does not hold stays absent.
        dumped = handler(self)
        for key in (
            "plan_ref_withheld",
            "evidence",
            "slices",
            "declarations",
            "stage_key",
            "split_locks",
            "prerequisites",
        ):
            if dumped.get(key) is None:
                dumped.pop(key, None)
        return dumped


class ScoreOut(_Out):
    """A recorded score. ``result`` is the scoring harness report (``scoring_harness``);
    ``result_digest`` is what a compute of the same inputs at the same N names."""

    id: str
    program_id: str
    seq: int
    evidence_class: str
    role: str
    campaign_id: str | None
    receipt_digest: str | None
    n_trials: int
    input_digest: str
    result: dict[str, Any]
    binding: ScoreBindingOut | None = None
    result_digest: str
    # This gate score's ordinal among gate scores under its plan digest, fixed when it was
    # recorded (null for a diagnostic), and whether an earlier one exists. Not in
    # ``result_digest``: a rerun of unchanged inputs names the same digest.
    plan_ordinal: int | None = None
    plan_not_first: bool = False
    # Computed (not refused) gate computes under its plan digest, in any program, recorded
    # before this score (ADR 0344); fixed when it was recorded. Null for a diagnostic and for
    # a score recorded before the compute record existed. Not in ``result_digest``.
    plan_computes_before: int | None = None
    created_at: str
    created_by: str


class ScoreListOut(_Out):
    scores: list[ScoreOut]
    cursor: str


class ScoreComputeOut(_Out):
    """A computed score, not recorded as a score: deterministic for the same inputs and ledger
    state. A gate compute is recorded as a compute (ADR 0344): ``compute_id`` names that row
    and ``plan_compute_ordinal`` is its position among computed gate results under the plan
    digest in any program. Both are null for a diagnostic, and neither is in
    ``result_digest``."""

    program_id: str
    evidence_class: str
    role: str
    campaign_id: str | None
    receipt_digest: str | None
    n_trials: int
    input_digest: str
    result: dict[str, Any]
    binding: ScoreBindingOut | None = None
    result_digest: str
    compute_id: str | None = None
    plan_compute_ordinal: int | None = None


class ScoreComputeRecordOut(_Out):
    """One recorded gate compute (ADR 0344). It never holds the result or the periods. A
    refused compute has ``outcome: refused``, its ``refusal_code``, no ``result_digest`` and
    no ordinal; its ``input_digest`` is the digest of the submitted request."""

    id: str
    program_id: str
    campaign_id: str
    # Null, with ``plan_ref_withheld`` true, as in ``ScoreBindingOut``.
    plan_digest: str | None
    plan_ref_withheld: bool | None = None
    input_digest: str
    result_digest: str | None
    outcome: Literal["computed", "refused"]
    refusal_code: str | None
    n_trials: int
    plan_compute_ordinal: int | None
    created_at: str
    created_by: str

    @model_serializer(mode="wrap")
    def _omit_absent(self, handler):
        dumped = handler(self)
        if dumped.get("plan_ref_withheld") is None:
            dumped.pop("plan_ref_withheld", None)
        return dumped


class ScoreComputeRecordListOut(_Out):
    computes: list[ScoreComputeRecordOut]
    note: str
    cursor: str


class ProgramReadOut(ProgramOut):
    cursor: str


class AttemptEntryReadOut(AttemptEntryOut):
    cursor: str


class EnrollmentProposalReadOut(EnrollmentProposalOut):
    cursor: str


class ScoreReadOut(ScoreOut):
    cursor: str


# Stable refusal codes (``code`` in the body, ``research_api_errors``).
LEDGER_CONFLICT_CODES: dict[str, str] = {
    "budget_exhausted": "every reserved ErrorBudget slice is spent",
    "slice_already_spent": "the slice was already spent",
    "slice_label_required": "the program has labelled slices; name the one to spend",
    "slice_unknown": "the program has no slice with that label",
    "error_budget_invalid": "the labelled slices or total_alpha are not a valid budget",
    "budget_differs_from_plan": (
        "the program's total_alpha and slices are not the locked plan's error_budget_allocation"
    ),
    "program_not_found": "no such program",
    "experiment_not_enrolled": "the experiment is not enrolled in the program",
    "already_enrolled": "the experiment is already enrolled",
    "enrollment_already_pending": "an enrollment proposal for it is already pending",
    "enrollment_not_pending": "the enrollment proposal was already decided",
    "receipt_missing": "the campaign has no verified receipt",
    "ledger_chain_broken": "the program's hash chain does not verify",
    "exclusion_not_found": "the entry or version to exclude is not on this program family",
    "already_excluded": "it is already excluded",
    "reason_required": "a reason is required",
    "score_result_changed": (
        "the score differs from expected_result_digest, or the state it was computed from "
        "changed before it was recorded"
    ),
    "completion_refusal_open": (
        "the ledger refused to count a completed run of the program's family; repair or "
        "acknowledge it"
    ),
    "score_slice_not_spent": (
        "the program has not spent an error-budget slice the plan tests at for this campaign"
    ),
    "diagnostic_matches_gate_output": (
        "the diagnostic would score a gate stage's output, and the locked plan does not declare it"
    ),
    "score_source_is_holdout": (
        "the returns are an output of a plan-sealed holdout stage; they take no gate or "
        "diagnostic score"
    ),
    "score_prerequisite_missing": (
        "the locked plan's prerequisite diagnostic of this run is not stored yet"
    ),
    "score_prerequisite_failed": (
        "the latest stored prerequisite diagnostic fails the plan's detects_edge condition"
    ),
    CURSOR_MOVED: "the ledger changed since as_of_cursor; read again without it",
    CURSOR_UNSTABLE: "the ledger kept changing during the read; retry",
    "refusal_not_open": "the completion refusal was already repaired",
}


def _conflicts(*codes: str) -> dict[int | str, dict[str, Any]]:
    listed = "; ".join(f"`{code}`: {LEDGER_CONFLICT_CODES[code]}" for code in codes)
    return {
        409: {"model": RefusalOut, "description": "Conflict. Codes: " + listed},
        403: {"model": RefusalOut, "description": "Forbidden (`forbidden`)."},
    }


def programs(request: Request) -> AttemptLedgerStore:
    return request.app.state.attempt_ledger


Programs = Annotated[AttemptLedgerStore, Depends(programs)]


def _payload(body: BaseModel) -> dict[str, Any]:
    return body.model_dump(mode="json", exclude_none=True)


_READ = {409: _conflicts(CURSOR_MOVED, CURSOR_UNSTABLE)[409]}


def _pinned(store: AttemptLedgerStore, read, as_of: str | None) -> dict[str, Any]:
    return pinned_read(lambda: domain_revision(store.database_path, LEDGER_DOMAIN), read, as_of)


def _write(action) -> JSONResponse:
    try:
        return result(action())
    except AttemptLedgerRefused as error:
        return JSONResponse(status_code=409, content={"detail": str(error), "code": error.code})


@router.get("/attempt-programs", response_model=ProgramListOut, responses=_READ)
def list_programs(actor: Actor, store: Programs, as_of_cursor: AsOfCursor = None) -> dict[str, Any]:
    """List attempt programs, their enrolled experiment ids, and budget status."""
    return _pinned(store, lambda: store.list_programs(actor), as_of_cursor)


@router.get("/attempt-programs/{program_id}", response_model=ProgramReadOut, responses=_READ)
def get_program(
    program_id: ProgramId, actor: Actor, store: Programs, as_of_cursor: AsOfCursor = None
) -> dict[str, Any]:
    return _pinned(store, lambda: store.get_program(actor, program_id), as_of_cursor)


@router.post(
    "/attempt-programs",
    response_model=ProgramOut,
    status_code=201,
    responses=_conflicts("error_budget_invalid"),
)
def create_program(body: CreateProgram, actor: Actor, key: Key, store: Programs) -> JSONResponse:
    """Create a program with the frozen front-loaded 10% / six-test ErrorBudget, or with the
    labelled ``slices`` given. Owner only."""
    return _write(lambda: store.create_program(actor, key, _payload(body)))


@router.get("/attempt-programs/{program_id}/budget", response_model=BudgetReadOut, responses=_READ)
def get_budget(
    program_id: ProgramId, actor: Actor, store: Programs, as_of_cursor: AsOfCursor = None
) -> dict[str, Any]:
    """Show spent and remaining ErrorBudget slices and the program's attempt count *N*."""
    return _pinned(store, lambda: store.get_budget(actor, program_id), as_of_cursor)


@router.get(
    "/attempt-programs/{program_id}/attempts", response_model=AttemptEntryListOut, responses=_READ
)
def list_attempts(
    program_id: ProgramId, actor: Actor, store: Programs, as_of_cursor: AsOfCursor = None
) -> dict[str, Any]:
    return _pinned(store, lambda: store.list_attempts(actor, program_id), as_of_cursor)


@router.get(
    "/attempt-programs/{program_id}/attempts/{entry_id}",
    response_model=AttemptEntryReadOut,
    responses=_READ,
)
def get_attempt(
    program_id: ProgramId,
    entry_id: EntryId,
    actor: Actor,
    store: Programs,
    as_of_cursor: AsOfCursor = None,
) -> dict[str, Any]:
    return _pinned(store, lambda: store.get_attempt(actor, program_id, entry_id), as_of_cursor)


@router.post(
    "/attempt-programs/{program_id}/attempts",
    response_model=AttemptEntryOut,
    status_code=201,
    responses=_conflicts("experiment_not_enrolled", "ledger_chain_broken"),
)
def record_attempt(
    program_id: ProgramId, body: RecordAttempt, actor: Actor, key: Key, store: Programs
) -> JSONResponse:
    """Record a diagnostic, generic attempt, or receipt note. Owner only; does not spend."""
    return _write(lambda: store.record_attempt(actor, key, program_id, _payload(body)))


@router.post(
    "/attempt-programs/{program_id}/experiments",
    response_model=AttemptEntryOut,
    status_code=201,
    responses=_conflicts("already_enrolled", "ledger_chain_broken"),
)
def enroll_experiment(
    program_id: ProgramId, body: EnrollExperiment, actor: Actor, key: Key, store: Programs
) -> JSONResponse:
    """Permanently enroll an experiment (by id). Owner only."""
    return _write(lambda: store.enroll_experiment(actor, key, program_id, _payload(body)))


@router.get(
    "/attempt-programs/{program_id}/enrollment-proposals",
    response_model=EnrollmentProposalListOut,
    responses=_READ,
)
def list_enrollment_proposals(
    program_id: ProgramId,
    actor: Actor,
    store: Programs,
    status: Literal["proposed", "approved", "rejected"] | None = Query(default=None),
    as_of_cursor: AsOfCursor = None,
) -> dict[str, Any]:
    return _pinned(
        store,
        lambda: store.list_enrollment_proposals(actor, program_id, status=status),
        as_of_cursor,
    )


@router.get(
    "/attempt-programs/{program_id}/enrollment-proposals/{proposal_id}",
    response_model=EnrollmentProposalReadOut,
    responses=_READ,
)
def get_enrollment_proposal(
    program_id: ProgramId,
    proposal_id: ProposalId,
    actor: Actor,
    store: Programs,
    as_of_cursor: AsOfCursor = None,
) -> dict[str, Any]:
    return _pinned(
        store, lambda: store.get_enrollment_proposal(actor, program_id, proposal_id), as_of_cursor
    )


@router.post(
    "/attempt-programs/{program_id}/enrollment-proposals",
    response_model=EnrollmentProposalOut,
    status_code=201,
    responses=_conflicts("already_enrolled", "enrollment_already_pending"),
)
def propose_enrollment(
    program_id: ProgramId, body: ProposeEnrollment, actor: Actor, key: Key, store: Programs
) -> JSONResponse:
    """Propose enrolling an experiment. This does not enroll until the owner approves."""
    return _write(lambda: store.propose_enrollment(actor, key, program_id, _payload(body)))


@router.post(
    "/attempt-programs/{program_id}/enrollment-proposals/{proposal_id}/decide",
    response_model=EnrollmentProposalOut,
    responses=_conflicts("enrollment_not_pending", "already_enrolled", "ledger_chain_broken"),
)
def decide_enrollment(
    program_id: ProgramId,
    proposal_id: ProposalId,
    body: DecideEnrollment,
    actor: Actor,
    key: Key,
    store: Programs,
) -> JSONResponse:
    """Approve or reject a pending enrollment. Owner only."""
    return _write(
        lambda: store.decide_enrollment(actor, key, program_id, proposal_id, _payload(body))
    )


@router.post(
    "/attempt-programs/{program_id}/spend",
    response_model=AttemptEntryOut,
    status_code=201,
    responses=_conflicts(
        "budget_exhausted",
        "slice_already_spent",
        "slice_label_required",
        "slice_unknown",
        "budget_differs_from_plan",
        "experiment_not_enrolled",
        "receipt_missing",
        "ledger_chain_broken",
    ),
)
def spend(
    program_id: ProgramId, body: SpendTest, actor: Actor, key: Key, store: Programs
) -> JSONResponse:
    """Spend the next reserved ErrorBudget slice, in front-loaded order, or the one
    ``slice_label`` names when the program has labelled slices. Owner only; no MCP tool."""
    return _write(lambda: store.spend_test(actor, key, program_id, _payload(body)))


@router.post(
    "/attempt-programs/{program_id}/exclusions",
    response_model=AttemptEntryOut,
    status_code=201,
    responses=_conflicts("exclusion_not_found", "already_excluded", "reason_required"),
)
def exclude_attempt(
    program_id: ProgramId, body: ExcludeAttempt, actor: Actor, key: Key, store: Programs
) -> JSONResponse:
    """Owner-only exclusion of a counting entry or lock, with a recorded reason. No MCP tool."""
    return _write(lambda: store.exclude_attempt(actor, key, program_id, _payload(body)))


@router.get("/attempt-programs/{program_id}/scores", response_model=ScoreListOut, responses=_READ)
def list_scores(
    program_id: ProgramId, actor: Actor, store: Programs, as_of_cursor: AsOfCursor = None
) -> dict[str, Any]:
    return _pinned(store, lambda: store.list_scores(actor, program_id), as_of_cursor)


@router.get(
    "/attempt-programs/{program_id}/scores/{score_id}",
    response_model=ScoreReadOut,
    responses=_READ,
)
def get_score(
    program_id: ProgramId,
    score_id: ScoreId,
    actor: Actor,
    store: Programs,
    as_of_cursor: AsOfCursor = None,
) -> dict[str, Any]:
    return _pinned(store, lambda: store.get_score(actor, program_id, score_id), as_of_cursor)


@router.get(
    "/attempt-programs/{program_id}/score-computes",
    response_model=ScoreComputeRecordListOut,
    responses=_READ,
)
def list_score_computes(
    program_id: ProgramId, actor: Actor, store: Programs, as_of_cursor: AsOfCursor = None
) -> dict[str, Any]:
    """The program's recorded gate computes, oldest first, each with its ordinal under its
    plan digest in any program. Computes before the record existed were never recorded
    (``note``)."""
    return _pinned(store, lambda: store.list_score_computes(actor, program_id), as_of_cursor)


@router.post(
    "/attempt-programs/{program_id}/scores/compute",
    response_model=ScoreComputeOut,
    responses=_conflicts(
        "receipt_missing",
        "ledger_chain_broken",
        "score_result_changed",
        "completion_refusal_open",
        "budget_differs_from_plan",
        "score_slice_not_spent",
        "diagnostic_matches_gate_output",
        "score_source_is_holdout",
        "score_prerequisite_missing",
        "score_prerequisite_failed",
    ),
)
def compute_score(
    program_id: ProgramId, body: ComputeScore, actor: Actor, store: Programs
) -> dict[str, Any] | JSONResponse:
    """Deterministic: the score a record would store now (same inputs, the program's current
    N) and its ``result_digest``; no score is recorded and no slice is spent. A gate compute
    appends one compute record (refused ones too, once the plan resolved), so a retry is a
    second look; a diagnostic compute writes nothing. During a restore hold a gate compute is
    refused (403), since it cannot be recorded."""
    try:
        return store.compute_score(actor, program_id, _payload(body))
    except AttemptLedgerRefused as error:
        return JSONResponse(status_code=409, content={"detail": str(error), "code": error.code})


@router.post(
    "/attempt-programs/{program_id}/scores",
    response_model=ScoreOut,
    status_code=201,
    responses=_conflicts(
        "receipt_missing",
        "ledger_chain_broken",
        "score_result_changed",
        "completion_refusal_open",
        "budget_differs_from_plan",
        "score_slice_not_spent",
        "diagnostic_matches_gate_output",
        "score_source_is_holdout",
        "score_prerequisite_missing",
        "score_prerequisite_failed",
    ),
)
def propose_score(
    program_id: ProgramId, body: ProposeScore, actor: Actor, key: Key, store: Programs
) -> JSONResponse:
    """Record a score (recomputed here). With ``expected_result_digest`` from a compute, a
    different result is refused (``score_result_changed``). Does not spend a slice. A gate
    record counts the trials the run declared on the ledger, once."""
    return _write(lambda: store.propose_score(actor, key, program_id, _payload(body)))


# -- completion refusals (platform patch 3) ------------------------------------------------
CampaignId = Annotated[str, StringConstraints(min_length=1, max_length=200)]


class AcknowledgeRefusal(BaseModel):
    model_config = ConfigDict(extra="forbid")

    note: Reason


class CompletionRefusalOut(_Out):
    """One campaign whose completion the ledger refused, projected from events."""

    campaign_id: str
    state: Literal["open", "repaired", "acknowledged"]
    refusals: int
    code: str | None = None
    refused_at: str | None = None
    updated_at: str
    updated_by: str | None = None
    note: str | None = None


class CompletionRefusalListOut(_Out):
    refusals: list[CompletionRefusalOut]


_REFUSAL_CONFLICTS = _conflicts(
    "refusal_not_open",
    "budget_exhausted",
    "slice_already_spent",
    "receipt_missing",
    "ledger_chain_broken",
)


@router.get("/operator/attempt-ledger-refusals", response_model=CompletionRefusalListOut)
def list_completion_refusals(actor: Actor, store: Programs) -> dict[str, Any]:
    """Campaign completions the attempt ledger refused, with their state (open, repaired,
    acknowledged). Owner only; an open one raises the ``attempt_ledger_refused`` health alert."""
    return store.list_completion_refusals(actor)


@router.post(
    "/operator/attempt-ledger-refusals/{campaign_id}/repair",
    response_model=CompletionRefusalOut,
    responses=_REFUSAL_CONFLICTS,
)
def repair_completion_refusal(
    campaign_id: CampaignId, actor: Actor, key: Key, store: Programs
) -> JSONResponse:
    """Re-run the idempotent completion hook; 409 and still open when the ledger refuses
    again. Owner only; no MCP tool."""
    return _write(lambda: store.repair_completion_refusal(actor, key, campaign_id))


@router.post(
    "/operator/attempt-ledger-refusals/{campaign_id}/acknowledge",
    response_model=CompletionRefusalOut,
    responses=_conflicts("refusal_not_open"),
)
def acknowledge_completion_refusal(
    campaign_id: CampaignId, body: AcknowledgeRefusal, actor: Actor, key: Key, store: Programs
) -> JSONResponse:
    """Close the alert without counting the attempt, with a recorded note. Owner only."""
    return _write(lambda: store.acknowledge_completion_refusal(actor, key, campaign_id, body.note))


# Route access (ADR 0202). Each class carries over the permission this router's handlers
# already enforce, as listed in the research tool manifest (``tessera_mcp.tool_manifest``):
# agent reads ``read``, agent proposals ``propose``, owner-signed delegated decisions
# ``decide_delegated``, and the instance owner's decisions ``owner``.
declare_routes(
    router,
    {
        "GET /attempt-programs": "read",
        "POST /attempt-programs": "owner",
        "GET /attempt-programs/{program_id}": "read",
        "GET /attempt-programs/{program_id}/attempts": "read",
        "POST /attempt-programs/{program_id}/attempts": "owner",
        "GET /attempt-programs/{program_id}/attempts/{entry_id}": "read",
        "GET /attempt-programs/{program_id}/budget": "read",
        "GET /attempt-programs/{program_id}/enrollment-proposals": "read",
        "POST /attempt-programs/{program_id}/enrollment-proposals": "propose",
        "GET /attempt-programs/{program_id}/enrollment-proposals/{proposal_id}": "read",
        "POST /attempt-programs/{program_id}/enrollment-proposals/{proposal_id}/decide": "owner",
        "POST /attempt-programs/{program_id}/exclusions": "owner",
        "POST /attempt-programs/{program_id}/experiments": "owner",
        "GET /attempt-programs/{program_id}/score-computes": "read",
        "GET /attempt-programs/{program_id}/scores": "read",
        "POST /attempt-programs/{program_id}/scores": "propose",
        "POST /attempt-programs/{program_id}/scores/compute": "read",
        "GET /attempt-programs/{program_id}/scores/{score_id}": "read",
        "POST /attempt-programs/{program_id}/spend": "owner",
        "GET /operator/attempt-ledger-refusals": "owner",
        "POST /operator/attempt-ledger-refusals/{campaign_id}/acknowledge": "owner",
        "POST /operator/attempt-ledger-refusals/{campaign_id}/repair": "owner",
    },
)

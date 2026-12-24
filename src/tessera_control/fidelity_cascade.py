"""Locked multi-fidelity cascades and their deterministic promotion engine.

A cascade fixes, before any result exists, what each level estimates, what it may spend and how
candidates move to the next level. Promotion is a pure function of its arguments: the cascade, the
rule, the set the server sent to the stage, the set the stage returned, the revealed audit nonce,
the recomputed sample and any external proposal. Nothing here performs I/O or persists state.

The producing stage is not trusted to report honestly. Three controls depend on the caller:

* The control plane draws one secret nonce per rule and fixes its commitment at admission, before
  any stage result exists. The nonce seeds every random choice, so a stage cannot steer one.
* A sample of the inputs is evaluated again at the same level by a separate attempt. A difference
  beyond the declared tolerance blocks the promotion.
* The caller supplies the set it sent to the stage. The returned set must descend from it without
  changing any candidate, and an input left out of the returned set counts as ``not_evaluated``.

The library keeps no state, so the persistence layer must enforce two rules that these functions
cannot check. It must allow one promotion per ``(campaign_id, cascade_digest, from_level,
to_level)``. It must also accept only one submission per nonce commitment, where a submission is the
sent set, the input set and the ordered external proposal together: see ``commit_audit_nonce``.
"""

import hashlib
import math
import re
from bisect import bisect_left, bisect_right
from collections import Counter
from collections.abc import Collection, Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass
from fractions import Fraction
from itertools import chain, groupby
from typing import Annotated, Any, Literal

from pydantic import (
    BaseModel,
    BeforeValidator,
    ConfigDict,
    Field,
    StrictBool,
    TypeAdapter,
    ValidationError,
    field_validator,
)

from .candidate_sets import (
    ALL_CANDIDATE_OUTCOMES,
    SCIENTIFIC_REJECTION_OUTCOMES,
    UNEVALUATED_OUTCOMES,
    CandidateOutcome,
    CandidateRow,
    CandidateSet,
    StrictFiniteFloat,
    build_candidate_set,
    compute_digest,
    decimal_string,
    deserialize_candidate_set,
    digest_payload,
    list_ids,
    serialize_candidate_set,
    summarize_outcomes,
    verify_candidate_identity,
    verify_candidate_set,
)
from .models import NonBlank200, NonBlank4000, Sha256Digest, StrictNonNegativeInt

StrictPositiveInt = Annotated[int, Field(strict=True, ge=1, le=2**63 - 1)]
StrictSignedInt64 = Annotated[int, Field(strict=True, ge=-(2**63), le=2**63 - 1)]


def _read_decimal_string(value: Any) -> Any:
    """Turn a ``decimal_string`` back into its float; leave anything else for strict checks."""
    if isinstance(value, str):
        try:
            number = float(value)
            if decimal_string(number) == value:
                return number
        except ValueError:
            pass
    return value


# Plan payloads hold a cascade's numbers as decimal strings, so the models read those back. Only
# the exact ``decimal_string`` spelling is accepted.
DecimalFloat = Annotated[StrictFiniteFloat, BeforeValidator(_read_decimal_string)]
AuditNonce = Annotated[str, Field(strict=True, pattern=r"^([0-9a-f]{2}){32,64}$")]

PromotionMethod = Literal["threshold", "top_k", "pareto_rank", "diverse_top_k", "external_proposal"]
TieBreakPolicy = Literal["candidate_id_asc", "content_digest_asc", "seeded_random"]
OnMissingPolicy = Literal["block", "exclude"]

_Point = tuple[Fraction, ...]

_NAME = TypeAdapter(NonBlank200)
_PARETO_BATCH = 2048
_AUDIT_NONCE = re.compile(r"(?:[0-9a-f]{2}){32,64}")
_DIGEST = re.compile(r"[0-9a-f]{64}")
# A random 32-byte nonce has fewer distinct digits than this about once in 10^19 draws.
_MIN_NONCE_DIGITS = 8

# Shares of each stratum that are evaluated again, in basis points. Each is rounded up, so a
# stratum with any rows contributes at least one.
RECOMPUTED_PROMOTED_BPS = 100
RECOMPUTED_REJECTED_BPS = 100
RECOMPUTED_UNEVALUATED_BPS = 500


class CascadeAdmissionError(ValueError):
    """A cascade cannot be admitted into a plan."""


class CascadePromotionError(ValueError):
    """A promotion cannot be carried out."""


class LevelCapExceededError(CascadePromotionError):
    """The input exceeds a source level cap, or the promotion a destination level cap."""


class ExternalProposalError(CascadePromotionError):
    """An externally proposed selection breaks the locked rule."""


class AuditNonceError(CascadePromotionError):
    """An audit nonce is malformed, too weak, or not the one that was committed."""


class UnevaluatedFractionExceededError(CascadePromotionError):
    """Too many inputs lack a usable evaluation; ``requeued_candidate_ids`` lists all of them."""

    code = "unevaluated_fraction_exceeded"

    def __init__(self, detail: str, requeued_candidate_ids: tuple[str, ...]) -> None:
        self.requeued_candidate_ids = requeued_candidate_ids
        super().__init__(f"{self.code}: {detail}")


class CandidateSetDisputedError(CascadePromotionError):
    """The recomputed sample contradicts the input set for ``disputed_candidate_ids``.

    The nonce commitment is then spent. Do not submit an altered sent set, input set or external
    proposal under it: a new attempt needs a fresh nonce, committed before that attempt runs.
    """

    code = "candidate_set_disputed"

    def __init__(self, detail: str, disputed_candidate_ids: tuple[str, ...]) -> None:
        self.disputed_candidate_ids = disputed_candidate_ids
        super().__init__(f"{self.code}: {detail}")


class PromotionRecordVerificationError(CascadePromotionError):
    """A promotion record does not match its digest or contradicts itself."""


class QuantitySpec(BaseModel):
    """A quantity a level estimates, with its unit and preferred direction.

    ``replay_tolerance`` is the largest absolute difference, in ``unit``, that two honest runs of
    the level can show. The default of zero declares that the level repeats exactly.
    """

    model_config = ConfigDict(extra="forbid")

    quantity: NonBlank200
    unit: NonBlank200
    higher_is_better: StrictBool = True
    replay_tolerance: Annotated[DecimalFloat, Field(ge=0.0)] = 0.0


class FidelityLevel(BaseModel):
    """What one level measures and the most it may spend."""

    model_config = ConfigDict(extra="forbid")

    level_id: NonBlank200
    rank: StrictNonNegativeInt
    estimates: Annotated[list[QuantitySpec], Field(min_length=1)]
    oracle_ref: NonBlank4000
    stage_key: NonBlank200
    unit_cost_cents: StrictNonNegativeInt
    max_candidates: StrictPositiveInt
    max_cents: StrictNonNegativeInt

    @field_validator("estimates")
    @classmethod
    def _quantities_are_unique(cls, estimates: list[QuantitySpec]) -> list[QuantitySpec]:
        if len({item.quantity for item in estimates}) != len(estimates):
            raise ValueError("estimates must have unique quantities")
        return estimates


class PromotionConstraint(BaseModel):
    """A bound that a candidate's estimate must satisfy."""

    model_config = ConfigDict(extra="forbid")

    quantity: NonBlank200
    operator: Literal["ge", "gt", "le", "lt"]
    threshold: DecimalFloat


class PromotionRule(BaseModel):
    """A selection rule that is fixed before results exist.

    ``on_missing`` covers both missing candidate rows and evaluated rows that lack an estimate the
    rule needs: ``block`` refuses the promotion and ``exclude`` drops them from primary selection.
    For ``external_proposal``, missing estimates refuse only a proposed candidate.

    ``max_unevaluated_fraction`` is the largest share of inputs that may lack a usable evaluation:
    ``infrastructure_failed`` and ``not_evaluated`` rows, inputs with no row, and evaluated rows
    without an estimate the rule needs. The audit arm does not sample those, so without a limit a
    stage could hide rejections among them. The allowance is for candidates that repeatedly cannot
    be evaluated. Some of them are always recomputed, and one that then succeeds disputes the set,
    so evaluate transient failures again before promotion.

    ``recomputation_tie_band`` maps a quantity to an absolute distance in its unit. Rows that lie
    within it of the promotion cut are all evaluated again. A quantity that is not listed has a
    band of zero, which still covers exact ties. See ``select_recomputation_sample``.
    """

    model_config = ConfigDict(extra="forbid")

    from_level: NonBlank200
    to_level: NonBlank200
    method: PromotionMethod
    quota: StrictPositiveInt
    objective_quantities: list[NonBlank200] = Field(default_factory=list)
    constraints: list[PromotionConstraint] = Field(default_factory=list)
    tie_break: TieBreakPolicy = "candidate_id_asc"
    diversity_group_key: NonBlank200 | None = None
    audit_fraction: Annotated[DecimalFloat, Field(ge=0.0, le=1.0)] = 0.02
    audit_min_candidates: StrictNonNegativeInt = 1
    seed: StrictSignedInt64 = 0
    on_missing: OnMissingPolicy = "block"
    max_unevaluated_fraction: Annotated[DecimalFloat, Field(ge=0.0, le=1.0)] = 0.05
    recomputation_tie_band: dict[NonBlank200, Annotated[DecimalFloat, Field(ge=0.0)]] = Field(
        default_factory=dict
    )

    @field_validator("objective_quantities")
    @classmethod
    def _objectives_are_unique(cls, quantities: list[str]) -> list[str]:
        if len(set(quantities)) != len(quantities):
            raise ValueError("objective_quantities must be unique")
        return quantities


class CascadeSpec(BaseModel):
    """An ordered set of fidelity levels and the locked rules between them.

    ``allow_budget_rollover`` only records the plan's intent. Promotion reports unspent money and
    never moves it between levels.
    """

    model_config = ConfigDict(extra="forbid")

    cascade_id: NonBlank200
    levels: Annotated[list[FidelityLevel], Field(min_length=2)]
    rules: Annotated[list[PromotionRule], Field(min_length=1)]
    allow_budget_rollover: StrictBool = False


class RecomputationSample(BaseModel):
    """The rows of one input set that must be evaluated again at the same level, by stratum.

    A candidate can be in several strata. ``candidate_ids`` lists each one once. ``not_evaluated``
    is drawn from the rows with that outcome and the inputs that have no row, taken together.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    promotion_id: NonBlank200
    server_sent_set_digest: Sha256Digest
    input_set_digest: Sha256Digest
    tie_band: tuple[str, ...]
    promoted: tuple[str, ...]
    scientifically_rejected: tuple[str, ...]
    infrastructure_failed: tuple[str, ...]
    not_evaluated: tuple[str, ...]
    incomplete_estimates: tuple[str, ...]

    @property
    def candidate_ids(self) -> tuple[str, ...]:
        """Return every sampled candidate once, in id order."""
        strata = (
            self.tie_band,
            self.promoted,
            self.scientifically_rejected,
            self.infrastructure_failed,
            self.not_evaluated,
            self.incomplete_estimates,
        )
        return tuple(sorted(set(chain.from_iterable(strata))))


class PromotionRecord(BaseModel):
    """Digest-bound evidence of one promotion.

    ``promotion_id`` depends only on the cascade, rule, sent set, input set, nonce commitment and
    any external proposal, so a retry under a new attempt keeps the same identity.
    ``record_digest`` covers every other field.

    ``server_sent_set_digest`` names the set the server sent to the promoting stage. A record exists
    only if the input set passed ``verify_candidate_identity`` against it.

    ``audit_nonce`` is the revealed nonce. Publishing the record makes it public, so it must never
    seed another promotion.

    ``unevaluated_count`` is every input without a usable evaluation: the ``infrastructure_failed``
    and ``not_evaluated`` rows, ``missing_input_count`` inputs that have no row, and
    ``incomplete_estimates_count`` evaluated rows without an estimate the rule needs.

    The recomputation fields say which sample was required and which set answered it; a record
    exists only if the two agreed. The set digest and attempt id are None only if nothing was
    sampled.
    ``stage_output_is_candidate_set`` is false when the caller, not the engine, vouches that
    ``promoting_stage_output_digest`` covers the input set.

    ``requested_audit_count`` is what the rule asked for; a lower ``audit_promoted_count`` means
    that candidates, or room under the caps, ran out.
    """

    model_config = ConfigDict(extra="forbid")

    schema_version: Literal["1"] = "1"
    promotion_id: NonBlank200
    cascade_id: NonBlank200
    cascade_digest: Sha256Digest
    from_level: NonBlank200
    to_level: NonBlank200
    server_sent_set_digest: Sha256Digest
    input_set_digest: Sha256Digest
    rule_digest: Sha256Digest
    external_proposal_digest: Sha256Digest | None
    audit_nonce_commitment: Sha256Digest
    audit_nonce: AuditNonce
    output_set_digest: Sha256Digest
    counts_by_outcome: dict[CandidateOutcome, StrictNonNegativeInt]
    missing_input_count: StrictNonNegativeInt
    incomplete_estimates_count: StrictNonNegativeInt
    scientific_rejections_count: StrictNonNegativeInt
    infrastructure_failed_count: StrictNonNegativeInt
    unevaluated_count: StrictNonNegativeInt
    primary_promoted_count: StrictNonNegativeInt
    requested_audit_count: StrictNonNegativeInt
    audit_promoted_count: StrictNonNegativeInt
    promoting_stage_key: NonBlank200
    promoting_attempt_id: NonBlank200
    promoting_stage_output_digest: Sha256Digest
    stage_output_is_candidate_set: StrictBool
    recomputation_sample_digest: Sha256Digest
    recomputation_sampled_count: StrictNonNegativeInt
    recomputation_set_digest: Sha256Digest | None
    recomputation_attempt_id: NonBlank200 | None
    estimated_next_level_cost_cents: StrictNonNegativeInt
    unspent_level_cents: StrictNonNegativeInt
    record_digest: Sha256Digest


class PromotionResult(BaseModel):
    """A promotion record together with the set that the next level receives.

    ``spent_cents`` is the destination level's committed cost at its declared unit cost. It is not
    a settled provider charge.

    ``requeued_candidate_ids`` lists every input without a usable evaluation, none of which was
    rejected or promoted. This promotion is final and its nonce is now public, so they cannot join
    it later. To give them a chance at this level pair, evaluate them again before promoting.
    """

    model_config = ConfigDict(extra="forbid")

    record: PromotionRecord
    promoted_set: CandidateSet
    primary_candidate_ids: tuple[str, ...]
    audit_candidate_ids: tuple[str, ...]
    requeued_candidate_ids: tuple[str, ...]
    spent_cents: int
    unspent_cents: int


def commit_audit_nonce(nonce: str, *, cascade_digest: str, from_level: str, to_level: str) -> str:
    """Return the SHA-256 commitment that fixes a secret nonce for one rule of one cascade.

    The nonce is 32 to 64 random bytes in lowercase hex, for example ``secrets.token_hex(32)``.
    Shorter, malformed and visibly patterned values raise ``AuditNonceError``, but no check can
    prove that a value is random. Only the control plane may draw it. It must store the commitment
    at cascade admission, before any stage result exists, and keep the nonce secret until the
    promotion is recorded.

    The commitment covers the cascade digest and both levels, so it cannot serve another rule. The
    nonce itself could still be committed twice, and a record reveals the nonce it used, so draw a
    new one every time. Admission compares the nonces of one cascade. Reuse across campaigns needs a
    stored uniqueness check on the nonce, because its commitments differ.

    A commitment is valid for exactly one submission: the first one passed to
    ``select_recomputation_sample`` or ``execute_promotion``. A submission is the sent set, the
    input set and the ordered external proposal together, which is what ``compute_promotion_id``
    binds. Changing any of them changes which rows are sampled, even if the input set stays the
    same: a proposal decides which rows are promoted, and so which can be drawn. Resubmitting under
    the same nonce could therefore be repeated until a bad candidate is missed. After a dispute or
    refusal, start a new attempt with a fresh nonce that is committed before the attempt runs.

    The persistence layer must enforce this. It keeps the first promotion id for each commitment,
    refuses any other, and passes the stored one as ``expected_promotion_id``.
    """
    if not isinstance(nonce, str) or not _AUDIT_NONCE.fullmatch(nonce):
        raise AuditNonceError("audit_nonce must be 32 to 64 bytes in lowercase hex")
    if len(set(nonce)) < _MIN_NONCE_DIGITS:
        raise AuditNonceError("audit_nonce is too repetitive to be random")
    if not _is_digest(cascade_digest):
        raise AuditNonceError("cascade_digest must be a lowercase SHA-256 digest")
    # Level ids are free text, so a structured payload is needed to keep the parts apart.
    return compute_digest(
        {
            "purpose": "tessera:cascade-audit-nonce:v1",
            "nonce": nonce,
            "cascade_digest": cascade_digest,
            "from_level": _checked_name(from_level, "from_level"),
            "to_level": _checked_name(to_level, "to_level"),
        }
    )


def verify_audit_nonce(
    nonce: str, commitment: str, *, cascade_digest: str, from_level: str, to_level: str
) -> None:
    """Raise ``AuditNonceError`` unless a nonce matches its commitment for this exact rule."""
    actual = commit_audit_nonce(
        nonce, cascade_digest=cascade_digest, from_level=from_level, to_level=to_level
    )
    if actual != commitment:
        raise AuditNonceError(
            "audit_nonce does not match the commitment for this cascade and level pair"
        )


def compute_promotion_id(
    cascade: CascadeSpec,
    rule: PromotionRule,
    input_set: CandidateSet,
    *,
    server_sent_set: CandidateSet,
    expected_audit_nonce_commitment: str,
    external_proposed_ids: Sequence[str] | None = None,
) -> str:
    """Return the promotion id of one submission without drawing anything or needing the nonce.

    The persistence layer stores this before the first call that uses the nonce, so that every later
    submission under the same commitment can be compared with it. The function trusts the digests
    that the sets declare; ``select_recomputation_sample`` and ``execute_promotion`` verify them.
    """
    identity = _promotion_identity(
        cascade_digest(cascade),
        server_sent_set.content_digest,
        input_set.content_digest,
        rule_digest(rule),
        _proposal_digest(_checked_proposal(rule, external_proposed_ids)),
        expected_audit_nonce_commitment,
    )
    return f"promotion-{identity}"


def rule_digest(rule: PromotionRule) -> str:
    """Return the canonical digest of a promotion rule."""
    return compute_digest(rule.model_dump(mode="json"))


def cascade_digest(cascade: CascadeSpec) -> str:
    """Return the canonical digest of a complete cascade."""
    return compute_digest(cascade.model_dump(mode="json"))


def recomputation_sample_digest(sample: RecomputationSample) -> str:
    """Return the canonical digest of a recomputation sample."""
    return compute_digest(sample.model_dump(mode="json"))


def verify_promotion_record(
    record: PromotionRecord,
    *,
    expected_audit_nonce_commitment: str,
    expected_record_digest: str | None = None,
) -> None:
    """Check a record's digest, nonce, promotion identity, levels, counts, evidence and cost.

    ``expected_audit_nonce_commitment`` must be the value stored at admission. Never take it from
    the record: a forger can replace the nonce and its commitment together, so a record that agrees
    with itself proves nothing about what was fixed in advance.

    A record's own digest detects damage, not replacement by another valid record. Pass
    ``expected_record_digest`` to pin one. Raises ``PromotionRecordVerificationError``.
    """
    actual = _record_digest(record)
    if actual != record.record_digest:
        raise PromotionRecordVerificationError(
            f"record_digest mismatch: declared {record.record_digest}, computed {actual}"
        )
    if expected_record_digest is not None and actual != expected_record_digest:
        raise PromotionRecordVerificationError(
            f"unexpected promotion record: expected {expected_record_digest}, computed {actual}"
        )
    if record.audit_nonce_commitment != expected_audit_nonce_commitment:
        raise PromotionRecordVerificationError(
            "audit_nonce_commitment is not the one stored at admission"
        )
    try:
        verify_audit_nonce(
            record.audit_nonce,
            expected_audit_nonce_commitment,
            cascade_digest=record.cascade_digest,
            from_level=record.from_level,
            to_level=record.to_level,
        )
    except AuditNonceError as error:
        raise PromotionRecordVerificationError(str(error)) from error
    identity = _promotion_identity(
        record.cascade_digest,
        record.server_sent_set_digest,
        record.input_set_digest,
        record.rule_digest,
        record.external_proposal_digest,
        record.audit_nonce_commitment,
    )
    if record.promotion_id != f"promotion-{identity}":
        raise PromotionRecordVerificationError("promotion_id does not match the bound digests")
    counts = record.counts_by_outcome
    if counts.keys() != set(ALL_CANDIDATE_OUTCOMES):
        raise PromotionRecordVerificationError("counts_by_outcome must list every outcome")
    if (
        record.scientific_rejections_count
        != sum(counts[outcome] for outcome in SCIENTIFIC_REJECTION_OUTCOMES)
        or record.infrastructure_failed_count != counts["infrastructure_failed"]
        or record.unevaluated_count
        != sum(counts[outcome] for outcome in UNEVALUATED_OUTCOMES)
        + record.missing_input_count
        + record.incomplete_estimates_count
    ):
        raise PromotionRecordVerificationError("outcome totals disagree with counts_by_outcome")
    usable_count = counts["evaluated"] - record.incomplete_estimates_count
    if usable_count < 0:
        raise PromotionRecordVerificationError("more incomplete candidates than evaluated")
    total_promoted = record.primary_promoted_count + record.audit_promoted_count
    if record.recomputation_sampled_count > sum(counts.values()) + record.missing_input_count:
        raise PromotionRecordVerificationError("more candidates recomputed than were sent")
    # Only the promoted and rejected strata can overlap, through the audit arm.
    fewest_sampled = (
        max(
            _share(total_promoted, RECOMPUTED_PROMOTED_BPS),
            _share(record.scientific_rejections_count, RECOMPUTED_REJECTED_BPS),
        )
        + _share(counts["infrastructure_failed"], RECOMPUTED_UNEVALUATED_BPS)
        + _share(counts["not_evaluated"] + record.missing_input_count, RECOMPUTED_UNEVALUATED_BPS)
        + _share(record.incomplete_estimates_count, RECOMPUTED_UNEVALUATED_BPS)
    )
    if record.recomputation_sampled_count < fewest_sampled:
        raise PromotionRecordVerificationError(
            f"{record.recomputation_sampled_count} candidates recomputed, but the counts require "
            f"at least {fewest_sampled}"
        )
    was_recomputed = record.recomputation_sampled_count > 0
    if (record.recomputation_set_digest is not None) != was_recomputed or (
        record.recomputation_attempt_id is not None
    ) != was_recomputed:
        raise PromotionRecordVerificationError(
            "the recomputation evidence does not match the sampled count"
        )
    if record.recomputation_attempt_id == record.promoting_attempt_id:
        raise PromotionRecordVerificationError("the promoting attempt recomputed its own results")
    if record.audit_promoted_count > record.requested_audit_count:
        raise PromotionRecordVerificationError("more audit candidates promoted than requested")
    if record.from_level == record.to_level:
        raise PromotionRecordVerificationError("from_level and to_level must differ")
    if record.primary_promoted_count > usable_count:
        raise PromotionRecordVerificationError("more primary candidates promoted than evaluated")
    if total_promoted > usable_count + record.scientific_rejections_count:
        raise PromotionRecordVerificationError("more candidates promoted than were eligible")
    # The unit cost is a whole number of cents, so the total must divide evenly.
    cost_cents = record.estimated_next_level_cost_cents
    remainder = cost_cents % total_promoted if total_promoted else cost_cents
    if remainder != 0:
        raise PromotionRecordVerificationError(
            f"cost of {cost_cents} cents is impossible for {total_promoted} promoted candidates"
        )


def attach_cascade_to_plan_payload(
    plan_payload: dict[str, Any], cascade: CascadeSpec | None
) -> dict[str, Any]:
    """Return a shallow copy of a plan payload carrying the cascade, if there is one.

    Without a cascade the ``cascade_spec`` key is absent rather than null, so the digests of
    existing plans do not move. The cascade's non-integer numbers are written as decimal strings,
    which ``CascadeSpec`` reads back, so the plan digest does not depend on float formatting.
    """
    payload = dict(plan_payload)
    if cascade is None:
        payload.pop("cascade_spec", None)
    else:
        payload["cascade_spec"] = digest_payload(cascade.model_dump(mode="json"))
    return payload


def validate_cascade_admission(
    cascade: CascadeSpec,
    *,
    valid_stage_keys: Collection[str],
    campaign_budget_cents: int,
    final_stage_keys: Collection[str],
    audit_nonces: Mapping[str, str],
    audit_nonce_commitments: Mapping[str, str],
    stage_exposure_caps: Mapping[str, int] | None = None,
) -> None:
    """Refuse a cascade whose structure, budgets or rules cannot be honored.

    ``final_stage_keys`` is required so that the final-stage check cannot be skipped by accident;
    pass an empty collection when the plan has no final stage.

    ``audit_nonces`` and ``audit_nonce_commitments`` map each rule's ``to_level`` to its secret
    nonce and to its ``commit_audit_nonce`` value, which must match for that rule. The nonces must
    all differ, because the first promotion reveals its own. Comparing commitments could not show
    that, since each one also covers its rule. No error message contains a nonce. The control plane
    stores the commitments with the admission, keeps the nonces private, and later passes the
    stored commitment to ``execute_promotion``.

    At most one rule may target a level, because a promotion checks the level's whole cap without
    knowing about other promotions into it.
    """
    stage_keys = set(list_ids(valid_stage_keys, "valid_stage_keys", CascadeAdmissionError))
    final_keys = set(list_ids(final_stage_keys, "final_stage_keys", CascadeAdmissionError))
    exposure_caps = {} if stage_exposure_caps is None else dict(stage_exposure_caps)
    for name, keys in (
        ("final_stage_keys", final_keys),
        ("stage_exposure_caps", exposure_caps.keys()),
    ):
        if unknown := keys - stage_keys:
            raise CascadeAdmissionError(f"{name} has unknown stages {sorted(unknown, key=repr)}")
    _require_cents(campaign_budget_cents, "campaign_budget_cents")
    for stage_key, cap in exposure_caps.items():
        _require_cents(cap, f"stage exposure cap for {stage_key!r}")

    levels = {level.level_id: level for level in cascade.levels}
    if len(levels) != len(cascade.levels):
        raise CascadeAdmissionError("levels must have unique level_id values")
    if len({level.stage_key for level in cascade.levels}) != len(cascade.levels):
        raise CascadeAdmissionError("levels must have unique stage_key values")
    for lower, higher in zip(cascade.levels, cascade.levels[1:], strict=False):
        if higher.rank <= lower.rank:
            raise CascadeAdmissionError(
                f"level ranks must strictly increase: {higher.level_id!r} has rank "
                f"{higher.rank} after {lower.level_id!r} with rank {lower.rank}"
            )

    for level in cascade.levels:
        if level.stage_key not in stage_keys:
            raise CascadeAdmissionError(
                f"level {level.level_id!r} references unknown stage {level.stage_key!r}"
            )
        exposure_cap = exposure_caps.get(level.stage_key)
        if exposure_cap is not None and level.max_cents > exposure_cap:
            raise CascadeAdmissionError(
                f"level {level.level_id!r} max_cents {level.max_cents} exceeds the stage "
                f"exposure cap {exposure_cap}"
            )
    total_cents = sum(level.max_cents for level in cascade.levels)
    if total_cents > campaign_budget_cents:
        raise CascadeAdmissionError(
            f"level caps total {total_cents} cents, over the campaign budget of "
            f"{campaign_budget_cents} cents"
        )

    targeted: set[str] = set()
    for rule in cascade.rules:
        for level_id in (rule.from_level, rule.to_level):
            if level_id not in levels:
                raise CascadeAdmissionError(f"rule references unknown level {level_id!r}")
        _validate_rule_admission(rule, levels[rule.from_level], levels[rule.to_level], final_keys)
        if rule.to_level in targeted:
            raise CascadeAdmissionError(f"more than one rule promotes to {rule.to_level!r}")
        targeted.add(rule.to_level)
    for level in cascade.levels[1:]:
        if level.level_id not in targeted:
            raise CascadeAdmissionError(f"no rule promotes to level {level.level_id!r}")

    nonces, commitments = dict(audit_nonces), dict(audit_nonce_commitments)
    for name, entries in (("audit_nonces", nonces), ("audit_nonce_commitments", commitments)):
        if entries.keys() != targeted:
            raise CascadeAdmissionError(
                f"{name} must have exactly one entry for each rule's to_level"
            )
    locked_cascade_digest = cascade_digest(cascade)
    for rule in cascade.rules:
        try:
            verify_audit_nonce(
                nonces[rule.to_level],
                commitments[rule.to_level],
                cascade_digest=locked_cascade_digest,
                from_level=rule.from_level,
                to_level=rule.to_level,
            )
        except AuditNonceError as error:
            raise CascadeAdmissionError(f"rule to {rule.to_level!r}: {error}") from error
    if len(set(nonces.values())) != len(nonces):
        raise CascadeAdmissionError("each rule needs its own audit nonce")


def select_recomputation_sample(
    cascade: CascadeSpec,
    rule: PromotionRule,
    input_set: CandidateSet,
    *,
    server_sent_set: CandidateSet,
    audit_nonce: str,
    expected_audit_nonce_commitment: str,
    expected_input_set_digest: str | None = None,
    expected_promotion_id: str | None = None,
    external_proposed_ids: Sequence[str] | None = None,
) -> RecomputationSample:
    """Choose the rows that a separate attempt must evaluate again at the same level.

    The sample is the union of these strata, each drawn separately with the audit nonce:

    * ``tie_band``: every evaluated row near the promotion cut (defined below);
    * ``promoted``: 1% of the rows to be promoted, including the audit arm;
    * ``scientifically_rejected``: 1% of the scientific rejections;
    * ``infrastructure_failed``: 5% of these rows;
    * ``not_evaluated``: 5% of these rows and of the sent candidates that have no row, together, so
      that leaving a row out is no safer than labelling it;
    * ``incomplete_estimates``: 5% of the evaluated rows without an estimate the rule needs.

    Shares round up, so a stratum with any rows contributes at least one.

    A row is near the cut if one of its values lies within the quantity's band of a constraint
    threshold, on either side. If the quota left eligible rows out, an eligible row is also near the
    cut when:

    * all its objective values lie within their bands of those of the last row selected or the
      first row left out;
    * for ``diverse_top_k``, the same holds for the last row selected or the first row left out of
      its own group, if the group has both;
    * for ``pareto_rank``, moving only this row, by at most the band on each objective, could change
      whether it is selected. Dominance can flip on one objective while the others are far apart, so
      no other row has to be close. Every such row is included. Some that could not change are
      included too, because the check uses bounds instead of ranking the set again for each row.

    These need a ranking by reported values, so they do not apply to ``threshold`` or
    ``external_proposal``.

    This makes every check that ``execute_promotion`` makes before recomputation, so a promotion
    that would be refused anyway costs nothing more. Calling it submits ``server_sent_set``,
    ``input_set`` and the ordered ``external_proposed_ids`` together under the nonce commitment,
    which is then valid for no other combination; see ``commit_audit_nonce``. Pass the promotion id
    stored for the commitment as ``expected_promotion_id``, and any other submission is refused
    before anything is drawn.

    Run the sample as a new attempt with the same pinned method, ideally on a different provider,
    and never send it the nonce. Its set must name ``server_sent_set`` as its parent.
    """
    return _select(
        cascade,
        rule,
        input_set,
        server_sent_set=server_sent_set,
        audit_nonce=audit_nonce,
        expected_audit_nonce_commitment=expected_audit_nonce_commitment,
        expected_input_set_digest=expected_input_set_digest,
        expected_promotion_id=expected_promotion_id,
        external_proposed_ids=external_proposed_ids,
    ).sample


def verify_recomputation(
    level: FidelityLevel,
    server_sent_set: CandidateSet,
    input_set: CandidateSet,
    sample: RecomputationSample,
    recomputed_set: CandidateSet,
) -> None:
    """Compare a recomputed sample with the original rows, refusing any contradiction.

    Raises ``CandidateSetDisputedError`` if a sampled candidate has no recomputed row or if any
    row disagrees. Values are never averaged and neither run is preferred. Rows agree when:

    * both are ``evaluated``, report the same declared quantities in the same units, and each pair
      of values differs by at most the quantity's ``replay_tolerance``;
    * both have the same scientific rejection outcome; or
    * both lack an evaluation. ``infrastructure_failed`` and ``not_evaluated`` count as equal here,
      because neither says anything about the candidate.

    Every other change of outcome is a contradiction. That includes a row that had no evaluation
    but can be evaluated after all, so evaluate such rows again before promotion. A sent candidate
    without a row in ``input_set`` is compared as ``not_evaluated``. Uncertainties and confidence
    intervals are not compared, because promotion never uses them.

    The recomputed set must be intact, belong to the same level and stage, pass
    ``verify_candidate_identity`` against ``server_sent_set`` and contain no rows outside the
    sample; otherwise the ``candidate_sets`` errors or ``CascadePromotionError`` are raised.
    """
    if (sample.server_sent_set_digest, sample.input_set_digest) != (
        server_sent_set.content_digest,
        input_set.content_digest,
    ):
        raise CascadePromotionError("the recomputation sample is for a different input or sent set")
    verify_candidate_set(recomputed_set)
    if (recomputed_set.level_id, recomputed_set.stage_key) != (level.level_id, level.stage_key):
        raise CascadePromotionError(
            f"recomputed set is for level {recomputed_set.level_id!r} in stage "
            f"{recomputed_set.stage_key!r}, not {level.level_id!r} in {level.stage_key!r}"
        )
    verify_candidate_identity(server_sent_set, recomputed_set)
    recomputed = {row.candidate_id: row for row in recomputed_set.rows}
    if extra := recomputed.keys() - set(sample.candidate_ids):
        raise CascadePromotionError(
            f"recomputed set has {len(extra)} candidates outside the sample, including "
            f"{min(extra)!r}"
        )
    originals = {row.candidate_id: row for row in _rows_for_every_input(server_sent_set, input_set)}
    disputes = {}
    for candidate_id in sample.candidate_ids:
        repeated = recomputed.get(candidate_id)
        if repeated is None:
            disputes[candidate_id] = "has no recomputed row"
        elif problem := _contradiction(level, originals[candidate_id], repeated):
            disputes[candidate_id] = problem
    if disputes:
        first, problem = next(iter(disputes.items()))
        raise CandidateSetDisputedError(
            f"{len(disputes)} of {len(sample.candidate_ids)} sampled candidates are disputed; "
            f"{first!r} {problem}",
            tuple(disputes),
        )


def execute_promotion(
    cascade: CascadeSpec,
    rule: PromotionRule,
    input_set: CandidateSet,
    *,
    server_sent_set: CandidateSet,
    promoting_stage_key: str,
    promoting_attempt_id: str,
    promoting_stage_output_digest: str,
    audit_nonce: str,
    expected_audit_nonce_commitment: str,
    stage_output_is_candidate_set: bool = True,
    recomputed_set: CandidateSet | None = None,
    recomputation_attempt_id: str | None = None,
    expected_input_set_digest: str | None = None,
    expected_promotion_id: str | None = None,
    external_proposed_ids: Sequence[str] | None = None,
    output_set_id: str | None = None,
) -> PromotionResult:
    """Apply a locked rule to a verified candidate set.

    The cascade is expected to have passed ``validate_cascade_admission``. The input set and
    ``promoting_stage_key`` must both belong to the rule's source stage. Pass
    ``expected_input_set_digest`` to pin the input, because a set's own digest cannot reveal that
    another valid set took its place.

    ``server_sent_set`` is the set the server sent to the source stage: the previous promotion's
    ``promoted_set``, or for the first level a set the control plane built with every candidate as
    ``not_evaluated``. A sent set in which any row has another outcome or an estimate is refused.
    Take it from the server's own storage, never from the stage. ``input_set`` must pass
    ``verify_candidate_identity`` against it. It also defines the expected inputs: one without a row
    refuses the promotion if the rule blocks on missing candidates, and otherwise is handled exactly
    like a ``not_evaluated`` row.

    ``expected_audit_nonce_commitment`` must be the value stored at admission, before any stage
    result existed. This function can check that ``audit_nonce`` matches it for this cascade and
    level pair, but not when it was made. It is valid for one submission only: after a dispute or
    refusal, never retry with an altered sent set, input set or ``external_proposed_ids`` under the
    same nonce. See ``commit_audit_nonce``. Pass the promotion id stored for the commitment as
    ``expected_promotion_id`` to have any other submission refused.

    Queue unevaluated candidates again before promoting. There is one promotion per level pair and
    it publishes the nonce, so a candidate evaluated later cannot be added.

    ``promoting_stage_output_digest`` is the output digest recorded for the promoting attempt, not
    one derived from ``input_set``. It must be the input set's content digest or the SHA-256 of its
    artifact bytes. If the attempt's output is a larger bundle, pass
    ``stage_output_is_candidate_set=False`` after checking that the bundle contains the set; the
    record shows that the engine did not check it.

    ``recomputed_set`` holds the results for ``select_recomputation_sample``, and
    ``recomputation_attempt_id`` the separate attempt that produced them. Both are required if the
    sample has any candidates, and refused if it has none. ``verify_recomputation`` must accept
    them.

    Integrity failures in any set raise the ``candidate_sets`` errors; all other refusals raise
    ``CascadePromotionError`` or a subclass.
    """
    promoting_stage_key = _checked_name(promoting_stage_key, "promoting_stage_key")
    promoting_attempt_id = _checked_name(promoting_attempt_id, "promoting_attempt_id")
    if output_set_id is not None:
        output_set_id = _checked_name(output_set_id, "output_set_id")
    if recomputation_attempt_id is not None:
        recomputation_attempt_id = _checked_name(
            recomputation_attempt_id, "recomputation_attempt_id"
        )
    selection = _select(
        cascade,
        rule,
        input_set,
        server_sent_set=server_sent_set,
        audit_nonce=audit_nonce,
        expected_audit_nonce_commitment=expected_audit_nonce_commitment,
        expected_input_set_digest=expected_input_set_digest,
        expected_promotion_id=expected_promotion_id,
        external_proposed_ids=external_proposed_ids,
    )
    from_level, to_level = selection.from_level, selection.to_level
    primary, audit = selection.primary, selection.audit
    _check_stage(promoting_stage_key, "promoting_stage_key", from_level)
    _check_stage_output(
        promoting_stage_output_digest, input_set, is_candidate_set=stage_output_is_candidate_set
    )

    sample = selection.sample
    if (recomputed_set is None) != (recomputation_attempt_id is None):
        raise CascadePromotionError(
            "recomputed_set and recomputation_attempt_id must be given together"
        )
    if recomputation_attempt_id == promoting_attempt_id:
        raise CascadePromotionError("the recomputation must come from a separate attempt")
    if recomputed_set is not None:
        if not sample.candidate_ids:
            raise CascadePromotionError("nothing was sampled, so there is nothing to recompute")
        verify_recomputation(from_level, server_sent_set, input_set, sample, recomputed_set)
    elif sample.candidate_ids:
        raise CascadePromotionError(
            f"recomputation_required: {len(sample.candidate_ids)} sampled candidates must be "
            "evaluated again first"
        )

    cost_cents = (len(primary) + len(audit)) * to_level.unit_cost_cents
    unspent_cents = to_level.max_cents - cost_cents
    if output_set_id is None:
        output_set_id = f"set-{selection.identity}"
    promoted_set = build_candidate_set(
        set_id=output_set_id,
        level_id=to_level.level_id,
        stage_key=to_level.stage_key,
        rows=chain(
            (_unevaluated_row(row, is_audit_arm=False) for row in primary),
            (_unevaluated_row(row, is_audit_arm=True) for row in audit),
        ),
        parent_set_digest=input_set.content_digest,
    )
    summary = summarize_outcomes(input_set)
    draft = PromotionRecord(
        promotion_id=sample.promotion_id,
        cascade_id=cascade.cascade_id,
        cascade_digest=selection.cascade_digest,
        from_level=rule.from_level,
        to_level=rule.to_level,
        server_sent_set_digest=server_sent_set.content_digest,
        input_set_digest=input_set.content_digest,
        rule_digest=selection.rule_digest,
        external_proposal_digest=selection.proposal_digest,
        audit_nonce_commitment=expected_audit_nonce_commitment,
        audit_nonce=audit_nonce,
        output_set_digest=promoted_set.content_digest,
        counts_by_outcome=dict(summary.counts_by_outcome),
        missing_input_count=selection.missing_count,
        incomplete_estimates_count=selection.incomplete_count,
        scientific_rejections_count=summary.scientific_rejections_count,
        infrastructure_failed_count=summary.infrastructure_failed_count,
        unevaluated_count=len(selection.requeued_ids),
        primary_promoted_count=len(primary),
        requested_audit_count=selection.requested_audit_count,
        audit_promoted_count=len(audit),
        promoting_stage_key=promoting_stage_key,
        promoting_attempt_id=promoting_attempt_id,
        promoting_stage_output_digest=promoting_stage_output_digest,
        stage_output_is_candidate_set=stage_output_is_candidate_set,
        recomputation_sample_digest=recomputation_sample_digest(sample),
        recomputation_sampled_count=len(sample.candidate_ids),
        recomputation_set_digest=None if recomputed_set is None else recomputed_set.content_digest,
        recomputation_attempt_id=recomputation_attempt_id,
        estimated_next_level_cost_cents=cost_cents,
        unspent_level_cents=unspent_cents,
        record_digest="0" * 64,
    )
    return PromotionResult(
        record=draft.model_copy(update={"record_digest": _record_digest(draft)}),
        promoted_set=promoted_set,
        primary_candidate_ids=tuple(row.candidate_id for row in primary),
        audit_candidate_ids=tuple(row.candidate_id for row in audit),
        requeued_candidate_ids=selection.requeued_ids,
        spent_cents=cost_cents,
        unspent_cents=unspent_cents,
    )


def replay_promotion_from_bytes(
    cascade: CascadeSpec,
    rule: PromotionRule,
    raw_candidate_set_bytes: bytes | str,
    *,
    raw_server_sent_set_bytes: bytes | str,
    promoting_stage_key: str,
    promoting_attempt_id: str,
    promoting_stage_output_digest: str,
    audit_nonce: str,
    expected_audit_nonce_commitment: str,
    stage_output_is_candidate_set: bool = True,
    raw_recomputed_set_bytes: bytes | str | None = None,
    recomputation_attempt_id: str | None = None,
    expected_input_set_digest: str | None = None,
    expected_promotion_id: str | None = None,
    external_proposed_ids: Sequence[str] | None = None,
    output_set_id: str | None = None,
) -> PromotionResult:
    """Repeat a promotion from stored canonical candidate-set bytes, verifying them first.

    The original ``PromotionRecord`` reveals the nonce. ``expected_audit_nonce_commitment`` must be
    the value stored at admission, never the record's own, or a forged record would replay cleanly.
    """
    return execute_promotion(
        cascade,
        rule,
        deserialize_candidate_set(raw_candidate_set_bytes),
        server_sent_set=deserialize_candidate_set(raw_server_sent_set_bytes),
        promoting_stage_key=promoting_stage_key,
        promoting_attempt_id=promoting_attempt_id,
        promoting_stage_output_digest=promoting_stage_output_digest,
        audit_nonce=audit_nonce,
        expected_audit_nonce_commitment=expected_audit_nonce_commitment,
        stage_output_is_candidate_set=stage_output_is_candidate_set,
        recomputed_set=(
            None
            if raw_recomputed_set_bytes is None
            else deserialize_candidate_set(raw_recomputed_set_bytes)
        ),
        recomputation_attempt_id=recomputation_attempt_id,
        expected_input_set_digest=expected_input_set_digest,
        expected_promotion_id=expected_promotion_id,
        external_proposed_ids=external_proposed_ids,
        output_set_id=output_set_id,
    )


@dataclass(frozen=True)
class _Selection:
    """Everything a promotion decides before it looks at the recomputed sample."""

    cascade_digest: str
    rule_digest: str
    proposal_digest: str | None
    identity: str
    from_level: FidelityLevel
    to_level: FidelityLevel
    missing_count: int
    incomplete_count: int
    requeued_ids: tuple[str, ...]
    primary: list[CandidateRow]
    audit: list[CandidateRow]
    requested_audit_count: int
    sample: RecomputationSample


class _Sampler:
    """Seeded sampling that nobody can predict or steer without the audit nonce."""

    def __init__(
        self, rule: PromotionRule, input_set: CandidateSet, locked_rule_digest: str, nonce: str
    ) -> None:
        # Every part has a fixed alphabet without ":", so the joined text is unambiguous.
        self._context = f"{rule.seed}:{input_set.content_digest}:{locked_rule_digest}:{nonce}"

    def key(self, purpose: str, candidate_id: str) -> tuple[str, str]:
        """Return a candidate's sort key in the random order used for one purpose."""
        seed = _sha256(f"tessera:cascade-{purpose}:v1:{self._context}")
        return _sha256(f"{seed}:{candidate_id}"), candidate_id

    def draw(self, purpose: str, rows: Collection[CandidateRow], count: int) -> list[CandidateRow]:
        """Return ``count`` rows chosen by a separate random order per purpose, sorted by id."""
        drawn = sorted(rows, key=lambda row: self.key(purpose, row.candidate_id))[:count]
        return sorted(drawn, key=lambda row: row.candidate_id)


def _select(
    cascade: CascadeSpec,
    rule: PromotionRule,
    input_set: CandidateSet,
    *,
    server_sent_set: CandidateSet,
    audit_nonce: str,
    expected_audit_nonce_commitment: str,
    expected_input_set_digest: str | None,
    expected_promotion_id: str | None,
    external_proposed_ids: Sequence[str] | None,
) -> _Selection:
    """Check the inputs, then choose the promoted rows and the recomputation sample."""
    locked_cascade_digest = cascade_digest(cascade)
    verify_audit_nonce(
        audit_nonce,
        expected_audit_nonce_commitment,
        cascade_digest=locked_cascade_digest,
        from_level=rule.from_level,
        to_level=rule.to_level,
    )
    # Compare digests, not models: the digest is what seeds sampling and identifies the rule.
    locked_rule_digest = rule_digest(rule)
    if locked_rule_digest not in {rule_digest(locked) for locked in cascade.rules}:
        raise CascadePromotionError("rule is not one of the cascade's locked rules")
    from_level = _find_level(cascade, rule.from_level)
    to_level = _find_level(cascade, rule.to_level)
    if input_set.level_id != rule.from_level:
        raise CascadePromotionError(
            f"input set is for level {input_set.level_id!r}, not {rule.from_level!r}"
        )
    _check_stage(input_set.stage_key, "input set stage", from_level)
    if problem := _rule_problem(rule, from_level):
        raise CascadePromotionError(problem)
    verify_candidate_set(input_set, expected_digest=expected_input_set_digest)
    verify_candidate_set(server_sent_set)
    for row in server_sent_set.rows:
        if row.outcome != "not_evaluated" or row.estimates:
            raise CascadePromotionError(
                f"server_sent_set already has results for candidate {row.candidate_id!r}; every "
                "sent row must be 'not_evaluated' without estimates"
            )
    verify_candidate_identity(server_sent_set, input_set)
    if len(server_sent_set.rows) > from_level.max_candidates:
        raise LevelCapExceededError(
            f"the stage was sent {len(server_sent_set.rows)} candidates, over the "
            f"{from_level.max_candidates} candidate cap of level {from_level.level_id!r}"
        )
    # Every attempt costs money, whatever its outcome; only unevaluated rows are free.
    attempted_count = sum(row.outcome != "not_evaluated" for row in input_set.rows)
    source_cost_cents = attempted_count * from_level.unit_cost_cents
    if source_cost_cents > from_level.max_cents:
        raise LevelCapExceededError(
            f"input set cost {source_cost_cents} cents, over the {from_level.max_cents} cent cap "
            f"of level {from_level.level_id!r}"
        )
    rows = _rows_for_every_input(server_sent_set, input_set)
    missing = rows[len(input_set.rows) :]
    if missing and rule.on_missing == "block":
        raise CascadePromotionError(
            f"input set is missing {len(missing)} candidates, including "
            f"{min(row.candidate_id for row in missing)!r}"
        )
    required = _required_quantities(rule)
    incomplete = [
        row for row in rows if row.outcome == "evaluated" and required - row.estimates.keys()
    ]
    requeued_ids = _check_unevaluated(rule, rows, incomplete)

    proposed_ids = _checked_proposal(rule, external_proposed_ids)
    proposal_digest = _proposal_digest(proposed_ids)
    identity = _promotion_identity(
        locked_cascade_digest,
        server_sent_set.content_digest,
        input_set.content_digest,
        locked_rule_digest,
        proposal_digest,
        expected_audit_nonce_commitment,
    )
    promotion_id = f"promotion-{identity}"
    if expected_promotion_id is not None and promotion_id != expected_promotion_id:
        raise CascadePromotionError(
            f"another submission was already made under this nonce commitment: expected "
            f"{expected_promotion_id!r}, but this one is {promotion_id!r}"
        )
    sampler = _Sampler(rule, input_set, locked_rule_digest, audit_nonce)
    primary, omitted, pareto_ranks = _select_primary(rule, from_level, rows, sampler, proposed_ids)
    unavailable_ids = {row.candidate_id for row in primary}.union(requeued_ids)
    pool = [row for row in rows if row.candidate_id not in unavailable_ids]
    requested_audit_count, audit = _select_audit(rule, to_level, pool, sampler, len(primary))

    promoted_count = len(primary) + len(audit)
    cost_cents = promoted_count * to_level.unit_cost_cents
    if promoted_count > to_level.max_candidates:
        raise LevelCapExceededError(
            f"promoting {promoted_count} candidates exceeds the {to_level.max_candidates} "
            f"candidate cap of level {to_level.level_id!r}"
        )
    if cost_cents > to_level.max_cents:
        raise LevelCapExceededError(
            f"promotion costs {cost_cents} cents, over the {to_level.max_cents} cent cap of "
            f"level {to_level.level_id!r}"
        )

    def draw(stratum: str, members: list[CandidateRow], basis_points: int) -> tuple[str, ...]:
        count = _share(len(members), basis_points)
        drawn = sampler.draw(f"recompute-{stratum}", members, count)
        return tuple(row.candidate_id for row in drawn)

    def having(*outcomes: CandidateOutcome) -> list[CandidateRow]:
        return [row for row in rows if row.outcome in outcomes]

    sample = RecomputationSample(
        promotion_id=promotion_id,
        server_sent_set_digest=server_sent_set.content_digest,
        input_set_digest=input_set.content_digest,
        tie_band=_tie_band_ids(rule, from_level, rows, primary, omitted, pareto_ranks),
        promoted=draw("promoted", [*primary, *audit], RECOMPUTED_PROMOTED_BPS),
        scientifically_rejected=draw(
            "rejected", having(*SCIENTIFIC_REJECTION_OUTCOMES), RECOMPUTED_REJECTED_BPS
        ),
        infrastructure_failed=draw(
            "infrastructure-failed", having("infrastructure_failed"), RECOMPUTED_UNEVALUATED_BPS
        ),
        not_evaluated=draw("not-evaluated", having("not_evaluated"), RECOMPUTED_UNEVALUATED_BPS),
        incomplete_estimates=draw("incomplete-estimates", incomplete, RECOMPUTED_UNEVALUATED_BPS),
    )
    return _Selection(
        cascade_digest=locked_cascade_digest,
        rule_digest=locked_rule_digest,
        proposal_digest=proposal_digest,
        identity=identity,
        from_level=from_level,
        to_level=to_level,
        missing_count=len(missing),
        incomplete_count=len(incomplete),
        requeued_ids=requeued_ids,
        primary=primary,
        audit=audit,
        requested_audit_count=requested_audit_count,
        sample=sample,
    )


def _tie_band_ids(
    rule: PromotionRule,
    from_level: FidelityLevel,
    rows: list[CandidateRow],
    primary: list[CandidateRow],
    omitted: list[CandidateRow],
    pareto_ranks: Mapping[str, tuple[int, float]],
) -> tuple[str, ...]:
    """Return every evaluated row near a constraint threshold or a rank cut, sorted by id.

    ``omitted`` holds the eligible rows that ranked below ``primary``; without any, there is no rank
    cut. ``select_recomputation_sample`` defines what counts as near.
    """

    def band(name: str) -> Fraction:
        return _exact(rule.recomputation_tie_band.get(name, 0.0))

    near: set[str] = set()
    for constraint in rule.constraints:
        name, threshold = constraint.quantity, _exact(constraint.threshold)
        near.update(
            row.candidate_id
            for row in rows
            if row.outcome == "evaluated"
            and name in row.estimates
            and abs(_exact(row.estimates[name].value) - threshold) <= band(name)
        )
    if not omitted:
        return tuple(sorted(near))

    bands = [band(name) for name in rule.objective_quantities]
    # Smaller is better on every axis, as in the ranking.
    signs = {item.quantity: -1 if item.higher_is_better else 1 for item in from_level.estimates}
    points = {
        row.candidate_id: tuple(
            signs[name] * _exact(row.estimates[name].value) for name in rule.objective_quantities
        )
        for row in chain(primary, omitted)
    }
    cuts = [(primary, omitted)]
    if rule.method == "diverse_top_k" and rule.diversity_group_key is not None:
        groups: dict[str | None, tuple[list[CandidateRow], list[CandidateRow]]] = {}
        for side, members in enumerate((primary, omitted)):
            for row in members:
                group = row.group_keys.get(rule.diversity_group_key)
                groups.setdefault(group, ([], []))[side].append(row)
        cuts += [(chosen, left_out) for chosen, left_out in groups.values() if chosen and left_out]
    for chosen, left_out in cuts:
        edges = [points[row.candidate_id] for row in (chosen[-1], left_out[0])]
        near.update(
            row.candidate_id
            for row in chain(chosen, left_out)
            if any(_within(points[row.candidate_id], edge, bands) for edge in edges)
        )
    if rule.method == "pareto_rank" and any(bands):
        near |= _pareto_contested(points, pareto_ranks, len(primary), bands)
    return tuple(sorted(near))


def _within(first: _Point, second: _Point, bands: Sequence[Fraction]) -> bool:
    return all(abs(a - b) <= band for a, b, band in zip(first, second, bands, strict=True))


def _pareto_contested(
    points: Mapping[str, _Point],
    ranks: Mapping[str, tuple[int, float]],
    quota: int,
    bands: Sequence[Fraction],
) -> set[str]:
    """Return every candidate whose selection could change if it alone moved within the bands.

    ``points`` is in rank order, so its first ``quota`` candidates are the selected ones, and at
    least one more follows. Smaller coordinates are better. ``ranks`` holds ``_pareto_order`` keys.

    A row's front depends only on the rows that dominate it, so it is worst when the row is worsened
    by the whole band on every axis, and best when it is improved by it. Moving a row can also
    change the front of a row that it dominates, by one. That is enough to bound which rows could
    rank ahead of it. The bounds never miss a possible change, but they can include a row that
    could not change. Only the front with the last selected row and its two neighbors matter.
    """
    names = list(points)
    selected, omitted = names[:quota], names[quota:]
    front_of = {name: ranks[name][0] for name in names}
    cut = front_of[selected[-1]]
    before, inside, after = (
        [name for name in names if front_of[name] == index] for index in (cut - 1, cut, cut + 1)
    )
    slots = sum(front_of[name] == cut for name in selected)
    is_split = len(inside) > slots
    better, worse = (
        {
            name: tuple(value + sign * band for value, band in zip(point, bands, strict=True))
            for name, point in points.items()
        }
        for sign in (-1, 1)
    )

    def rising(movers: list[str], front: list[str]) -> set[str]:
        """Return the movers that no row of a front dominates once they are improved."""
        masks = _no_larger([better[name] for name in movers], [points[name] for name in front])
        # Rows of one front never dominate each other, so an equal row is then the only match.
        equal = {points[name] for name in front}
        return {
            name
            for name, mask in zip(movers, masks, strict=True)
            if not mask or better[name] in equal
        }

    def falling(movers: list[str], front: list[str]) -> set[str]:
        """Return the movers that another row of a front equals or dominates once worsened."""
        places = {name: place for place, name in enumerate(front)}
        masks = _no_larger([worse[name] for name in movers], [points[name] for name in front])
        return {
            name
            for name, mask in zip(movers, masks, strict=True)
            if mask & ~(1 << places[name] if name in places else 0)
        }

    def releasing(movers: list[str], front: list[str], limit: int = 0) -> set[str]:
        """Return the movers that, once worsened, stop dominating over ``limit`` rows of a front."""
        members = [_negated(points[name]) for name in front]
        equal = Counter(points[name] for name in front)
        now = _no_larger([_negated(points[name]) for name in movers], members)
        later = _no_larger([_negated(worse[name]) for name in movers], members)
        return {
            name
            for name, first, second in zip(movers, now, later, strict=True)
            if (first & ~second).bit_count() + equal[worse[name]] > limit
        }

    # A row left out can win only by reaching the cut front, or a front before it.
    contested = rising([name for name in omitted if front_of[name] > cut], inside)
    if is_split and cut > 0:
        contested |= rising([name for name in omitted if front_of[name] == cut], before)

    # A selected row loses its place if it falls behind the cut front. A row of the next front may
    # be dominated by no row of the cut front except this one, so that front is checked as well.
    contested |= falling(selected, inside)
    contested |= falling([name for name in selected if front_of[name] == cut], after)
    # It can also lose if its front, as the move leaves it, holds more rows than there are places.
    lower = [name for name in selected if front_of[name] < cut and name not in contested]
    dropping = falling(lower, before)
    contested |= releasing([name for name in lower if name not in dropping], inside, slots)
    if not is_split:
        level = [name for name in selected if front_of[name] == cut and name not in contested]
        return contested | releasing([*level, *dropping], after)
    contested |= dropping

    # Within a split front crowding decides. A move that changes the front's members can change any
    # distance. Otherwise the row's own distance and those of its neighbors can be bounded.
    level = [name for name in inside if name not in contested]
    masks = _no_larger(
        [_negated(better[name]) for name in level], [_negated(points[name]) for name in inside]
    )
    places = {name: place for place, name in enumerate(inside)}
    contested.update(
        name for name, mask in zip(level, masks, strict=True) if mask & ~(1 << places[name])
    )
    contested |= releasing([name for name in level if name not in contested], after)
    level = [name for name in level if name not in contested]
    distances = {name: -ranks[name][1] for name in inside}
    return contested | _crowding_contested(points, distances, level, set(selected), slots, bands)


def _crowding_contested(
    points: Mapping[str, _Point],
    distances: Mapping[str, float],
    movers: list[str],
    selected: Collection[str],
    slots: int,
    bands: Sequence[Fraction],
) -> set[str]:
    """Return the movers whose crowding distance could cross the cut inside a split front.

    ``distances`` covers the whole front, of which ``slots`` rows are selected. No mover may share
    its point with another row or be able to change the front's other members.
    """
    copies = Counter(points[name] for name in distances)
    axes = []
    for axis in range(len(bands)):
        coordinates = sorted(point[axis] for point in copies)
        axes.append((coordinates, [float(value) / 2 for value in coordinates]))
    ordered = sorted(distances.values())
    # A row has two neighbors on each axis, and only its neighbors' distances change with it.
    slack = 2 * len(bands) * max(copies.values())

    def could_change(name: str) -> bool:
        least = most = 0.0
        for value, band, (coordinates, halves) in zip(points[name], bands, axes, strict=True):
            start = bisect_left(coordinates, value - band)
            stop = bisect_right(coordinates, value + band)
            at_end = start == 0 or stop == len(coordinates)
            if stop - start > 1:
                # The row can pass another. At an end that also changes which distance is infinite.
                if at_end:
                    return True
                most += (halves[stop] - halves[start - 1]) / (halves[-1] - halves[0])
            elif at_end:
                least = most = math.inf
            else:
                gap = (halves[stop] - halves[start - 1]) / (halves[-1] - halves[0])
                least, most = least + gap, most + gap
        if least == math.inf:
            return False  # Still a boundary point, as are the same other rows.
        if name in selected:
            others_ahead = len(ordered) - bisect_left(ordered, least) - 1
            return others_ahead + slack >= slots
        return len(ordered) - bisect_right(ordered, most) - slack < slots

    return {name for name in movers if could_change(name)}


def _negated(point: _Point) -> _Point:
    return tuple(-value for value in point)


def _no_larger(corners: Sequence[_Point], members: Sequence[_Point]) -> Iterator[int]:
    """Yield a bitset for each corner of the members that do not exceed it on any axis.

    Bit i stands for member i. The work grows with the number of corners times the number of
    members, whatever the values are, but whole machine words of members at a time. Batches bound
    how many bitsets are held at once.
    """
    if not members:
        yield from (0 for _ in corners)
        return
    axes = []
    for axis in range(len(members[0])):
        by_value = sorted(range(len(members)), key=lambda index: members[index][axis])
        axes.append((by_value, [members[index][axis] for index in by_value]))
    for start in range(0, len(corners), _PARETO_BATCH):
        batch = corners[start : start + _PARETO_BATCH]
        masks = [-1] * len(batch)
        for axis, (by_value, values) in enumerate(axes):
            seen = bytearray(len(members) // 8 + 1)
            done = mask = 0
            for count, place in sorted(
                (bisect_right(values, corner[axis]), place) for place, corner in enumerate(batch)
            ):
                if count > done:
                    for index in by_value[done:count]:
                        seen[index >> 3] |= 1 << (index & 7)
                    done, mask = count, int.from_bytes(seen, "little")
                masks[place] &= mask
        yield from masks


def _contradiction(
    level: FidelityLevel, original: CandidateRow, repeated: CandidateRow
) -> str | None:
    """Explain how a recomputed row contradicts the original, or return None if they agree."""
    if original.outcome in UNEVALUATED_OUTCOMES and repeated.outcome in UNEVALUATED_OUTCOMES:
        return None
    if original.outcome != repeated.outcome:
        return f"changed outcome from {original.outcome!r} to {repeated.outcome!r}"
    if original.outcome != "evaluated":
        return None
    for spec in level.estimates:
        first = original.estimates.get(spec.quantity)
        second = repeated.estimates.get(spec.quantity)
        if first is None and second is None:
            continue
        if first is None or second is None:
            return f"reports {spec.quantity!r} in only one of the two runs"
        if first.unit != second.unit:
            return f"changed the unit of {spec.quantity!r}"
        if abs(_exact(first.value) - _exact(second.value)) > _exact(spec.replay_tolerance):
            return (
                f"changed {spec.quantity!r} from {first.value!r} to {second.value!r}, beyond the "
                f"tolerance of {spec.replay_tolerance!r}"
            )
    return None


def _check_stage(stage_key: str, name: str, level: FidelityLevel) -> None:
    if stage_key != level.stage_key:
        raise CascadePromotionError(
            f"{name} is {stage_key!r}, but level {level.level_id!r} runs in stage "
            f"{level.stage_key!r}"
        )


def _check_stage_output(digest: str, input_set: CandidateSet, *, is_candidate_set: bool) -> None:
    """Bind the attempt's recorded output digest to the input set when it should match."""
    if not _is_digest(digest):
        raise CascadePromotionError(
            "promoting_stage_output_digest must be a lowercase SHA-256 digest"
        )
    if not isinstance(is_candidate_set, bool):
        raise CascadePromotionError("stage_output_is_candidate_set must be a boolean")
    if (
        is_candidate_set
        and digest != input_set.content_digest
        and digest != hashlib.sha256(serialize_candidate_set(input_set)).hexdigest()
    ):
        raise CascadePromotionError("promoting_stage_output_digest does not match the input set")


def _promotion_identity(
    cascade: str,
    server_sent_set: str,
    input_set: str,
    rule: str,
    external_proposal: str | None,
    audit_nonce_commitment: str,
) -> str:
    """Digest everything that determines which candidates a promotion selects."""
    return compute_digest(
        {
            "cascade_digest": cascade,
            "server_sent_set_digest": server_sent_set,
            "input_set_digest": input_set,
            "rule_digest": rule,
            "external_proposal_digest": external_proposal,
            "audit_nonce_commitment": audit_nonce_commitment,
        }
    )


def _record_digest(record: PromotionRecord) -> str:
    return compute_digest(record.model_dump(mode="json", exclude={"record_digest"}))


def _checked_name(value: str, name: str) -> str:
    """Normalize a caller's identifier, keeping pydantic errors out of the promotion contract."""
    if not isinstance(value, str):
        raise CascadePromotionError(f"{name} must be a string, not {type(value).__name__}")
    try:
        return _NAME.validate_python(value)
    except ValidationError as error:
        raise CascadePromotionError(f"{name} must have 1 to 200 non-blank characters") from error


def _require_cents(value: int, name: str) -> None:
    # Comparisons with NaN are always false, so a float could slip past every budget check.
    if not isinstance(value, int) or isinstance(value, bool) or value < 0:
        raise CascadeAdmissionError(f"{name} must be a non-negative integer, not {value!r}")


def _validate_rule_admission(
    rule: PromotionRule,
    from_level: FidelityLevel,
    to_level: FidelityLevel,
    final_stage_keys: Collection[str],
) -> None:
    if from_level.rank >= to_level.rank:
        raise CascadeAdmissionError(
            f"rule must promote to a higher rank: {rule.from_level!r} to {rule.to_level!r}"
        )
    if from_level.stage_key in final_stage_keys:
        raise CascadeAdmissionError(
            f"final stage {from_level.stage_key!r} cannot feed another level"
        )
    if problem := _rule_problem(rule, from_level):
        raise CascadeAdmissionError(problem)
    # Without reserved room, a full primary selection would silently crowd out the audit arm.
    reserve = max(1, rule.audit_min_candidates) if rule.audit_fraction > 0 else 0
    needed = rule.quota + reserve
    label = f"quota {rule.quota}" + (f" plus audit reserve {reserve}" if reserve else "")
    if needed > to_level.max_candidates:
        raise CascadeAdmissionError(
            f"{label} exceeds the {to_level.max_candidates} candidate cap of level "
            f"{to_level.level_id!r}"
        )
    needed_cents = needed * to_level.unit_cost_cents
    if needed_cents > to_level.max_cents:
        raise CascadeAdmissionError(
            f"{label} costs {needed_cents} cents, over the {to_level.max_cents} cent cap of "
            f"level {to_level.level_id!r}"
        )


def _rule_problem(rule: PromotionRule, from_level: FidelityLevel) -> str | None:
    """Explain why a rule cannot be applied to its source level, or return None."""
    objective_count = len(rule.objective_quantities)
    if rule.method == "threshold" and not rule.constraints:
        return "threshold requires at least one constraint"
    if rule.method == "threshold" and objective_count:
        return "threshold does not rank, so it accepts no objective quantities"
    if rule.method in ("top_k", "diverse_top_k") and objective_count != 1:
        return f"{rule.method} requires exactly one objective quantity"
    if rule.method == "pareto_rank" and objective_count < 1:
        return "pareto_rank requires at least one objective quantity"
    if rule.method == "diverse_top_k" and rule.diversity_group_key is None:
        return "diverse_top_k requires a diversity_group_key"
    unknown = _required_quantities(rule) - {item.quantity for item in from_level.estimates}
    if unknown:
        return f"level {from_level.level_id!r} does not estimate {sorted(unknown)}"
    if unused := rule.recomputation_tie_band.keys() - _required_quantities(rule):
        return f"recomputation_tie_band names {sorted(unused)}, which the rule does not use"
    return None


def _required_quantities(rule: PromotionRule) -> set[str]:
    return {item.quantity for item in rule.constraints} | set(rule.objective_quantities)


def _find_level(cascade: CascadeSpec, level_id: str) -> FidelityLevel:
    for level in cascade.levels:
        if level.level_id == level_id:
            return level
    raise CascadePromotionError(f"cascade has no level {level_id!r}")


def _rows_for_every_input(
    server_sent_set: CandidateSet, input_set: CandidateSet
) -> list[CandidateRow]:
    """Return the input rows, then a ``not_evaluated`` row for each sent candidate without one."""
    present = {row.candidate_id for row in input_set.rows}
    return [
        *input_set.rows,
        *(
            _unevaluated_row(row, is_audit_arm=row.is_audit_arm)
            for row in server_sent_set.rows
            if row.candidate_id not in present
        ),
    ]


def _check_unevaluated(
    rule: PromotionRule, rows: list[CandidateRow], incomplete: list[CandidateRow]
) -> tuple[str, ...]:
    """Return every input without a usable evaluation, refusing more than the rule allows."""
    unevaluated = {row.candidate_id for row in rows if row.outcome in UNEVALUATED_OUTCOMES}
    requeued = tuple(sorted(unevaluated.union(row.candidate_id for row in incomplete)))
    if len(requeued) > len(rows) * _exact(rule.max_unevaluated_fraction):
        raise UnevaluatedFractionExceededError(
            f"{len(requeued)} of {len(rows)} inputs have no usable evaluation, over the limit of "
            f"{decimal_string(rule.max_unevaluated_fraction)}",
            requeued,
        )
    return requeued


def _checked_proposal(rule: PromotionRule, proposed_ids: Sequence[str] | None) -> list[str] | None:
    """Return the ordered proposal, which must be present exactly when the method needs one."""
    if rule.method != "external_proposal":
        if proposed_ids is not None:
            raise ExternalProposalError(
                f"method {rule.method!r} does not accept proposed candidates"
            )
        return None
    if proposed_ids is None:
        raise ExternalProposalError("external_proposal requires proposed candidate ids")
    ids = list_ids(proposed_ids, "proposed candidate ids", ExternalProposalError)
    # The order is part of the promotion's identity, and a set has no reproducible order.
    if not isinstance(proposed_ids, Sequence):
        raise ExternalProposalError("proposed candidate ids must be an ordered sequence")
    return ids


def _proposal_digest(proposed_ids: list[str] | None) -> str | None:
    if proposed_ids is None:
        return None
    return compute_digest({"external_proposed_ids": proposed_ids})


def _select_primary(
    rule: PromotionRule,
    from_level: FidelityLevel,
    rows: list[CandidateRow],
    sampler: _Sampler,
    proposed_ids: list[str] | None,
) -> tuple[list[CandidateRow], list[CandidateRow], dict[str, tuple[int, float]]]:
    """Return the selected rows and the eligible rows that ranked below them, both in rank order.

    The second list is empty when no reported value ranks the rows. For ``pareto_rank`` the third
    value maps each eligible candidate to its ``_pareto_order`` key; otherwise it is empty.
    """
    _check_units(rule, from_level, rows)
    if proposed_ids is not None:
        return _select_external(rule, rows, proposed_ids), [], {}

    directions = {item.quantity: item.higher_is_better for item in from_level.estimates}

    def objective(row: CandidateRow) -> tuple[float, ...]:
        """Orient every objective so that smaller is better."""
        return tuple(
            -row.estimates[name].value if directions[name] else row.estimates[name].value
            for name in rule.objective_quantities
        )

    def tie_key(row: CandidateRow) -> tuple[str, str]:
        if rule.tie_break == "content_digest_asc":
            return row.content_digest, row.candidate_id
        if rule.tie_break == "seeded_random":
            return sampler.key("tie-break", row.candidate_id)
        return row.candidate_id, row.candidate_id

    eligible = _eligible_rows(rule, rows)
    ranks: dict[str, tuple[int, float]] = {}
    if rule.method == "pareto_rank":
        order = _pareto_order({objective(row) for row in eligible})
        ranks = {row.candidate_id: order[objective(row)] for row in eligible}
        ranked = sorted(eligible, key=lambda row: (ranks[row.candidate_id], tie_key(row)))
    elif rule.method == "threshold":
        ranked = sorted(eligible, key=tie_key)
    else:
        ranked = sorted(eligible, key=lambda row: (objective(row), tie_key(row)))
    if rule.method == "diverse_top_k" and rule.diversity_group_key is not None:
        ranked = _round_robin(ranked, rule.diversity_group_key)
    omitted = [] if rule.method == "threshold" else ranked[rule.quota :]
    return ranked[: rule.quota], omitted, ranks


def _check_units(rule: PromotionRule, from_level: FidelityLevel, rows: list[CandidateRow]) -> None:
    """Refuse to compare values whose unit differs from the level's declaration."""
    required = _required_quantities(rule)
    units = {item.quantity: item.unit for item in from_level.estimates if item.quantity in required}
    for row in rows:
        if row.outcome != "evaluated":
            continue
        for quantity, unit in units.items():
            estimate = row.estimates.get(quantity)
            if estimate is not None and estimate.unit != unit:
                raise CascadePromotionError(
                    f"candidate {row.candidate_id!r} reports {quantity!r} in "
                    f"{estimate.unit!r}, but the level declares {unit!r}"
                )


def _eligible_rows(rule: PromotionRule, rows: list[CandidateRow]) -> list[CandidateRow]:
    """Return evaluated rows that have every required estimate and satisfy all constraints."""
    required = _required_quantities(rule)
    eligible = []
    for row in rows:
        if row.outcome != "evaluated":
            continue
        if absent := required - row.estimates.keys():
            if rule.on_missing == "block":
                raise CascadePromotionError(
                    f"evaluated candidate {row.candidate_id!r} has no estimate for {sorted(absent)}"
                )
            continue
        if _satisfies_constraints(rule, row):
            eligible.append(row)
    return eligible


def _satisfies_constraints(rule: PromotionRule, row: CandidateRow) -> bool:
    """Check a row that is known to have every required estimate."""
    for constraint in rule.constraints:
        value, threshold = row.estimates[constraint.quantity].value, constraint.threshold
        if constraint.operator == "ge":
            satisfied = value >= threshold
        elif constraint.operator == "gt":
            satisfied = value > threshold
        elif constraint.operator == "le":
            satisfied = value <= threshold
        else:
            satisfied = value < threshold
        if not satisfied:
            return False
    return True


def _select_external(
    rule: PromotionRule, rows: list[CandidateRow], proposed_ids: list[str]
) -> list[CandidateRow]:
    """Check an external selection against quota, membership, outcome, estimates and constraints."""
    if len(set(proposed_ids)) != len(proposed_ids):
        raise ExternalProposalError("proposed candidate ids must be unique")
    if len(proposed_ids) > rule.quota:
        raise ExternalProposalError(
            f"{len(proposed_ids)} proposed candidates exceed the quota of {rule.quota}"
        )
    required = _required_quantities(rule)
    rows_by_id = {row.candidate_id: row for row in rows}
    selected = []
    for candidate_id in proposed_ids:
        row = rows_by_id.get(candidate_id)
        if row is None:
            raise ExternalProposalError(f"proposed candidate {candidate_id!r} is not in the set")
        if row.outcome != "evaluated":
            raise ExternalProposalError(
                f"proposed candidate {candidate_id!r} has outcome {row.outcome!r}"
            )
        if absent := required - row.estimates.keys():
            raise ExternalProposalError(
                f"proposed candidate {candidate_id!r} has no estimate for {sorted(absent)}"
            )
        if not _satisfies_constraints(rule, row):
            raise ExternalProposalError(
                f"proposed candidate {candidate_id!r} does not satisfy the rule's constraints"
            )
        selected.append(row)
    return selected


def _round_robin(ranked: Iterable[CandidateRow], group_key: str) -> list[CandidateRow]:
    """Take one row per group in turn, visiting groups in order of their best-ranked row."""
    # None collects rows without the key, and cannot collide with any real group name.
    group_orders: dict[str | None, int] = {}
    group_sizes: Counter[str | None] = Counter()
    turns: list[tuple[int, int, CandidateRow]] = []
    for row in ranked:
        group = row.group_keys.get(group_key)
        turns.append((group_sizes[group], group_orders.setdefault(group, len(group_orders)), row))
        group_sizes[group] += 1
    # Sorting avoids visiting exhausted groups, which is quadratic when group sizes are uneven.
    turns.sort(key=lambda turn: turn[:2])
    return [row for _, _, row in turns]


def _pareto_order(
    points: Collection[tuple[float, ...]],
) -> dict[tuple[float, ...], tuple[int, float]]:
    """Map each distinct point to a sort key of front index, then descending crowding distance.

    Smaller coordinates are better. Working on distinct points gives candidates with equal
    objectives the same key, leaving the tie-break policy to separate them.
    """
    # In lexicographic order a point can only be dominated by an earlier one. Being dominated by
    # front k implies being dominated by front k - 1, so the right front can be bisected.
    ordered = sorted(points)
    many_objectives = bool(ordered) and len(ordered[0]) > 3
    fronts = _bitset_fronts(ordered) if many_objectives else _staircase_fronts(ordered)
    return {
        point: (index, -distance)
        for index, front in enumerate(fronts)
        for point, distance in _crowding_distances(front).items()
    }


def _staircase_fronts(ordered: list[tuple[float, ...]]) -> list[list[tuple[float, ...]]]:
    """Split lexicographically sorted points with at most three objectives into fronts."""
    fronts: list[_Front] = []
    for point in ordered:
        low, high = 0, len(fronts)
        while low < high:
            middle = (low + high) // 2
            if fronts[middle].dominates(point):
                low = middle + 1
            else:
                high = middle
        if low == len(fronts):
            fronts.append(_Front())
        fronts[low].add(point)
    return [front.points for front in fronts]


def _bitset_fronts(ordered: list[tuple[float, ...]]) -> list[list[tuple[float, ...]]]:
    """Split lexicographically sorted points with any number of objectives into fronts.

    Bit i of an integer stands for point i. A point's dominators are the earlier points that are
    no worse on any later axis, found by intersecting one bitset per axis. The work still grows
    with the square of the number of points, but whole machine words of points at a time. Batches
    bound how many bitsets are held at once.
    """
    axes = [
        sorted(range(len(ordered)), key=lambda index: ordered[index][axis])
        for axis in range(1, len(ordered[0]))
    ]
    fronts: list[list[tuple[float, ...]]] = []
    members: list[int] = []
    for start in range(0, len(ordered), _PARETO_BATCH):
        stop = min(start + _PARETO_BATCH, len(ordered))
        dominators = [(1 << index) - 1 for index in range(start, stop)]
        for axis, by_value in enumerate(axes, start=1):
            seen = bytearray(stop // 8 + 1)
            earlier = (index for index in by_value if index < stop)
            for _, group in groupby(earlier, key=lambda index: ordered[index][axis]):
                # Mark the whole group first, because equal values are no worse than each other.
                equal = list(group)
                for index in equal:
                    seen[index >> 3] |= 1 << (index & 7)
                current = [index for index in equal if index >= start]
                if current:
                    no_worse = int.from_bytes(seen, "little")
                    for index in current:
                        dominators[index - start] &= no_worse
        for index, dominating in enumerate(dominators, start=start):
            low = bisect_left(members, True, key=lambda front: not front & dominating)
            if low == len(fronts):
                fronts.append([])
                members.append(0)
            fronts[low].append(ordered[index])
            members[low] |= 1 << index
    return fronts


class _Front:
    """One non-dominated front of at most three objectives, filled in lexicographic order.

    An earlier point never has a larger first coordinate, so only the others decide dominance. A
    staircase of the best remaining pairs, with the first value rising and the second falling,
    answers that by bisection.
    """

    def __init__(self) -> None:
        self.points: list[tuple[float, ...]] = []
        self._stairs: list[tuple[float, float]] = []

    def dominates(self, point: tuple[float, ...]) -> bool:
        """Report whether any member dominates a lexicographically later point."""
        second, third = self._tail(point)
        index = bisect_right(self._stairs, (second, math.inf)) - 1
        return index >= 0 and self._stairs[index][1] <= third

    def add(self, point: tuple[float, ...]) -> None:
        """Add a point that this front does not dominate."""
        self.points.append(point)
        tail = self._tail(point)
        start = end = bisect_left(self._stairs, tail)
        while end < len(self._stairs) and self._stairs[end][1] >= tail[1]:
            end += 1
        self._stairs[start:end] = [tail]

    @staticmethod
    def _tail(point: tuple[float, ...]) -> tuple[float, float]:
        """Return the second and third coordinates, padding absent ones with zero."""
        return (
            point[1] if len(point) > 1 else 0.0,
            point[2] if len(point) > 2 else 0.0,
        )


def _crowding_distances(front: list[tuple[float, ...]]) -> dict[tuple[float, ...], float]:
    """Return each point's summed, normalized neighbor gap; boundary points are infinite."""
    distances = dict.fromkeys(front, 0.0)
    for axis in range(len(front[0])):
        ordered = sorted(front, key=lambda point: (point[axis], point))
        distances[ordered[0]] = distances[ordered[-1]] = math.inf
        # Halving first keeps differences between very large finite values from overflowing.
        halves = [point[axis] / 2 for point in ordered]
        span = halves[-1] - halves[0]
        if span == 0:
            continue
        for index in range(1, len(ordered) - 1):
            distances[ordered[index]] += (halves[index + 1] - halves[index - 1]) / span
    return distances


def _select_audit(
    rule: PromotionRule,
    to_level: FidelityLevel,
    pool: list[CandidateRow],
    sampler: _Sampler,
    primary_count: int,
) -> tuple[int, list[CandidateRow]]:
    """Sample a pool of passed-over candidates within what the destination caps still allow.

    Returns the count the rule asks for, before any limit, together with the sampled rows.
    """
    if rule.audit_fraction <= 0:
        return 0, []
    # Use the decimal the rule states: in binary floating point, 7% of 100 rounds up to 8.
    share = math.ceil(len(pool) * _exact(rule.audit_fraction))
    desired = max(rule.audit_min_candidates, share)
    limit = min(desired, len(pool), to_level.max_candidates - primary_count)
    if to_level.unit_cost_cents > 0:
        affordable = to_level.max_cents // to_level.unit_cost_cents
        limit = min(limit, affordable - primary_count)
    if limit <= 0:
        return desired, []
    return desired, sampler.draw("audit", pool, limit)


def _unevaluated_row(row: CandidateRow, *, is_audit_arm: bool) -> CandidateRow:
    """Carry a candidate's identity without its outcome or estimates, so levels never mix."""
    return CandidateRow(
        candidate_id=row.candidate_id,
        content_digest=row.content_digest,
        group_keys=dict(row.group_keys),
        parent_id=row.parent_id,
        outcome="not_evaluated",
        is_audit_arm=is_audit_arm,
    )


def _share(count: int, basis_points: int) -> int:
    """Return a share of a count, rounded up."""
    return -(-count * basis_points // 10_000)


def _sha256(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _is_digest(value: Any) -> bool:
    return isinstance(value, str) and _DIGEST.fullmatch(value) is not None


def _exact(value: float) -> Fraction:
    """Return the decimal that a float states, not the binary value that approximates it."""
    return Fraction(decimal_string(value))

"""Content-addressed per-candidate outcomes for multi-fidelity evaluation.

A candidate set keeps the truth about each candidate inside one batched stage. It is stored as
canonical JSON bytes and identified by a SHA-256 digest, so later selection can be replayed.
"""

import json
import math
from collections.abc import Collection, Iterable
from dataclasses import dataclass
from decimal import Decimal
from typing import Annotated, Any, Literal, Self, get_args

from pydantic import (
    AfterValidator,
    BaseModel,
    ConfigDict,
    Field,
    StrictBool,
    field_validator,
    model_validator,
)

from .models import NonBlank200, Sha256Digest
from .tool_registry_models import canonical_json_bytes

CandidateOutcome = Literal[
    "evaluated",
    "infeasible",
    "out_of_domain",
    "diverged",
    "not_converged",
    "infrastructure_failed",
    "not_evaluated",
]
ALL_CANDIDATE_OUTCOMES: tuple[CandidateOutcome, ...] = get_args(CandidateOutcome)

# These two say nothing about a candidate, so neither is a scientific rejection.
UNEVALUATED_OUTCOMES: frozenset[CandidateOutcome] = frozenset(
    {"infrastructure_failed", "not_evaluated"}
)
SCIENTIFIC_REJECTION_OUTCOMES: frozenset[CandidateOutcome] = frozenset(
    {"infeasible", "out_of_domain", "diverged", "not_converged"}
)

# Adding 0.0 turns -0.0 into 0.0. The two compare equal but serialize differently, so without this
# equal values could have different digests.
StrictFiniteFloat = Annotated[
    float, Field(strict=True, allow_inf_nan=False), AfterValidator(lambda value: value + 0.0)
]


class CandidateSetVerificationError(ValueError):
    """A candidate set does not match its digest or its declared inputs."""


class CandidateIdentityError(CandidateSetVerificationError):
    """A returned set does not descend from the sent set, or changes or adds a candidate."""

    code = "candidate_identity_changed"


class FidelityMixingError(ValueError):
    """Estimates from different fidelity levels were combined without a correction method."""

    code = "fidelity_mixed"


class CandidateEstimate(BaseModel):
    """One estimated quantity, always labelled with the fidelity level that produced it."""

    model_config = ConfigDict(extra="forbid")

    quantity: NonBlank200
    unit: NonBlank200
    level_id: NonBlank200
    value: StrictFiniteFloat
    uncertainty: Annotated[StrictFiniteFloat, Field(ge=0.0)] | None = None
    confidence_interval: tuple[StrictFiniteFloat, StrictFiniteFloat] | None = None

    @model_validator(mode="after")
    def _interval_is_ordered(self) -> Self:
        if self.confidence_interval is not None:
            low, high = self.confidence_interval
            if low > high:
                raise ValueError("confidence_interval low must not exceed high")
        return self


class CandidateRow(BaseModel):
    """The single outcome of one candidate at one fidelity level.

    ``is_audit_arm`` describes only the promotion that sent this candidate to the level. A stage
    returns it unchanged and a later promotion sets it afresh, so a candidate's earlier audit origin
    is found by following ``parent_set_digest``.
    """

    model_config = ConfigDict(extra="forbid")

    candidate_id: NonBlank200
    content_digest: Sha256Digest
    group_keys: dict[str, str] = Field(default_factory=dict)
    parent_id: str | None = None
    outcome: CandidateOutcome
    estimates: dict[str, CandidateEstimate] = Field(default_factory=dict)
    is_audit_arm: StrictBool = False

    @field_validator("group_keys")
    @classmethod
    def _group_names_are_trimmed(cls, group_keys: dict[str, str]) -> dict[str, str]:
        # Rules trim their diversity key, so an untrimmed name here could never be matched.
        for name in group_keys:
            if not name or name != name.strip():
                raise ValueError(f"group_keys name {name!r} is blank or has surrounding whitespace")
        return group_keys

    @model_validator(mode="after")
    def _estimate_keys_match(self) -> Self:
        for key, estimate in self.estimates.items():
            if key != estimate.quantity:
                raise ValueError(
                    f"estimates key {key!r} does not match quantity {estimate.quantity!r}"
                )
        return self


class CandidateSet(BaseModel):
    """All candidate rows from one stage, identified by a canonical content digest.

    Construction checks shape only. Call ``verify_candidate_set`` before trusting the digest.
    """

    model_config = ConfigDict(extra="forbid")

    schema_version: Literal["1"] = "1"
    set_id: NonBlank200
    level_id: NonBlank200
    stage_key: NonBlank200
    rows: list[CandidateRow]
    parent_set_digest: Sha256Digest | None = None
    content_digest: Sha256Digest

    @field_validator("rows")
    @classmethod
    def _candidate_ids_are_unique(cls, rows: list[CandidateRow]) -> list[CandidateRow]:
        duplicates = _duplicates(row.candidate_id for row in rows)
        if duplicates:
            raise ValueError(f"duplicate candidate_id values: {_preview(duplicates)}")
        return rows


@dataclass(frozen=True)
class CandidateOutcomeSummary:
    """Outcome counts that keep infrastructure failures apart from scientific rejections."""

    counts_by_outcome: dict[CandidateOutcome, int]
    total_candidates: int
    evaluated_count: int
    scientific_rejections_count: int
    infrastructure_failed_count: int
    not_evaluated_count: int


def decimal_string(value: float) -> str:
    """Return the shortest decimal that reads back as the same float, in one fixed spelling.

    The spelling is plain positional notation with no exponent, no trailing zeros and no negative
    zero: ``0.02``, ``10`` and ``0.0000001``. Raises ``ValueError`` for NaN and infinity.
    """
    if not math.isfinite(value):
        raise ValueError(f"digested numbers must be finite, not {value!r}")
    # float.__repr__ gives the shortest decimal; Decimal only removes its exponent, exactly.
    text = format(Decimal(float.__repr__(value)), "f")
    if "." in text:
        text = text.rstrip("0").rstrip(".")
    return "0" if text == "-0" else text


def digest_payload(payload: Any) -> Any:
    """Copy a JSON-compatible payload with every float replaced by its ``decimal_string``.

    Integers, booleans and strings are unchanged. Raises ``ValueError`` for NaN and infinity.
    """
    if isinstance(payload, float):
        return decimal_string(payload)
    if isinstance(payload, dict):
        return {key: digest_payload(value) for key, value in payload.items()}
    if isinstance(payload, (list, tuple)):
        return [digest_payload(value) for value in payload]
    return payload


def compute_digest(payload: dict[str, Any]) -> str:
    """Return the repository's canonical digest of a payload, with floats as decimal strings.

    ``store.canonical_digest`` does the encoding and hashing, so there is no second canonical form
    to drift from it. ``digest_payload`` runs first: it refuses NaN and infinity, which that
    function accepts, and keeps the digest independent of how JSON encoders print floats.
    """
    # Imported lazily, as migrations.py does, so the persistence module can use this one later.
    from .store import canonical_digest

    return canonical_digest(digest_payload(payload))


def build_candidate_set(
    *,
    set_id: str,
    level_id: str,
    stage_key: str,
    rows: Iterable[CandidateRow],
    parent_set_digest: str | None = None,
) -> CandidateSet:
    """Build a candidate set with canonically ordered rows and a computed content digest."""
    draft = CandidateSet(
        set_id=set_id,
        level_id=level_id,
        stage_key=stage_key,
        rows=sorted(rows, key=lambda row: row.candidate_id),
        parent_set_digest=parent_set_digest,
        content_digest="0" * 64,
    )
    # Digest the validated draft, because validation may normalize the arguments.
    return draft.model_copy(update={"content_digest": _content_digest(draft)})


def serialize_candidate_set(candidate_set: CandidateSet) -> bytes:
    """Return the canonical UTF-8 JSON artifact bytes, including the content digest.

    Numbers stay JSON numbers here, so the artifact is easy to read. Only the digest replaces them
    with decimal strings.
    """
    payload = _canonical_payload(candidate_set)
    payload["content_digest"] = candidate_set.content_digest
    return canonical_json_bytes(payload, ascii_only=True)


def deserialize_candidate_set(raw: bytes | str, *, verify: bool = True) -> CandidateSet:
    """Parse artifact bytes and, by default, verify the set and its canonical encoding.

    Verification refuses repeated JSON keys and any bytes that ``serialize_candidate_set`` would
    not have written. A set that deliberately holds several levels must be read with
    ``verify=False``, which skips these checks, and then verified explicitly with
    ``allow_mixed_levels=True``.
    """
    candidate_set = CandidateSet.model_validate_json(raw)
    if verify:
        json.loads(raw, object_pairs_hook=_refuse_repeated_keys)
        verify_candidate_set(candidate_set)
        raw_bytes = raw.encode("utf-8") if isinstance(raw, str) else raw
        if raw_bytes != serialize_candidate_set(candidate_set):
            raise CandidateSetVerificationError("artifact bytes are not in canonical form")
    return candidate_set


def verify_candidate_set(
    candidate_set: CandidateSet,
    *,
    expected_digest: str | None = None,
    expected_input_candidate_ids: Collection[str] | None = None,
    allow_mixed_levels: bool = False,
) -> None:
    """Check digest, row uniqueness, fidelity labels and, optionally, input coverage.

    Raises ``FidelityMixingError`` when an estimate's level differs from the set's level, and
    ``CandidateSetVerificationError`` for every other failure.
    """
    actual = _content_digest(candidate_set)
    if actual != candidate_set.content_digest:
        raise CandidateSetVerificationError(
            f"content_digest mismatch: declared {candidate_set.content_digest}, computed {actual}"
        )
    if expected_digest is not None and actual != expected_digest:
        raise CandidateSetVerificationError(
            f"unexpected candidate set: expected {expected_digest}, computed {actual}"
        )
    duplicates = _duplicates(row.candidate_id for row in candidate_set.rows)
    if duplicates:
        raise CandidateSetVerificationError(
            f"duplicate candidate_id values: {_preview(duplicates)}"
        )
    if not allow_mixed_levels:
        for row in candidate_set.rows:
            for estimate in row.estimates.values():
                if estimate.level_id != candidate_set.level_id:
                    raise FidelityMixingError(
                        f"fidelity_mixed: candidate {row.candidate_id!r} has a "
                        f"{estimate.quantity!r} estimate from level {estimate.level_id!r} in a "
                        f"set for level {candidate_set.level_id!r}"
                    )
    if expected_input_candidate_ids is not None:
        expected = unique_ids(
            expected_input_candidate_ids,
            "expected input candidate ids",
            CandidateSetVerificationError,
        )
        present = {row.candidate_id for row in candidate_set.rows}
        if missing := expected - present:
            raise CandidateSetVerificationError(
                f"{len(missing)} input candidates have no row: {_preview(missing)}"
            )
        if unexpected := present - expected:
            raise CandidateSetVerificationError(
                f"{len(unexpected)} rows are not input candidates: {_preview(unexpected)}"
            )


def verify_candidate_identity(server_sent_set: CandidateSet, returned_set: CandidateSet) -> None:
    """Refuse a returned set that is not an answer to the set the control plane sent to a stage.

    The returned set must have the sent set's ``level_id`` and ``stage_key``, and name its
    ``content_digest`` as ``parent_set_digest``. Every returned ``candidate_id`` must be in
    ``server_sent_set`` with the same ``content_digest``, ``group_keys``, ``parent_id`` and
    ``is_audit_arm``. Otherwise a stage could swap a candidate's content, move it to another
    diversity group or hide where it came from. Any difference raises ``CandidateIdentityError``.

    The control plane should call this on every set a stage returns; ``execute_promotion`` calls it
    again. It does not recompute either digest, which is the job of ``verify_candidate_set``, and it
    does not report sent candidates that have no returned row.
    """
    code = CandidateIdentityError.code
    for field in ("level_id", "stage_key"):
        expected, actual = getattr(server_sent_set, field), getattr(returned_set, field)
        if actual != expected:
            raise CandidateIdentityError(
                f"{code}: returned set has {field} {actual!r}, but {expected!r} was sent"
            )
    if returned_set.parent_set_digest != server_sent_set.content_digest:
        raise CandidateIdentityError(
            f"{code}: returned set has parent_set_digest {returned_set.parent_set_digest!r}, but "
            f"set {server_sent_set.content_digest!r} was sent"
        )
    sent = {row.candidate_id: row for row in server_sent_set.rows}
    if unknown := {row.candidate_id for row in returned_set.rows} - sent.keys():
        raise CandidateIdentityError(
            f"{code}: {len(unknown)} returned candidates were never sent: {_preview(unknown)}"
        )
    for row in returned_set.rows:
        original = sent[row.candidate_id]
        for field in ("content_digest", "group_keys", "parent_id", "is_audit_arm"):
            if getattr(row, field) != getattr(original, field):
                raise CandidateIdentityError(
                    f"{code}: candidate {row.candidate_id!r} was returned with a different {field}"
                )


def list_ids(values: Iterable[str], name: str, error: type[ValueError]) -> list[str]:
    """Return a collection of ids as a list, refusing a lone string and non-string members."""
    # A string is itself a collection of strings, so membership tests on one match substrings.
    if isinstance(values, (str, bytes, bytearray)) or not isinstance(values, Iterable):
        raise error(f"{name} must be a collection of strings, not {type(values).__name__}")
    ids = list(values)
    for value in ids:
        if not isinstance(value, str):
            raise error(f"{name} must contain only strings, not {type(value).__name__}")
    return ids


def unique_ids(values: Iterable[str], name: str, error: type[ValueError]) -> set[str]:
    """Return a collection of ids as a set, refusing repeated ids."""
    ids = list_ids(values, name, error)
    if repeated := _duplicates(ids):
        raise error(f"{name} are not unique: {_preview(repeated)}")
    return set(ids)


def validate_no_fidelity_mixing(
    estimates: Iterable[CandidateEstimate], *, correction_method: str | None = None
) -> None:
    """Refuse estimates that span several levels unless a correction method is named."""
    levels = {estimate.level_id for estimate in estimates}
    if len(levels) > 1 and not (correction_method and correction_method.strip()):
        raise FidelityMixingError(
            f"fidelity_mixed: estimates span levels {_preview(levels)} without a correction method"
        )


def summarize_outcomes(candidate_set: CandidateSet) -> CandidateOutcomeSummary:
    """Count every outcome, including those with zero rows."""
    counts = dict.fromkeys(ALL_CANDIDATE_OUTCOMES, 0)
    for row in candidate_set.rows:
        counts[row.outcome] += 1
    return CandidateOutcomeSummary(
        counts_by_outcome=counts,
        total_candidates=len(candidate_set.rows),
        evaluated_count=counts["evaluated"],
        scientific_rejections_count=sum(counts[item] for item in SCIENTIFIC_REJECTION_OUTCOMES),
        infrastructure_failed_count=counts["infrastructure_failed"],
        not_evaluated_count=counts["not_evaluated"],
    )


def _canonical_payload(candidate_set: CandidateSet) -> dict[str, Any]:
    """Return the digested payload: sorted rows, no digest, audit markers only when set."""
    payload = candidate_set.model_dump(mode="json", exclude={"content_digest"})
    for row in payload["rows"]:
        if not row["is_audit_arm"]:
            del row["is_audit_arm"]
    payload["rows"].sort(key=lambda row: row["candidate_id"])
    return payload


def _content_digest(candidate_set: CandidateSet) -> str:
    return compute_digest(_canonical_payload(candidate_set))


def _refuse_repeated_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    if repeated := _duplicates(key for key, _ in pairs):
        raise CandidateSetVerificationError(f"repeated JSON keys: {_preview(repeated)}")
    return dict(pairs)


def _duplicates(values: Iterable[str]) -> set[str]:
    seen: set[str] = set()
    repeated: set[str] = set()
    for value in values:
        (repeated if value in seen else seen).add(value)
    return repeated


def _preview(values: Collection[str], limit: int = 5) -> str:
    """List a few sorted values, so errors about large sets stay readable."""
    shown = ", ".join(repr(value) for value in sorted(values)[:limit])
    return shown if len(values) <= limit else f"{shown}, and {len(values) - limit} more"

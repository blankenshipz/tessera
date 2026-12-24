"""Contracts for feeding episodes and measurements back into models.

An experience batch names the records offered to one training or recalibration
attempt, states which were admitted, and keeps failures visible. Admission refuses a
batch when any admitted record matches or descends from a sealed holdout artifact, or
when a sealed holdout descends from an admitted record.

Constructors check individual values. :func:`admit_experience_batch` is the admission
decision: it reads lineage and sealed digests from the control database itself, so a caller
cannot hide a leak by supplying an incomplete graph, and it refuses whatever it cannot read.
:func:`evaluate_experience_batch` applies the same rules to supplied evidence, for tests and
previews; its result is never authoritative. Both report every problem in one structured
result. Nothing here writes to the database or changes an earlier batch or oracle score.
"""

from __future__ import annotations

import math
import re
import sqlite3
from collections import Counter, deque
from collections.abc import Collection, Iterable, Mapping
from dataclasses import dataclass, field, replace
from enum import StrEnum
from types import MappingProxyType
from typing import Any, TypeVar

from . import artifact_lineage, campaign_holdout
from .digest_values import DigestValueError, contract_digest, tagged_value
from .plan_seals import plan_sealed_snapshot_ids
from .store import Conflict, _read_snapshot

_DIGEST = re.compile(r"[0-9a-f]{64}")
_REASON_CODE = re.compile(r"[a-z][a-z0-9_]{0,99}")
_MAX_TEXT_LENGTH = 200
_MAX_SUMMARY_LENGTH = 4000
_INTEGER_LABEL_LIMIT = 10**4300
"""Python refuses by default to write longer integers as decimal text."""

LabelValue = str | int | float | bool | None
_EnumT = TypeVar("_EnumT", bound=StrEnum)


class ExperienceBatchError(ValueError):
    """A malformed value or a refused batch, identified by stable reason codes."""

    def __init__(self, code: str, message: str, reason_codes: tuple[str, ...] = ()) -> None:
        super().__init__(f"{code}: {message}")
        self.code = code
        self.reason_codes = reason_codes or (code,)


class ReplayLevel(StrEnum):
    """What repeating a record can establish, from strongest to weakest."""

    BYTES_VERIFIED = "bytes_verified"
    DETERMINISTIC = "deterministic"
    STATISTICAL = "statistical"
    NOT_REPLAYABLE = "not_replayable"


class LineageRelation(StrEnum):
    DERIVED_FROM = "derived_from"
    TRAINED_FROM = "trained_from"
    LABELS_FROM = "labels_from"
    EVALUATED_ON = "evaluated_on"


class ReviewerStatus(StrEnum):
    PENDING = "pending"
    CONFIRMED = "confirmed"
    DISMISSED = "dismissed"


class ExperienceOrigin(StrEnum):
    DEMONSTRATION = "demonstration"
    CORRECTION = "correction"
    AUTONOMOUS = "autonomous"
    SIMULATED = "simulated"
    COMPUTED = "computed"
    SYNTHESIZED = "synthesized"
    LITERATURE = "literature"
    PHYSICAL_TRIAL = "physical_trial"


class RecordDataClass(StrEnum):
    """Who may see a record. ``sealed`` covers any result of a holdout or sealed request."""

    PUBLIC = "public"
    PRIVATE_DERIVED = "private_derived"
    SEALED = "sealed"


class EvidenceStatus(StrEnum):
    """Whether the receipt behind a record still stands.

    ``quarantined`` means the receipt is no longer trusted, for example because its signing
    key was compromised. It is unrelated to the custody status of the same name, which every
    stored artifact has.
    """

    VALID = "valid"
    QUARANTINED = "quarantined"


class ConsumerKind(StrEnum):
    TRAINING = "training"
    RECALIBRATION = "recalibration"


class LineageSubject(StrEnum):
    """Which digest of a record began a lineage walk."""

    ARTIFACT = "artifact"
    GENERATOR_OR_POLICY = "generator_or_policy"
    ARCHIVED_LOG = "archived_log"


class ContaminationDirection(StrEnum):
    """Which side of a leak descends from the other; a direct match counts as the first."""

    RECORD_DESCENDS_FROM_HOLDOUT = "record_descends_from_holdout"
    HOLDOUT_DESCENDS_FROM_RECORD = "holdout_descends_from_record"


DIGITAL_ORIGINS = frozenset({ExperienceOrigin.SIMULATED, ExperienceOrigin.COMPUTED})
"""The only origins whose execution can be repeated exactly.

Every other origin may describe a real robot, a laboratory or an external report.
Simulated episodes must use the simulated origin to claim deterministic replay.
"""

_REPLAY_STRENGTH = {
    ReplayLevel.NOT_REPLAYABLE: 0,
    ReplayLevel.STATISTICAL: 1,
    ReplayLevel.DETERMINISTIC: 2,
    ReplayLevel.BYTES_VERIFIED: 3,
}


def _require_text(name: str, value: object, *, maximum: int = _MAX_TEXT_LENGTH) -> None:
    if (
        not isinstance(value, str)
        or not value
        or value != value.strip()
        or len(value) > maximum
        or not value.isprintable()
    ):
        raise ExperienceBatchError(
            "invalid_text", f"{name} must be trimmed, printable, non-empty text."
        )


def _require_digest(name: str, value: object) -> None:
    # One accepted spelling prevents a differently written digest from hiding a match.
    if not isinstance(value, str) or _DIGEST.fullmatch(value) is None:
        raise ExperienceBatchError(
            "invalid_digest", f"{name} must be a lowercase hexadecimal SHA-256 digest."
        )


def _require_bool(name: str, value: object) -> None:
    if not isinstance(value, bool):
        raise ExperienceBatchError("invalid_boolean", f"{name} must be a boolean.")


def _require_tuple(name: str, value: object, item_type: type) -> None:
    if not isinstance(value, tuple) or not all(isinstance(item, item_type) for item in value):
        raise ExperienceBatchError(
            "invalid_type", f"{name} must be a tuple of {item_type.__name__} values."
        )


def _closed_value(name: str, value: object, choices: type[_EnumT]) -> _EnumT:
    try:
        return choices(value)
    except ValueError as error:
        allowed = ", ".join(choice.value for choice in choices)
        raise ExperienceBatchError(
            "invalid_choice", f"{name} must be one of: {allowed}."
        ) from error


def _checked_digest(payload: dict[str, Any]) -> str:
    """Digest a payload, converting values JSON cannot write into a typed error."""
    try:
        return contract_digest(payload)
    except (TypeError, ValueError) as error:
        raise ExperienceBatchError(
            "invalid_canonical_value", "A value has no canonical JSON form."
        ) from error


@dataclass(frozen=True)
class LineageEdge:
    """An immutable statement that a child artifact depends on a parent artifact."""

    child_digest: str
    parent_digest: str
    relation: LineageRelation

    def __post_init__(self) -> None:
        _require_digest("Child digest", self.child_digest)
        _require_digest("Parent digest", self.parent_digest)
        object.__setattr__(
            self, "relation", _closed_value("Lineage relation", self.relation, LineageRelation)
        )


@dataclass(frozen=True)
class FailureCluster:
    """Failures grouped by a pinned method and optionally judged by a reviewer."""

    cluster_id: str
    method_digest: str
    summary: str
    member_record_ids: tuple[str, ...]
    reviewer_status: ReviewerStatus
    failure_category: str

    def __post_init__(self) -> None:
        _require_text("Cluster ID", self.cluster_id)
        _require_digest("Cluster method digest", self.method_digest)
        _require_text("Cluster summary", self.summary, maximum=_MAX_SUMMARY_LENGTH)
        _require_tuple("Cluster members", self.member_record_ids, str)
        for record_id in self.member_record_ids:
            _require_text("Cluster member", record_id)
        if not self.member_record_ids or len(set(self.member_record_ids)) != len(
            self.member_record_ids
        ):
            raise ExperienceBatchError(
                "invalid_cluster_members", "Cluster members must be non-empty and unique."
            )
        object.__setattr__(
            self,
            "reviewer_status",
            _closed_value("Reviewer status", self.reviewer_status, ReviewerStatus),
        )
        _require_text("Failure category", self.failure_category)

    def to_payload(self) -> dict[str, Any]:
        return {
            "cluster_id": self.cluster_id,
            "method_digest": self.method_digest,
            "summary": self.summary,
            "member_record_ids": sorted(self.member_record_ids),
            "reviewer_status": self.reviewer_status.value,
            "failure_category": self.failure_category,
        }


@dataclass(frozen=True)
class ExperienceRecord:
    """One episode or candidate outcome with its origin and replay claim.

    A record from outside a digital simulation or computation can never claim
    deterministic replay. It may claim verified bytes only by naming the archived log
    whose bytes are verified; that claim concerns the log, not the physical event.

    ``data_class`` and ``evidence_status`` have no assumed value. A record that leaves one
    out can be constructed, but admission refuses it.
    """

    record_id: str
    artifact_digest: str
    source_id: str
    generator_or_policy_digest: str
    origin: ExperienceOrigin
    outcome_labels: Mapping[str, LabelValue] = field(hash=False)
    is_failure: bool
    replay_level: ReplayLevel
    failure_cluster_id: str | None = None
    oracle_version: str | None = None
    archived_log_digest: str | None = None
    data_class: RecordDataClass | None = None
    evidence_status: EvidenceStatus | None = None

    def __post_init__(self) -> None:
        _require_text("Record ID", self.record_id)
        _require_digest("Artifact digest", self.artifact_digest)
        _require_text("Source ID", self.source_id)
        _require_digest("Generator or policy digest", self.generator_or_policy_digest)
        object.__setattr__(self, "origin", _closed_value("Origin", self.origin, ExperienceOrigin))
        self._freeze_labels()
        _require_bool("Failure flag", self.is_failure)
        object.__setattr__(
            self, "replay_level", _closed_value("Replay level", self.replay_level, ReplayLevel)
        )
        if self.failure_cluster_id is not None:
            _require_text("Failure cluster ID", self.failure_cluster_id)
            if not self.is_failure:
                raise ExperienceBatchError(
                    "cluster_member_not_failure", "Only a failed record can join a failure cluster."
                )
        if self.oracle_version is not None:
            _require_text("Oracle version", self.oracle_version)
        if self.archived_log_digest is not None:
            _require_digest("Archived log digest", self.archived_log_digest)
        for name, choices in (("data_class", RecordDataClass), ("evidence_status", EvidenceStatus)):
            value = getattr(self, name)
            if value is not None:
                object.__setattr__(self, name, _closed_value(name, value, choices))
        self._check_replay_claim()

    def _freeze_labels(self) -> None:
        if not isinstance(self.outcome_labels, Mapping):
            raise ExperienceBatchError(
                "invalid_outcome_labels", "Outcome labels must be a mapping."
            )
        labels = dict(self.outcome_labels)
        for name, value in labels.items():
            _require_text("Outcome label name", name)
            if value is not None and not isinstance(value, (str, int, float)):
                raise ExperienceBatchError(
                    "invalid_outcome_labels", "Outcome labels must be scalar JSON values."
                )
            if isinstance(value, float):
                if not math.isfinite(value):
                    raise ExperienceBatchError(
                        "invalid_outcome_labels", "Numeric outcome labels must be finite."
                    )
                # Adding positive zero turns -0.0 into 0.0, so equal labels share a digest.
                labels[name] = value + 0.0
            elif isinstance(value, int) and abs(value) >= _INTEGER_LABEL_LIMIT:
                raise ExperienceBatchError(
                    "invalid_outcome_labels", "Integer outcome labels have at most 4300 digits."
                )
        object.__setattr__(self, "outcome_labels", MappingProxyType(labels))

    def _check_replay_claim(self) -> None:
        if self.origin in DIGITAL_ORIGINS:
            return
        if self.replay_level is ReplayLevel.DETERMINISTIC:
            raise ExperienceBatchError(
                "physical_record_labeled_deterministic",
                f"A record of origin {self.origin.value} cannot claim deterministic replay.",
            )
        if self.replay_level is ReplayLevel.BYTES_VERIFIED and self.archived_log_digest is None:
            raise ExperienceBatchError(
                "archived_log_required",
                f"A record of origin {self.origin.value} can claim verified bytes only for "
                "an archived log.",
            )

    def lineage_roots(self) -> tuple[tuple[LineageSubject, str], ...]:
        """Return every digest through which this record could carry holdout data."""
        roots = [
            (LineageSubject.ARTIFACT, self.artifact_digest),
            (LineageSubject.GENERATOR_OR_POLICY, self.generator_or_policy_digest),
        ]
        if self.archived_log_digest is not None:
            roots.append((LineageSubject.ARCHIVED_LOG, self.archived_log_digest))
        return tuple(roots)

    def contents(self) -> tuple[tuple[LineageSubject, str], ...]:
        """Return the digests of what the record holds, leaving out what generated it."""
        return tuple(
            root
            for root in self.lineage_roots()
            if root[0] is not LineageSubject.GENERATOR_OR_POLICY
        )

    def to_payload(self) -> dict[str, Any]:
        """Return the digested form, in which numeric labels are tagged decimal text."""
        try:
            labels = tagged_value(self.outcome_labels)
        except DigestValueError as error:
            raise ExperienceBatchError(
                "invalid_canonical_value", "An outcome label has no canonical form."
            ) from error
        return {
            "record_id": self.record_id,
            "artifact_digest": self.artifact_digest,
            "source_id": self.source_id,
            "generator_or_policy_digest": self.generator_or_policy_digest,
            "origin": self.origin.value,
            "outcome_labels": labels,
            "is_failure": self.is_failure,
            "replay_level": self.replay_level.value,
            "failure_cluster_id": self.failure_cluster_id,
            "oracle_version": self.oracle_version,
            "archived_log_digest": self.archived_log_digest,
            "data_class": None if self.data_class is None else self.data_class.value,
            "evidence_status": (
                None if self.evidence_status is None else self.evidence_status.value
            ),
        }


@dataclass(frozen=True)
class AdmissionEntry:
    """Whether a record is included.

    The entry does not know whether its record failed, so batch admission enforces
    that every excluded failure has a reason code.
    """

    record_id: str
    admitted: bool
    exclusion_reason_code: str | None = None

    def __post_init__(self) -> None:
        _require_text("Admission record ID", self.record_id)
        _require_bool("Admitted flag", self.admitted)
        if self.exclusion_reason_code is None:
            return
        if (
            not isinstance(self.exclusion_reason_code, str)
            or _REASON_CODE.fullmatch(self.exclusion_reason_code) is None
        ):
            raise ExperienceBatchError(
                "invalid_exclusion_reason", "An exclusion reason must be a lowercase code."
            )
        if self.admitted:
            raise ExperienceBatchError(
                "invalid_exclusion_reason", "An admitted record cannot have an exclusion reason."
            )

    def to_payload(self) -> dict[str, Any]:
        return {
            "record_id": self.record_id,
            "admitted": self.admitted,
            "exclusion_reason_code": self.exclusion_reason_code,
        }


@dataclass(frozen=True)
class ExperienceBatch:
    """Records offered to exactly one training or recalibration attempt.

    ``oracle_version_produced`` names a new version, and admission requires it for
    recalibration. Earlier records keep the oracle version that scored them.
    """

    batch_id: str
    consumer_attempt_id: str
    consumer_kind: ConsumerKind
    records: tuple[ExperienceRecord, ...]
    admissions: tuple[AdmissionEntry, ...]
    failure_clusters: tuple[FailureCluster, ...]
    replay_level: ReplayLevel
    oracle_version_produced: str | None = None

    def __post_init__(self) -> None:
        _require_text("Batch ID", self.batch_id)
        _require_text("Consumer attempt ID", self.consumer_attempt_id)
        object.__setattr__(
            self, "consumer_kind", _closed_value("Consumer kind", self.consumer_kind, ConsumerKind)
        )
        _require_tuple("Records", self.records, ExperienceRecord)
        _require_tuple("Admissions", self.admissions, AdmissionEntry)
        _require_tuple("Failure clusters", self.failure_clusters, FailureCluster)
        object.__setattr__(
            self, "replay_level", _closed_value("Replay level", self.replay_level, ReplayLevel)
        )
        if self.oracle_version_produced is not None:
            _require_text("Produced oracle version", self.oracle_version_produced)

    def admitted_records(self) -> tuple[ExperienceRecord, ...]:
        """Return records with any admitting entry, even if entries conflict."""
        admitted = {entry.record_id for entry in self.admissions if entry.admitted}
        return tuple(record for record in self.records if record.record_id in admitted)

    def batch_digest(self) -> str:
        """Identify the batch contents independently of listing order."""
        return _checked_digest(
            {
                "version": 1,
                "batch_id": self.batch_id,
                "consumer_attempt_id": self.consumer_attempt_id,
                "consumer_kind": self.consumer_kind.value,
                "records": _sorted_payloads(self.records),
                "admissions": _sorted_payloads(self.admissions),
                "failure_clusters": _sorted_payloads(self.failure_clusters),
                "replay_level": self.replay_level.value,
                "oracle_version_produced": self.oracle_version_produced,
            }
        )


def _sorted_payloads(
    items: Iterable[ExperienceRecord | AdmissionEntry | FailureCluster],
) -> list[dict[str, Any]]:
    # Sorting by content keeps the order total even for a malformed batch with repeated IDs.
    return sorted((item.to_payload() for item in items), key=_checked_digest)


def _in_canonical_order(batch: ExperienceBatch) -> ExperienceBatch:
    """Order a batch by ID, so that results never depend on how its parts were listed."""

    def ordered(items: tuple[Any, ...], key: str) -> tuple[Any, ...]:
        # The content digest orders the repeated IDs of a malformed batch.
        return tuple(
            sorted(items, key=lambda item: (getattr(item, key), _checked_digest(item.to_payload())))
        )

    return replace(
        batch,
        records=ordered(batch.records, "record_id"),
        admissions=ordered(batch.admissions, "record_id"),
        failure_clusters=ordered(batch.failure_clusters, "cluster_id"),
    )


@dataclass(frozen=True)
class LineagePath:
    """A chain from a starting digest to an ancestor.

    ``relations[i]`` connects ``digests[i]`` to its parent ``digests[i + 1]``.
    """

    digests: tuple[str, ...]
    relations: tuple[LineageRelation, ...] = ()

    def __post_init__(self) -> None:
        if len(self.digests) != len(self.relations) + 1:
            raise ExperienceBatchError(
                "invalid_lineage_path", "A lineage path needs one relation between each digest."
            )

    @property
    def hop_count(self) -> int:
        return len(self.relations)


@dataclass(frozen=True)
class LineageGraph:
    """Child-to-parent lineage that may be arbitrarily deep, shared or cyclic."""

    edges: tuple[LineageEdge, ...] = ()
    _parents: Mapping[str, tuple[LineageEdge, ...]] = field(
        init=False, repr=False, compare=False, hash=False
    )

    def __post_init__(self) -> None:
        _require_tuple("Lineage edges", self.edges, LineageEdge)
        parents: dict[str, list[LineageEdge]] = {}
        # Sorting makes the chosen witness independent of edge insertion order.
        for edge in sorted(set(self.edges), key=lambda item: (item.parent_digest, item.relation)):
            parents.setdefault(edge.child_digest, []).append(edge)
        object.__setattr__(
            self,
            "_parents",
            MappingProxyType({child: tuple(items) for child, items in parents.items()}),
        )

    def graph_digest(self) -> str:
        """Identify the distinct edges independently of their order."""
        edges = sorted(
            (edge.child_digest, edge.parent_digest, edge.relation.value) for edge in set(self.edges)
        )
        return _checked_digest({"version": 1, "edges": edges})

    def ancestors(self, start_digests: Iterable[str]) -> frozenset[str]:
        """Return the starting digests and everything they descend from."""
        found = set(start_digests)
        queue = deque(found)
        while queue:
            for edge in self._parents.get(queue.popleft(), ()):
                if edge.parent_digest not in found:
                    found.add(edge.parent_digest)
                    queue.append(edge.parent_digest)
        return frozenset(found)

    def paths_to(self, start_digest: str, targets: Collection[str]) -> tuple[LineagePath, ...]:
        """Return one shortest path to each target reachable in zero or more hops.

        Every ancestor is visited once, whichever relation leads to it, so cycles
        terminate and shared ancestry does not multiply the work.
        """
        _require_digest("Starting digest", start_digest)
        wanted = frozenset(targets)
        arrived_by: dict[str, LineageEdge | None] = {start_digest: None}
        queue = deque([start_digest])
        found: list[LineagePath] = []
        while queue:
            current = queue.popleft()
            if current in wanted:
                found.append(self._path_back(current, arrived_by))
            for edge in self._parents.get(current, ()):
                if edge.parent_digest not in arrived_by:
                    arrived_by[edge.parent_digest] = edge
                    queue.append(edge.parent_digest)
        return tuple(found)

    @staticmethod
    def _path_back(end: str, arrived_by: Mapping[str, LineageEdge | None]) -> LineagePath:
        digests = [end]
        relations: list[LineageRelation] = []
        edge = arrived_by[end]
        while edge is not None:
            digests.append(edge.child_digest)
            relations.append(edge.relation)
            edge = arrived_by[edge.child_digest]
        return LineagePath(tuple(reversed(digests)), tuple(reversed(relations)))


@dataclass(frozen=True)
class ContaminationViolation:
    """Proof that one admitted record and a sealed holdout share a line of descent.

    The path runs from descendant to ancestor. It therefore starts at the record when
    the record descends from the holdout, and at the holdout in the reverse case.
    """

    record_id: str
    subject: LineageSubject
    holdout_digest: str
    path: LineagePath
    direction: ContaminationDirection = ContaminationDirection.RECORD_DESCENDS_FROM_HOLDOUT

    @property
    def hop_count(self) -> int:
        return self.path.hop_count


@dataclass(frozen=True)
class ContaminationReport:
    """Every leak found, bound to the exact lineage and holdout list that were checked."""

    violations: tuple[ContaminationViolation, ...]
    admitted_records_checked: int
    sealed_holdouts_checked: int
    lineage_graph_digest: str
    sealed_holdout_digests_digest: str

    @property
    def contaminated(self) -> bool:
        return bool(self.violations)


@dataclass(frozen=True)
class AdmissionRefusal:
    """One reason a batch was refused, with the record or cluster concerned."""

    code: str
    message: str
    subject_id: str | None = None


@dataclass(frozen=True)
class ExperienceAdmissionResult:
    """Admission outcome that always reports how failures were treated.

    A failure with no admission entry counts as excluded, and is also a refusal.

    ``authoritative`` is true only when the evidence came from the control database.
    ``contamination`` is absent when that evidence could not be read; the batch is then
    refused, never treated as clean. ``lineage_export_digest`` identifies the exact stored
    lineage rows that were read. The graph digest in ``contamination`` also covers the files
    listed by the stored snapshots and manifests on the way.
    """

    batch_id: str
    batch_digest: str
    refusals: tuple[AdmissionRefusal, ...]
    contamination: ContaminationReport | None
    total_records: int
    admitted_records: int
    total_failures: int
    admitted_failures: int
    excluded_failures: int
    excluded_failure_reasons: tuple[tuple[str, int], ...]
    authoritative: bool = False
    lineage_export_digest: str | None = None

    @property
    def lineage_graph_digest(self) -> str | None:
        return None if self.contamination is None else self.contamination.lineage_graph_digest

    @property
    def sealed_holdout_digests_digest(self) -> str | None:
        if self.contamination is None:
            return None
        return self.contamination.sealed_holdout_digests_digest

    @property
    def accepted(self) -> bool:
        return not self.refusals

    @property
    def reason_codes(self) -> tuple[str, ...]:
        return tuple(dict.fromkeys(refusal.code for refusal in self.refusals))

    def raise_for_refusal(self) -> None:
        if self.refusals:
            first = self.refusals[0]
            raise ExperienceBatchError(
                first.code,
                f"Batch refused with {len(self.refusals)} issue(s): {first.message}",
                self.reason_codes,
            )


def check_holdout_contamination(
    batch: ExperienceBatch,
    lineage_graph: LineageGraph,
    sealed_holdout_digests: Collection[str],
    inventories: Mapping[str, Collection[str]] = MappingProxyType({}),
) -> ContaminationReport:
    """Find every line of descent between an admitted record and a sealed holdout.

    Both directions are checked. A record may descend from a holdout through any of its
    digests. In reverse, a holdout may descend from the record's artifact or archived
    log. A holdout that only shares the record's generator or policy is not a leak,
    because the batch does not contain that generator.

    All relations count, including ``evaluated_on``: a policy scored on a holdout may
    have been selected because of it. Each combination of record, starting digest and
    holdout yields at most one shortest witness path in each direction.

    ``inventories`` maps a snapshot or manifest digest to the files it lists. A holdout that
    descends from one of a record's files descends from the record.
    """
    batch = _in_canonical_order(batch)
    sealed = frozenset(sealed_holdout_digests)
    for digest in sealed:
        _require_digest("Sealed holdout digest", digest)
    walked: dict[str, tuple[LineagePath, ...]] = {}
    violations: list[ContaminationViolation] = []
    admitted = batch.admitted_records()
    for record in admitted:
        for subject, start in record.lineage_roots():
            if start not in walked:
                walked[start] = lineage_graph.paths_to(start, sealed)
            violations.extend(
                ContaminationViolation(record.record_id, subject, path.digests[-1], path)
                for path in walked[start]
            )

    contents: dict[str, list[tuple[str, LineageSubject]]] = {}
    for record in admitted:
        for subject, start in record.contents():
            for held in {start, *inventories.get(start, ())}:
                contents.setdefault(held, []).append((record.record_id, subject))
    for holdout in sorted(sealed):
        reported: set[tuple[str, LineageSubject]] = set()
        for path in lineage_graph.paths_to(holdout, contents):
            if path.hop_count == 0:
                continue  # A direct match was already reported above.
            for owner in contents[path.digests[-1]]:
                if owner in reported:
                    continue  # Paths come shortest first, and one witness is enough.
                reported.add(owner)
                violations.append(
                    ContaminationViolation(
                        *owner,
                        holdout,
                        path,
                        ContaminationDirection.HOLDOUT_DESCENDS_FROM_RECORD,
                    )
                )
    return ContaminationReport(
        violations=tuple(violations),
        admitted_records_checked=len(admitted),
        sealed_holdouts_checked=len(sealed),
        lineage_graph_digest=lineage_graph.graph_digest(),
        sealed_holdout_digests_digest=_checked_digest(
            {"version": 1, "sealed_holdout_digests": sorted(sealed)}
        ),
    )


def _repeated(values: Iterable[str]) -> list[str]:
    return sorted(value for value, count in Counter(values).items() if count > 1)


def _record_refusals(batch: ExperienceBatch) -> list[AdmissionRefusal]:
    """Check that each record has exactly one decision and no failure is dropped."""
    refusals = [
        AdmissionRefusal("duplicate_record_id", "Record ID is repeated.", record_id)
        for record_id in _repeated(record.record_id for record in batch.records)
    ]
    refusals.extend(
        AdmissionRefusal("duplicate_admission", "Record has several admissions.", record_id)
        for record_id in _repeated(entry.record_id for entry in batch.admissions)
    )
    records = {record.record_id: record for record in batch.records}
    decided = {entry.record_id for entry in batch.admissions}
    refusals.extend(
        AdmissionRefusal("missing_admission", "Record has no admission decision.", record_id)
        for record_id in sorted(records.keys() - decided)
    )
    for entry in batch.admissions:
        record = records.get(entry.record_id)
        if record is None:
            refusals.append(
                AdmissionRefusal(
                    "unknown_admission_record",
                    "Admission names a record outside the batch.",
                    entry.record_id,
                )
            )
        elif record.is_failure and not entry.admitted and entry.exclusion_reason_code is None:
            refusals.append(
                AdmissionRefusal(
                    "failure_exclusion_reason_required",
                    "An excluded failure needs a reason code.",
                    entry.record_id,
                )
            )
    if not batch.admitted_records():
        refusals.append(AdmissionRefusal("no_admitted_records", "Batch admits no records."))
    return refusals


def _cluster_refusals(batch: ExperienceBatch) -> list[AdmissionRefusal]:
    """Check that records and failure clusters describe the same membership."""
    refusals = [
        AdmissionRefusal("duplicate_cluster_id", "Failure cluster ID is repeated.", cluster_id)
        for cluster_id in _repeated(cluster.cluster_id for cluster in batch.failure_clusters)
    ]
    records = {record.record_id: record for record in batch.records}
    members = {
        cluster.cluster_id: set(cluster.member_record_ids) for cluster in batch.failure_clusters
    }
    for cluster in batch.failure_clusters:
        for record_id in sorted(cluster.member_record_ids):
            record = records.get(record_id)
            if record is None:
                refusals.append(
                    AdmissionRefusal(
                        "cluster_member_missing",
                        f"Clustered failure {record_id!r} is absent from the batch.",
                        cluster.cluster_id,
                    )
                )
            elif record.failure_cluster_id != cluster.cluster_id:
                refusals.append(
                    AdmissionRefusal(
                        "cluster_membership_mismatch",
                        f"Record does not name cluster {cluster.cluster_id!r}.",
                        record_id,
                    )
                )
    for record in batch.records:
        if record.failure_cluster_id is None:
            continue
        if record.failure_cluster_id not in members:
            refusals.append(
                AdmissionRefusal(
                    "unknown_failure_cluster",
                    "Record names a cluster outside the batch.",
                    record.record_id,
                )
            )
        elif record.record_id not in members[record.failure_cluster_id]:
            refusals.append(
                AdmissionRefusal(
                    "cluster_membership_mismatch",
                    "Record is not listed by the cluster it names.",
                    record.record_id,
                )
            )
    return refusals


def _claim_refusals(batch: ExperienceBatch) -> list[AdmissionRefusal]:
    """Check batch-level replay and oracle version claims."""
    refusals: list[AdmissionRefusal] = []
    for record in batch.admitted_records():
        if batch.replay_level is ReplayLevel.DETERMINISTIC and record.origin not in DIGITAL_ORIGINS:
            refusals.append(
                AdmissionRefusal(
                    "physical_record_labeled_deterministic",
                    "A deterministic batch cannot admit a record from a non-digital origin.",
                    record.record_id,
                )
            )
        elif _REPLAY_STRENGTH[batch.replay_level] > _REPLAY_STRENGTH[record.replay_level]:
            refusals.append(
                AdmissionRefusal(
                    "replay_level_overstated",
                    "Batch claims a stronger replay level than an admitted record.",
                    record.record_id,
                )
            )
    produced = batch.oracle_version_produced
    if produced is None:
        if batch.consumer_kind is ConsumerKind.RECALIBRATION:
            refusals.append(
                AdmissionRefusal(
                    "oracle_version_required",
                    "Recalibration must name the oracle version it produces.",
                )
            )
    else:
        if batch.consumer_kind is not ConsumerKind.RECALIBRATION:
            refusals.append(
                AdmissionRefusal(
                    "oracle_version_not_applicable",
                    "Only recalibration can produce an oracle version.",
                )
            )
        if any(record.oracle_version == produced for record in batch.records):
            refusals.append(
                AdmissionRefusal(
                    "oracle_version_reused",
                    "Recalibration must produce a version that has not scored these records.",
                )
            )
    return refusals


def _trust_refusals(batch: ExperienceBatch) -> list[AdmissionRefusal]:
    """Refuse sealed, quarantined and undeclared records.

    A sealed record is refused even when it is excluded, because the record itself carries
    its outcome. An excluded quarantined record may stay, so the exclusion remains visible.
    """
    refusals: list[AdmissionRefusal] = []

    def refuse(code: str, message: str, record: ExperienceRecord) -> None:
        refusals.append(AdmissionRefusal(code, message, record.record_id))

    for record in batch.records:
        if record.data_class is None:
            refuse("data_class_undeclared", "Record does not declare its data class.", record)
        elif record.data_class is RecordDataClass.SEALED:
            refuse("sealed_record", "A sealed record cannot appear in a batch.", record)
    for record in batch.admitted_records():
        if record.evidence_status is None:
            refuse(
                "evidence_status_undeclared",
                "Admitted record does not declare whether its evidence still stands.",
                record,
            )
        elif record.evidence_status is EvidenceStatus.QUARANTINED:
            refuse("quarantined_record", "Quarantined evidence cannot be admitted.", record)
    return refusals


def _descent_refusals(
    records: Iterable[ExperienceRecord],
    lineage_graph: LineageGraph,
    targets: Collection[str],
    code: str,
    description: str,
) -> list[AdmissionRefusal]:
    """Refuse each record digest that matches or descends from a target, naming the nearest."""
    return [
        AdmissionRefusal(
            code,
            f"The {subject.value} digest reaches {description} in {path.hop_count} hop(s).",
            record.record_id,
        )
        for record in records
        for subject, start in record.lineage_roots()
        for path in lineage_graph.paths_to(start, targets)[:1]
    ]


def _quarantined_contents(
    batch: ExperienceBatch, inventories: Mapping[str, Collection[str]]
) -> frozenset[str]:
    """Return the artifacts, logs and listed files of records whose evidence is quarantined."""
    return frozenset(
        held
        for record in batch.records
        if record.evidence_status is EvidenceStatus.QUARANTINED
        for _, digest in record.contents()
        for held in (digest, *inventories.get(digest, ()))
    )


def _sealed_exclusion_refusals(
    batch: ExperienceBatch, sealed_digests: Collection[str]
) -> list[AdmissionRefusal]:
    """Refuse an excluded record that is itself sealed, whatever class it declares.

    Exclusion does not help, because the batch would still carry the record's outcome.
    Admitted records are checked through their whole lineage instead.
    """
    admitted = {record.record_id for record in batch.admitted_records()}
    return [
        AdmissionRefusal(
            "sealed_record",
            f"The {subject.value} digest of an excluded record is sealed.",
            record.record_id,
        )
        for record in batch.records
        if record.record_id not in admitted and record.data_class is not RecordDataClass.SEALED
        for subject, digest in record.contents()
        if digest in sealed_digests
    ]


def _contamination_refusal(violation: ContaminationViolation) -> AdmissionRefusal:
    subject, hops = violation.subject.value, violation.hop_count
    if violation.direction is ContaminationDirection.HOLDOUT_DESCENDS_FROM_RECORD:
        return AdmissionRefusal(
            "holdout_descends_from_admitted",
            f"A sealed holdout reaches the {subject} digest in {hops} hop(s).",
            violation.record_id,
        )
    return AdmissionRefusal(
        "holdout_contamination",
        f"The {subject} digest reaches a sealed holdout in {hops} hop(s).",
        violation.record_id,
    )


def _content_refusals(batch: ExperienceBatch) -> list[AdmissionRefusal]:
    return [
        *_record_refusals(batch),
        *_cluster_refusals(batch),
        *_claim_refusals(batch),
        *_trust_refusals(batch),
    ]


def _lineage_refusals(
    batch: ExperienceBatch,
    lineage_graph: LineageGraph,
    contamination: ContaminationReport,
    inventories: Mapping[str, Collection[str]] = MappingProxyType({}),
) -> list[AdmissionRefusal]:
    # A record that is itself quarantined is already refused for that.
    standing = [
        record
        for record in batch.admitted_records()
        if record.evidence_status is not EvidenceStatus.QUARANTINED
    ]
    return [
        *(_contamination_refusal(violation) for violation in contamination.violations),
        *_descent_refusals(
            standing,
            lineage_graph,
            _quarantined_contents(batch, inventories),
            "quarantined_ancestor",
            "a quarantined record of this batch",
        ),
    ]


def _admission_result(
    batch: ExperienceBatch,
    refusals: Iterable[AdmissionRefusal],
    contamination: ContaminationReport | None,
    *,
    authoritative: bool,
    lineage_export_digest: str | None = None,
) -> ExperienceAdmissionResult:
    admitted = batch.admitted_records()
    total_failures = sum(record.is_failure for record in batch.records)
    admitted_failures = sum(record.is_failure for record in admitted)
    failed_ids = {record.record_id for record in batch.records if record.is_failure}
    reasons = Counter(
        entry.exclusion_reason_code
        for entry in batch.admissions
        if entry.record_id in failed_ids and entry.exclusion_reason_code is not None
    )
    return ExperienceAdmissionResult(
        batch_id=batch.batch_id,
        batch_digest=batch.batch_digest(),
        refusals=tuple(refusals),
        contamination=contamination,
        total_records=len(batch.records),
        admitted_records=len(admitted),
        total_failures=total_failures,
        admitted_failures=admitted_failures,
        excluded_failures=total_failures - admitted_failures,
        excluded_failure_reasons=tuple(sorted(reasons.items())),
        authoritative=authoritative,
        lineage_export_digest=lineage_export_digest,
    )


def evaluate_experience_batch(
    batch: ExperienceBatch,
    lineage_graph: LineageGraph,
    sealed_holdout_digests: Collection[str],
) -> ExperienceAdmissionResult:
    """Check a batch against supplied evidence and return every refusal.

    The result is only as good as that evidence, so it is never authoritative. Use
    :func:`admit_experience_batch` to decide whether a batch may be used.
    """
    batch = _in_canonical_order(batch)
    contamination = check_holdout_contamination(batch, lineage_graph, sealed_holdout_digests)
    refusals = _content_refusals(batch) + _lineage_refusals(batch, lineage_graph, contamination)
    refusals += _sealed_exclusion_refusals(batch, frozenset(sealed_holdout_digests))
    return _admission_result(batch, refusals, contamination, authoritative=False)


class _EvidenceRefused(Exception):
    """Stored evidence is missing or unreadable, so nothing can be shown to be clean."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.refusal = AdmissionRefusal(code, message)


@dataclass(frozen=True)
class _StoredEvidence:
    """``lineage_graph`` holds the stored edges and an edge from each container to its files.

    ``sealed_containers`` list a sealed or holdout-stage file without being sealed themselves.
    """

    lineage_graph: LineageGraph
    known_digests: frozenset[str]
    lineage_export_digest: str
    sealed_digests: frozenset[str]
    sealed_outputs: frozenset[str]
    sealed_containers: frozenset[str]
    inventories: Mapping[str, frozenset[str]]


def _stored_lineage(
    connection: sqlite3.Connection, org_id: str, project_id: str
) -> tuple[LineageGraph, frozenset[str], str]:
    """Read the project's whole lineage: its graph, node digests and export digest."""
    try:
        export = artifact_lineage.lineage_export_payload(connection, project_id)
    except Conflict as error:
        # A partial graph could omit the one edge that shows a leak.
        raise _EvidenceRefused(
            "lineage_over_limit", "The stored lineage is too large to be read completely."
        ) from error
    except Exception as error:  # any failure to read lineage refuses
        raise _EvidenceRefused(
            "lineage_unreadable", "The stored lineage cannot be read."
        ) from error
    try:
        if any(row["org_id"] != org_id for row in (*export["nodes"], *export["edges"])):
            raise ValueError("a lineage row belongs to another organization")
        nodes = {row["id"]: row["sha256"] for row in export["nodes"]}
        for digest in nodes.values():
            _require_digest("Lineage node digest", digest)
        graph = LineageGraph(
            tuple(
                LineageEdge(
                    nodes[row["child_node_id"]], nodes[row["parent_node_id"]], row["relation"]
                )
                for row in export["edges"]
            )
        )
        return graph, frozenset(nodes.values()), export["digest"]
    except (KeyError, TypeError, ValueError) as error:
        raise _EvidenceRefused(
            "lineage_unreadable", "The stored lineage is not consistent."
        ) from error


def _stored_sealed_digests(connection: sqlite3.Connection, project_id: str) -> frozenset[str]:
    """Read every sealed partition digest and the non-empty files of those snapshots.

    A partition is usually a snapshot, and a record usually names one file. Without the files,
    a record copied out of a sealed snapshot would not match anything.
    """
    try:
        partitions = campaign_holdout.sealed_digests(connection, project_id)
        sealed = set(partitions)
        # A plan seals the snapshot it names by ID as well as the digest it records.
        lookups = [("digest", partition) for partition in sorted(partitions)]
        lookups += [("id", ident) for ident in sorted(plan_sealed_snapshot_ids(connection))]
        for column, value in lookups:
            for snapshot_digest, manifest_json in connection.execute(
                f"SELECT digest, manifest_json FROM source_snapshots WHERE {column}=?", (value,)
            ):
                sealed.add(snapshot_digest)
                entries = campaign_holdout._inventory_entries(manifest_json)
                if entries is None:
                    raise ValueError("a sealed snapshot inventory is unreadable")
                sealed.update(sha for sha, size, _path in entries if size > 0)
        for digest in sealed:
            _require_digest("Sealed digest", digest)
        return frozenset(sealed)
    except Exception as error:  # any failure to read what is sealed refuses
        raise _EvidenceRefused(
            "sealed_digests_unreadable", "The sealed holdout digests cannot be read."
        ) from error


def _container_rows(connection: sqlite3.Connection) -> dict[str, list[tuple[str, str]]]:
    """Index every stored snapshot and stage manifest by digest, as (kind, row ID) pairs."""
    # Digests have no index, so read them in one pass instead of one scan for each.
    rows: dict[str, list[tuple[str, str]]] = {}
    for kind, query in (
        ("snapshot", "SELECT id, digest FROM source_snapshots"),
        ("manifest", "SELECT id, manifest_digest FROM artifact_manifests"),
    ):
        for row_id, digest in connection.execute(query):
            rows.setdefault(digest, []).append((kind, row_id))
    return rows


def _container_files(connection: sqlite3.Connection, kind: str, row_id: str) -> frozenset[str]:
    """Return the non-empty files that one stored snapshot or stage manifest lists."""
    if kind == "snapshot":
        query = "SELECT manifest_json FROM source_snapshots WHERE id=?"
    else:
        # A manifest lists its files as a snapshot inventory does, without the wrapper.
        query = """SELECT '{"entries":' || artifacts_json || '}' FROM artifact_manifests
            WHERE id=?"""
    (inventory,) = connection.execute(query, (row_id,)).fetchone()
    entries = campaign_holdout._inventory_entries(inventory)
    if entries is None or not all(_DIGEST.fullmatch(sha) for sha, _size, _path in entries):
        if kind == "snapshot":
            raise _EvidenceRefused(
                "snapshot_inventory_unreadable", "A snapshot in the lineage cannot be read."
            )
        raise _EvidenceRefused(
            "stage_outputs_unreadable", "The recorded stage outputs cannot be read."
        )
    return frozenset(sha for sha, size, _path in entries if size > 0)


def _stored_inventories(
    connection: sqlite3.Connection, graph: LineageGraph, digests: Collection[str]
) -> dict[str, frozenset[str]]:
    """Return the files of every container among the digests, their ancestors and those files.

    A file has lineage of its own, which may lead to further containers, so the walk continues
    until it finds no new one.
    """
    try:
        containers = _container_rows(connection)
        files: dict[str, frozenset[str]] = {}
        reached: set[str] = set()
        pending = set(digests)
        while pending:
            new = graph.ancestors(pending) - reached
            reached |= new
            pending = set()
            for digest in sorted(new & containers.keys()):
                listed = (_container_files(connection, *row) for row in containers[digest])
                files[digest] = frozenset().union(*listed)
                pending |= files[digest] - reached
        return files
    except _EvidenceRefused:
        raise
    except Exception as error:  # any failure to read what a container holds refuses
        raise _EvidenceRefused(
            "snapshot_inventory_unreadable", "A snapshot in the lineage cannot be read."
        ) from error


def _stored_sealed_outputs(
    connection: sqlite3.Connection, org_id: str, digests: Collection[str]
) -> frozenset[str]:
    """Return the digests that a holdout stage in the organization produced.

    The stage index lists only declared outputs, so the manifest of every attempt is read
    too. A stage whose stored specification cannot be read counts as a holdout stage.
    """
    holdout_stages: dict[tuple[str, str, str], bool] = {}

    def is_holdout(project_id: str, campaign_id: str, stage_key: str) -> bool:
        stage = (project_id, campaign_id, stage_key)
        if stage not in holdout_stages:
            holdout_stages[stage] = campaign_holdout._holdout_stage(connection, *stage)
        return holdout_stages[stage]

    try:
        found = set()
        for digest in sorted(digests):
            rows = connection.execute(
                """SELECT DISTINCT project_id, campaign_id, stage_key FROM campaign_stage_io
                WHERE org_id=? AND project_id IN (SELECT id FROM projects WHERE org_id=?)
                AND sha256=? AND direction='output'""",
                (org_id, org_id, digest),
            ).fetchall()
            if any(is_holdout(*row) for row in rows):
                found.add(digest)
        for (
            project_id,
            campaign_id,
            stage_key,
            manifest_digest,
            artifacts_json,
        ) in connection.execute(
            """SELECT c.project_id, a.campaign_id, a.stage_key, m.manifest_digest,
                m.artifacts_json FROM campaign_stage_attempts a
                LEFT JOIN campaign_salad_attempts s ON s.attempt_id=a.id
                JOIN campaigns c ON c.id=a.campaign_id
                JOIN artifact_manifests m ON m.id IN (a.manifest_id, s.manifest_id)
                WHERE c.org_id=?""",
            (org_id,),
        ):
            # A manifest lists its files as a snapshot inventory does, without the wrapper.
            entries = campaign_holdout._inventory_entries(f'{{"entries":{artifacts_json}}}')
            if entries is None:
                if is_holdout(project_id, campaign_id, stage_key):
                    raise ValueError("a holdout stage's manifest is unreadable")
                continue
            produced = {sha for sha, size, _path in entries if size > 0}
            matched = (produced | {manifest_digest}) & digests
            if matched and is_holdout(project_id, campaign_id, stage_key):
                found |= matched
        return frozenset(found)
    except Exception as error:  # any failure to read stage outputs refuses
        raise _EvidenceRefused(
            "stage_outputs_unreadable", "The recorded stage outputs cannot be read."
        ) from error


def _stored_evidence(
    connection: sqlite3.Connection, batch: ExperienceBatch, org_id: str, project_id: str
) -> _StoredEvidence:
    project = connection.execute(
        "SELECT 1 FROM projects WHERE id=? AND org_id=?", (project_id, org_id)
    ).fetchone()
    if project is None:
        raise _EvidenceRefused("project_not_found", "Project was not found.")
    stored, known, export_digest = _stored_lineage(connection, org_id, project_id)
    sealed = _stored_sealed_digests(connection, project_id)
    admitted = {digest for item in batch.admitted_records() for _, digest in item.lineage_roots()}
    contents = {digest for item in batch.records for _, digest in item.contents()}
    inventories = _stored_inventories(connection, stored, admitted | contents | sealed)
    # A snapshot or manifest hands out its files, so it descends from each of them. The files of
    # a sealed snapshot are sealed themselves, so edges to them would only repeat each leak.
    graph = LineageGraph(
        stored.edges
        + tuple(
            LineageEdge(container, file, LineageRelation.DERIVED_FROM)
            for container, files in inventories.items()
            if not (container in sealed and files <= sealed)
            for file in files
        )
    )
    outputs = _stored_sealed_outputs(connection, org_id, graph.ancestors(admitted | contents))
    withheld = sealed | outputs
    return _StoredEvidence(
        lineage_graph=graph,
        known_digests=known,
        lineage_export_digest=export_digest,
        sealed_digests=sealed,
        sealed_outputs=outputs,
        sealed_containers=frozenset(
            container for container, files in inventories.items() if files & withheld
        ),
        inventories=inventories,
    )


def _provenance_refusals(
    batch: ExperienceBatch, known_digests: Collection[str]
) -> list[AdmissionRefusal]:
    return [
        AdmissionRefusal(
            "unknown_provenance",
            f"The {subject.value} digest is not in the project's stored lineage.",
            record.record_id,
        )
        for record in batch.admitted_records()
        for subject, digest in record.lineage_roots()
        if digest not in known_digests
    ]


def admit_experience_batch(
    connection: sqlite3.Connection,
    batch: ExperienceBatch,
    *,
    org_id: str,
    project_id: str,
) -> ExperienceAdmissionResult:
    """Decide whether a batch may be used, from the control database's own records.

    ``org_id`` and ``project_id`` must come from the authenticated caller. Lineage, sealed
    digests, snapshot and manifest inventories and holdout-stage outputs are read in one consistent
    snapshot and never written. Any of them that cannot be read completely refuses the batch,
    as does an admitted digest with no stored lineage node. To keep the decision valid until
    it is recorded, call this inside the write transaction that records it.

    One contaminated admitted record refuses the batch. Callers that prefer an exception can
    use :meth:`ExperienceAdmissionResult.raise_for_refusal`.

    Stored lineage is an attributed record of what people entered, not proof. An edge nobody
    recorded cannot be found here.
    """
    batch = _in_canonical_order(batch)
    refusals = _content_refusals(batch)
    try:
        with _read_snapshot(connection):
            evidence = _stored_evidence(connection, batch, org_id, project_id)
    except _EvidenceRefused as error:
        return _admission_result(batch, [*refusals, error.refusal], None, authoritative=True)
    except sqlite3.Error:
        unreadable = AdmissionRefusal(
            "stored_evidence_unreadable", "The control database cannot be read."
        )
        return _admission_result(batch, [*refusals, unreadable], None, authoritative=True)

    graph = evidence.lineage_graph
    contamination = check_holdout_contamination(
        batch, graph, evidence.sealed_digests, evidence.inventories
    )
    refusals += _provenance_refusals(batch, evidence.known_digests)
    refusals += _lineage_refusals(batch, graph, contamination, evidence.inventories)
    refusals += _descent_refusals(
        batch.admitted_records(),
        graph,
        evidence.sealed_outputs,
        "sealed_stage_output",
        "a holdout stage's output",
    )
    refusals += _sealed_exclusion_refusals(
        batch, evidence.sealed_digests | evidence.sealed_outputs | evidence.sealed_containers
    )
    return _admission_result(
        batch,
        refusals,
        contamination,
        authoritative=True,
        lineage_export_digest=evidence.lineage_export_digest,
    )

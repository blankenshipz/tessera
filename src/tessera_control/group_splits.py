"""Group-disjoint split locks over domain-supplied group keys, and their overlap report.

A domain package assigns each record its groups (chemical system, polymorph group, capture
session, robot site, ...). Core attaches no meaning to them: it only proves that no group of an
enforced namespace occurs in two splits. The lock holds group ids, never record ids, so a large
dataset fits as long as its groups do.

Groups are compared exactly (case matters: ``Co`` is not ``CO``). Keys with invisible characters,
repeated spaces or a non-NFKC spelling are refused, not rewritten. Supplied namespaces that are not
enforced are counted in the report but never change its verdict. For keys derived from a
similarity algorithm the lock records the claim, and the report states measured overlap only.

A lock is a record, not a signature. A gate must pass ``verify_group_split_lock`` the lock digest
recorded when the split was frozen: otherwise the lock itself decides what is enforced.
"""

from __future__ import annotations

import hashlib
import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from typing import Annotated, Any, Literal, TypeVar

from pydantic import BaseModel, Field, field_validator, model_validator

from .dataset_bundle_models import (
    MAX_GROUP_KEYS,
    MAX_INDEX_RECORDS,
    NAMESPACE_PATTERN,
    RECORD_ID_PATTERN,
    SPLIT_LABELS,
    BundleIndexEntry,
    CleanText,
    DatasetRefused,
    GroupKey,
    GroupNamespace,
    JsonArray,
    RevalidatedModel,
    SplitLabel,
    canonical_json,
    is_group_key,
    model_bytes,
    strict_json,
    validated,
)

GROUP_DISJOINT_SPLIT = "group_disjoint_split"
LOCK_VERSION = "tessera-group-split-lock-v1"
OVERLAP_REPORT_VERSION = "tessera-group-overlap-report-v1"
MAX_GROUP_MEMBERS = 200_000
MAX_NAMESPACES = 16
MAX_LOCK_BYTES = 64 * 1024 * 1024
MAX_UNENFORCED_NAMESPACES = 32
MAX_LISTED_CROSSINGS = 100  # per enforced namespace
MAX_OVERLAP_REPORT_BYTES = 8 * 1024 * 1024  # above the largest report the other limits allow

EXACT_NOTE = (
    "Groups are compared by exact key. The report does not check how the keys were assigned."
)
SIMILARITY_NOTE = (
    "Some keys come from a similarity algorithm. The report states the measured overlap of the "
    "supplied keys under that claim and does not claim zero contamination."
)

GROUP_REFUSAL_CODES = frozenset(
    {
        "group_namespaces_invalid",
        "group_similarity_invalid",
        "group_records_empty",
        "group_records_too_many",
        "group_record_malformed",
        "group_record_duplicate",
        "group_split_unknown",
        "group_key_missing",
        "group_key_malformed",
        "group_limit_exceeded",
        "group_overlap",
        "group_lock_malformed",
        "group_lock_too_large",
        "group_lock_digest_mismatch",
        "group_lock_mismatch",
        "group_lock_namespace_missing",
        "group_report_too_large",
    }
)


class SimilarityClaim(RevalidatedModel):
    """Which algorithm produced the keys of which namespaces. Recorded, not verified."""

    algorithm: CleanText
    version: CleanText
    threshold: Annotated[float, Field(ge=0, le=1_000_000, allow_inf_nan=False)] | None = None
    namespaces: Annotated[
        tuple[GroupNamespace, ...], JsonArray, Field(min_length=1, max_length=MAX_NAMESPACES)
    ]

    @field_validator("threshold")
    @classmethod
    def no_negative_zero(cls, value: float | None) -> float | None:
        return None if value is None else value + 0.0

    @field_validator("namespaces")
    @classmethod
    def sorted_namespaces(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        if len(set(value)) != len(value):
            raise ValueError("similarity namespaces must be unique")
        return tuple(sorted(value))


class LockedGroups(RevalidatedModel):
    """Every group of one namespace that one split holds, ascending."""

    namespace: GroupNamespace
    split: SplitLabel
    groups: Annotated[
        tuple[GroupKey, ...], JsonArray, Field(min_length=1, max_length=MAX_GROUP_MEMBERS)
    ]


class GroupSplitLock(RevalidatedModel):
    version: Literal["tessera-group-split-lock-v1"]
    namespaces: Annotated[
        tuple[GroupNamespace, ...], JsonArray, Field(min_length=1, max_length=MAX_NAMESPACES)
    ]
    partitions: Annotated[
        tuple[LockedGroups, ...],
        JsonArray,
        Field(min_length=1, max_length=MAX_NAMESPACES * len(SPLIT_LABELS)),
    ]
    similarity: SimilarityClaim | None = None

    @model_validator(mode="after")
    def canonical_and_disjoint(self) -> GroupSplitLock:
        if list(self.namespaces) != sorted(set(self.namespaces)):
            raise ValueError("lock namespaces must be unique and ascending")
        order = [(p.namespace, SPLIT_LABELS.index(p.split)) for p in self.partitions]
        if order != sorted(set(order)) or {name for name, _ in order} != set(self.namespaces):
            raise ValueError("lock partitions must be unique, ordered and cover every namespace")
        seen: set[tuple[str, str]] = set()
        for partition in self.partitions:
            if any(a >= b for a, b in zip(partition.groups, partition.groups[1:], strict=False)):
                raise ValueError("locked groups must be unique and ascending")
            seen.update((partition.namespace, group) for group in partition.groups)
        total = sum(len(partition.groups) for partition in self.partitions)
        if total != len(seen):
            raise ValueError("a locked group is in more than one split")
        if total > MAX_GROUP_MEMBERS:
            raise ValueError("the lock exceeds the group limit")
        if self.similarity and not set(self.similarity.namespaces) <= set(self.namespaces):
            raise ValueError("the similarity claim names a namespace that is not locked")
        return self


@dataclass(frozen=True)
class OverlapReport:
    """The report artifact: canonical JSON bytes and their sha256."""

    content: bytes
    digest: str
    verdict: Literal["disjoint", "refused"]

    def document(self) -> dict[str, Any]:
        return strict_json(self.content)


class GroupSplitRefused(DatasetRefused):
    """A fail-closed refusal. ``report`` is present when the overlap could be measured."""

    def __init__(self, code: str, detail: str, report: OverlapReport | None = None) -> None:
        super().__init__(code, detail)
        self.report = report


@dataclass(frozen=True)
class GroupSplitCheck:
    """Outcome of the generic ``group_disjoint_split`` check."""

    passed: bool
    code: str | None
    detail: str
    report: OverlapReport | None
    lock: GroupSplitLock | None
    check: str = GROUP_DISJOINT_SPLIT


# --- Counting groups -------------------------------------------------------------------------

_NAMESPACE = re.compile(NAMESPACE_PATTERN)
_RECORD_ID = re.compile(RECORD_ID_PATTERN)
Record = BundleIndexEntry | Mapping[str, Any]


@dataclass
class _Unenforced:
    """Counts for a supplied namespace that is not enforced."""

    records: int = 0
    # sha256 of group -> bit set of splits; None once there are more groups than a lock may hold.
    splits: dict[bytes, int] | None = field(default_factory=dict)


@dataclass(frozen=True)
class _Tally:
    # namespace -> group -> split -> records
    groups: dict[str, dict[str, dict[str, int]]]
    unenforced: dict[str, _Unenforced]
    split_records: dict[str, int]
    assignment_digest: str


ModelT = TypeVar("ModelT", bound=BaseModel)


def _model(model: type[ModelT], value: Any, code: str) -> ModelT:
    """``validated`` with this module's refusal type and ``code`` for every failure."""
    try:
        return validated(model, value, code)
    except DatasetRefused as error:
        raise GroupSplitRefused(code, error.detail) from None


def _namespaces(value: Iterable[str]) -> tuple[str, ...]:
    names = list(value) if isinstance(value, list | tuple | set | frozenset) else []
    if (
        not 1 <= len(names) <= MAX_NAMESPACES
        or not all(isinstance(name, str) and _NAMESPACE.fullmatch(name) for name in names)
        or len(set(names)) != len(names)
    ):
        raise GroupSplitRefused(
            "group_namespaces_invalid", f"1 to {MAX_NAMESPACES} unique namespaces are required"
        )
    return tuple(sorted(names))


def _similarity(value: Any, namespaces: tuple[str, ...]) -> SimilarityClaim | None:
    if value is None:
        return None
    claim = _model(SimilarityClaim, value, "group_similarity_invalid")
    if not set(claim.namespaces) <= set(namespaces):
        raise GroupSplitRefused(
            "group_similarity_invalid", "the claim names a namespace that is not enforced"
        )
    return claim


def _assignment(record: Any, number: int) -> tuple[str, str, Mapping[str, str]]:
    """(record id, split, group keys) of one untrusted record, each checked."""
    if isinstance(record, BundleIndexEntry):
        # ``model_construct`` skips validation and may leave fields unset, so an instance is read
        # and checked like any other untrusted record.
        record_id, split = getattr(record, "record_id", None), getattr(record, "split", None)
        keys = getattr(record, "group_keys", None)
    elif isinstance(record, Mapping):
        record_id, split = record.get("record_id"), record.get("split")
        keys = record.get("group_keys", {})
    else:
        raise GroupSplitRefused("group_record_malformed", f"record {number} is not an object")
    if not isinstance(record_id, str) or not _RECORD_ID.fullmatch(record_id):
        raise GroupSplitRefused("group_record_malformed", f"record {number} has no valid record_id")
    if not isinstance(split, str) or split not in SPLIT_LABELS:
        raise GroupSplitRefused("group_split_unknown", f"record {number} has an unknown split")
    if (
        not isinstance(keys, Mapping)
        or len(keys) > MAX_GROUP_KEYS
        or not all(
            isinstance(name, str) and _NAMESPACE.fullmatch(name) and is_group_key(group)
            for name, group in keys.items()
        )
    ):
        raise GroupSplitRefused(
            "group_key_malformed",
            f"record {number} has malformed group keys (trimmed, visible, single-spaced NFKC text)",
        )
    return record_id, split, keys


def _tally(records: Iterable[Record], namespaces: tuple[str, ...]) -> _Tally:
    if isinstance(records, str | bytes | Mapping) or not isinstance(records, Iterable):
        raise GroupSplitRefused("group_record_malformed", "a sequence of records is required")
    groups: dict[str, dict[str, dict[str, int]]] = {name: {} for name in namespaces}
    unenforced: dict[str, _Unenforced] = {}
    split_records = dict.fromkeys(SPLIT_LABELS, 0)
    # sha256 of the record id -> sha256 of the whole assignment: fixed size, whatever the keys.
    seen: dict[bytes, bytes] = {}
    members = 0
    for number, record in enumerate(records, 1):
        if number > MAX_INDEX_RECORDS:
            raise GroupSplitRefused("group_records_too_many", "too many records")
        record_id, split, keys = _assignment(record, number)
        record_key = hashlib.sha256(record_id.encode()).digest()
        if record_key in seen:
            raise GroupSplitRefused("group_record_duplicate", f"record {number} repeats an id")
        for name in namespaces:
            if name not in keys:
                raise GroupSplitRefused(
                    "group_key_missing", f"record {number} has no {name} group key"
                )
            group = keys[name]
            splits = groups[name].get(group)
            if splits is None:
                members += 1
                if members > MAX_GROUP_MEMBERS:
                    raise GroupSplitRefused(
                        "group_limit_exceeded", f"more than {MAX_GROUP_MEMBERS} groups"
                    )
                splits = groups[name][group] = {}
            splits[split] = splits.get(split, 0) + 1
        for name in keys.keys() - groups.keys():
            if name not in unenforced and len(unenforced) == MAX_UNENFORCED_NAMESPACES:
                raise GroupSplitRefused(
                    "group_limit_exceeded",
                    f"more than {MAX_UNENFORCED_NAMESPACES} supplied namespaces are not enforced",
                )
            _count_unenforced(unenforced.setdefault(name, _Unenforced()), keys[name], split)
        split_records[split] += 1
        seen[record_key] = hashlib.sha256(canonical_json([record_id, split, dict(keys)])).digest()
    if not seen:
        raise GroupSplitRefused("group_records_empty", "there are no records to check")
    digest = hashlib.sha256(canonical_json(list(namespaces)) + b"\n")
    for assignment in sorted(seen.values()):
        digest.update(assignment)
    return _Tally(groups, unenforced, split_records, digest.hexdigest())


def _count_unenforced(counts: _Unenforced, group: str, split: str) -> None:
    counts.records += 1
    if counts.splits is None:
        return
    key = hashlib.sha256(group.encode()).digest()
    counts.splits[key] = counts.splits.get(key, 0) | 1 << SPLIT_LABELS.index(split)
    if len(counts.splits) > MAX_GROUP_MEMBERS:
        counts.splits = None  # whether this happens does not depend on the record order


# --- Report and lock -------------------------------------------------------------------------


def _report(tally: _Tally, similarity: SimilarityClaim | None) -> OverlapReport:
    sections = []
    for name, groups in sorted(tally.groups.items()):
        crossing_groups = sorted(group for group, splits in groups.items() if len(splits) > 1)
        crossings = [
            {
                "group": group,
                "records": sum(groups[group].values()),
                "splits": [
                    {"split": label, "records": groups[group][label]}
                    for label in SPLIT_LABELS
                    if label in groups[group]
                ],
            }
            for group in crossing_groups[:MAX_LISTED_CROSSINGS]
        ]
        sections.append(
            {
                "namespace": name,
                "groups": len(groups),
                "crossing_groups": len(crossing_groups),
                "records_in_crossing_groups": sum(
                    sum(groups[group].values()) for group in crossing_groups
                ),
                "crossings": crossings,
                "crossings_not_listed": len(crossing_groups) - len(crossings),
            }
        )
    unenforced = [
        {
            "namespace": name,
            "records": counts.records,
            "groups": None if counts.splits is None else len(counts.splits),
            "crossing_groups": None
            if counts.splits is None
            else sum(bits.bit_count() > 1 for bits in counts.splits.values()),
        }
        for name, counts in sorted(tally.unenforced.items())
    ]
    crossing = sum(section["crossing_groups"] for section in sections)
    verdict: Literal["disjoint", "refused"] = "refused" if crossing else "disjoint"
    content = canonical_json(
        {
            "version": OVERLAP_REPORT_VERSION,
            "check": GROUP_DISJOINT_SPLIT,
            "assignment_digest": tally.assignment_digest,
            "namespaces": sections,
            "unenforced_namespaces": unenforced,
            "totals": {
                "records": sum(tally.split_records.values()),
                "split_records": tally.split_records,
                "groups": sum(section["groups"] for section in sections),
                "crossing_groups": crossing,
            },
            "similarity": similarity.model_dump(mode="json") if similarity else None,
            "note": SIMILARITY_NOTE if similarity else EXACT_NOTE,
            "verdict": verdict,
        }
    )
    if len(content) > MAX_OVERLAP_REPORT_BYTES:
        raise GroupSplitRefused("group_report_too_large", "the report exceeds its byte limit")
    return OverlapReport(content, hashlib.sha256(content).hexdigest(), verdict)


def overlap_report(
    records: Iterable[Record],
    namespaces: Iterable[str],
    *,
    similarity: SimilarityClaim | Mapping[str, Any] | None = None,
) -> OverlapReport:
    """Measure overlap without refusing it. Unreadable input is still refused."""
    names = _namespaces(namespaces)
    claim = _similarity(similarity, names)
    return _report(_tally(records, names), claim)


def build_group_split_lock(
    records: Iterable[Record],
    namespaces: Iterable[str],
    *,
    similarity: SimilarityClaim | Mapping[str, Any] | None = None,
) -> tuple[GroupSplitLock, OverlapReport]:
    """Lock the groups of each split, or refuse with the report when a group crosses splits."""
    names = _namespaces(namespaces)
    claim = _similarity(similarity, names)
    tally = _tally(records, names)
    report = _report(tally, claim)
    if report.verdict != "disjoint":
        raise GroupSplitRefused("group_overlap", "a group is in more than one split", report)
    held: dict[tuple[str, str], list[str]] = {}
    for name in names:
        for group, splits in tally.groups[name].items():
            held.setdefault((name, next(iter(splits))), []).append(group)
    lock = GroupSplitLock(
        version=LOCK_VERSION,
        namespaces=names,
        partitions=tuple(
            LockedGroups(namespace=name, split=label, groups=tuple(sorted(held[name, label])))
            for name in names
            for label in SPLIT_LABELS
            if (name, label) in held
        ),
        similarity=claim,
    )
    if len(model_bytes(lock)) > MAX_LOCK_BYTES:
        raise GroupSplitRefused("group_lock_too_large", "the lock exceeds its byte limit")
    return lock, report


def group_split_lock_digest(lock: GroupSplitLock) -> str:
    """sha256 of the canonical lock bytes. An invalid lock is refused and gets no digest."""
    return hashlib.sha256(model_bytes(_checked_lock(lock))).hexdigest()


def _checked_lock(value: Any) -> GroupSplitLock:
    if isinstance(value, bytes):
        if len(value) > MAX_LOCK_BYTES:
            raise GroupSplitRefused("group_lock_too_large", "the lock exceeds its byte limit")
        try:
            value = strict_json(value)
        except ValueError:
            raise GroupSplitRefused("group_lock_malformed", "the lock is not strict JSON") from None
    return _model(GroupSplitLock, value, "group_lock_malformed")


def verify_group_split_lock(
    lock: GroupSplitLock | Mapping[str, Any] | bytes,
    records: Iterable[Record],
    *,
    expected_lock_digest: str | None = None,
    required_namespaces: Iterable[str] | None = None,
) -> OverlapReport:
    """Rebuild the lock from ``records`` and require the same groups in the same splits.

    More records of a locked group in its own split still match: the lock is over groups.

    The enforced namespaces come from the lock. A gate must therefore pass the digest recorded when
    the split was frozen as ``expected_lock_digest``. Without it, any valid lock that agrees with
    the records is accepted, including one rebuilt after records moved or with a namespace removed.
    ``required_namespaces`` refuses a lock that does not enforce at least those namespaces, but it
    does not detect a lock rebuilt over other records, so it does not replace the digest."""
    required = None if required_namespaces is None else _namespaces(required_namespaces)
    held = _checked_lock(lock)
    if expected_lock_digest is not None and group_split_lock_digest(held) != expected_lock_digest:
        raise GroupSplitRefused("group_lock_digest_mismatch", "the lock is not the expected one")
    missing = sorted(set(required or ()) - set(held.namespaces))
    if missing:
        raise GroupSplitRefused(
            "group_lock_namespace_missing", f"the lock does not enforce {', '.join(missing)}"
        )
    rebuilt, report = build_group_split_lock(records, held.namespaces, similarity=held.similarity)
    if rebuilt != held:
        raise GroupSplitRefused(
            "group_lock_mismatch", "the records hold other groups than the lock", report
        )
    return report


def check_group_disjoint_split(
    records: Iterable[Record],
    namespaces: Iterable[str],
    *,
    similarity: SimilarityClaim | Mapping[str, Any] | None = None,
) -> GroupSplitCheck:
    """The generic ``group_disjoint_split`` check: pass with a lock, or refuse with a code.

    It is not registered in ``research_checks``, whose list of checks is closed."""
    try:
        lock, report = build_group_split_lock(records, namespaces, similarity=similarity)
    except DatasetRefused as error:  # including a bundle index refused while it is read
        return GroupSplitCheck(
            False, error.code, error.detail, getattr(error, "report", None), None
        )
    return GroupSplitCheck(
        True, None, "no group of an enforced namespace is in more than one split", report, lock
    )

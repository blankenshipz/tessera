"""Group-disjoint holdouts: no chemical system, polymorph group or parent framework may appear
in more than one partition.

The verifier fails closed. A record without a group key is refused, never treated as its own
group. A material with no parent framework names itself (for example its polymorph group) as the
parent, so a relationship is always stated.
"""

from __future__ import annotations

import unicodedata
from collections import Counter
from collections.abc import Iterable, Mapping
from typing import Any, Literal

from pydantic import model_validator

from tessera_control.research_models import StrictResearchRequest

from .types import MaterialsRefused
from .vocabulary import is_chemical_system

SPLIT_KIND = "group_disjoint_holdout"
GROUP_KEYS = ("chemical_system", "polymorph_group", "parent_framework")
PARTITIONS = ("train", "validation", "sealed_holdout")

SPLIT_RECORD_INVALID = "materials_split_record_invalid"
SPLIT_GROUP_KEY_MISSING = "materials_split_group_key_missing"
SPLIT_GROUP_KEY_INVALID = "materials_split_group_key_invalid"
SPLIT_PARTITION_UNKNOWN = "materials_split_partition_unknown"
SPLIT_PARTITION_EMPTY = "materials_split_partition_empty"
SPLIT_CANDIDATE_REPEATED = "materials_split_candidate_repeated"
SPLIT_LEAKAGE = "materials_split_leakage"


class SplitRefused(MaterialsRefused):
    """The split leaks, or cannot be shown not to."""


class SplitPolicy(StrictResearchRequest):
    """The holdout rule a plan locks. Version 1 always separates on all three group keys."""

    kind: Literal["group_disjoint_holdout"] = "group_disjoint_holdout"
    policy_version: Literal["1"] = "1"
    disjoint_by: list[Literal["chemical_system", "polymorph_group", "parent_framework"]] = list(  # noqa: RUF012
        GROUP_KEYS
    )
    partitions: list[Literal["train", "validation", "sealed_holdout"]] = list(PARTITIONS)  # noqa: RUF012

    @model_validator(mode="after")
    def _complete(self) -> SplitPolicy:
        if tuple(self.disjoint_by) != GROUP_KEYS:
            raise ValueError(f"disjoint_by must be exactly {', '.join(GROUP_KEYS)}")
        if tuple(self.partitions) != PARTITIONS:
            raise ValueError(f"partitions must be exactly {', '.join(PARTITIONS)}")
        return self


def _group_value(record: Mapping[str, Any], key: str, candidate: str) -> str:
    value = record.get(key)
    if value is None or (isinstance(value, str) and not value.strip()):
        raise SplitRefused(SPLIT_GROUP_KEY_MISSING, f"candidate {candidate} has no {key}")
    if not isinstance(value, str):
        raise SplitRefused(SPLIT_GROUP_KEY_INVALID, f"candidate {candidate}: {key} is not text")
    if key == "chemical_system":
        # "Zn-O" and "O-Zn" must not pass as two systems.
        if not is_chemical_system(value):
            raise SplitRefused(
                SPLIT_GROUP_KEY_INVALID,
                f"candidate {candidate}: {value!r} is not sorted unique element symbols",
            )
        return value
    # Spelling variants of one group count as the same group.
    return " ".join(unicodedata.normalize("NFKC", value).casefold().split())


def verify_split(
    records: Iterable[Mapping[str, Any]], policy: SplitPolicy | None = None
) -> dict[str, int]:
    """Return the size of each partition, or raise ``SplitRefused``.

    Each record needs ``candidate_id``, ``partition`` and every group key.
    """
    policy = policy or SplitPolicy()
    sizes: Counter[str] = Counter()
    candidates: set[str] = set()
    owner: dict[tuple[str, str], tuple[str, str]] = {}
    for record in records:
        if not isinstance(record, Mapping):
            raise SplitRefused(SPLIT_RECORD_INVALID, "a split record is not an object")
        candidate, partition = record.get("candidate_id"), record.get("partition")
        if not isinstance(candidate, str) or not candidate.strip():
            raise SplitRefused(SPLIT_RECORD_INVALID, "a split record has no candidate_id")
        if partition not in policy.partitions:
            raise SplitRefused(
                SPLIT_PARTITION_UNKNOWN, f"candidate {candidate}: partition {partition!r}"
            )
        if candidate in candidates:
            raise SplitRefused(SPLIT_CANDIDATE_REPEATED, f"candidate {candidate} is listed twice")
        candidates.add(candidate)
        sizes[partition] += 1
        for key in policy.disjoint_by:
            value = _group_value(record, key, candidate)
            first, other = owner.setdefault((key, value), (partition, candidate))
            if first != partition:
                raise SplitRefused(
                    SPLIT_LEAKAGE,
                    f"{key} {value!r} is in {first} ({other}) and {partition} ({candidate})",
                )
    empty = [name for name in policy.partitions if not sizes[name]]
    if empty:
        raise SplitRefused(SPLIT_PARTITION_EMPTY, f"no candidates in {', '.join(empty)}")
    return {name: sizes[name] for name in policy.partitions}

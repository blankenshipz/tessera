"""Purged walk-forward with an embargo: a Research-base split kind (ADR 0192).

This sits alongside the existing holdout locks and does not change campaign_holdout,
GateSplitStore.create_split_lock or CreateSplitLock: those stay a bag of named partitions.
This module builds one walk-forward fold over a session calendar and returns partitions a
caller locks with today's CreateSplitLock API:

* ``train`` and ``test`` membership;
* ``embargo`` and ``purged``, the sessions excluded from both, when non-empty, so the lock's
  membership digest proves what was left out;
* ``policy``, the parameters the fold was built with (``name=value`` keys), so the digest
  also proves how it was built and ``verify_policy_partitions`` can rebuild and check it.

Keys are sessions: ISO days (``YYYY-MM-DD``, trading days) or ISO UTC timestamps
(``YYYY-MM-DDTHH:MM:SSZ``, e.g. robotics episodes), never (day, entity) pairs. One calendar
uses one key kind.
"""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from .gate_evidence_models import MAX_SPLIT_MEMBERS, SplitPartition

DAY_KEY_PATTERN = re.compile(r"^[0-9]{4}-[0-9]{2}-[0-9]{2}$")
TIMESTAMP_KEY_PATTERN = re.compile(r"^[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}Z$")
KIND = "purged_walk_forward"
POLICY_PARTITION = "policy"


@dataclass(frozen=True)
class PurgedWalkForward:
    """One walk-forward fold: train and test sessions, the excluded sets, and the policy."""

    train: tuple[str, ...]
    test: tuple[str, ...]
    purged: tuple[str, ...]
    embargo: tuple[str, ...]
    test_start: str = ""
    test_end: str = ""
    embargo_sessions: int = 0
    label_horizon: int = 0
    key_kind: str = "day"
    test_input_tail_days: int = 0

    def policy_record(self) -> dict[str, Any]:
        """How the fold was built (what the ``policy`` partition encodes).

        ``test_input_tail_days`` is recorded only when positive, so a plan without a tail
        keeps the same policy partition and digests."""
        record: dict[str, Any] = {
            "kind": KIND,
            "key": self.key_kind,
            "test_start": self.test_start,
            "test_end": self.test_end,
            "embargo_sessions": self.embargo_sessions,
            "label_horizon": self.label_horizon,
        }
        if self.test_input_tail_days:
            record["test_input_tail_days"] = self.test_input_tail_days
        return record

    def partitions(self) -> dict[str, SplitPartition]:
        """Membership ready for CreateSplitLock: train, test, the excluded sets, the policy."""
        result = {
            "train": SplitPartition(keys=list(self.train)),
            "test": SplitPartition(keys=list(self.test)),
        }
        if self.embargo:
            result["embargo"] = SplitPartition(keys=list(self.embargo))
        if self.purged:
            result["purged"] = SplitPartition(keys=list(self.purged))
        result[POLICY_PARTITION] = SplitPartition(
            keys=[f"{name}={value}" for name, value in sorted(self.policy_record().items())]
        )
        return result


def purged_walk_forward(
    days: Sequence[str],
    *,
    test_start: str,
    test_end: str,
    embargo_sessions: int,
    label_horizon: int,
    test_input_tail_days: int = 0,
) -> PurgedWalkForward:
    """Build a purged walk-forward fold with an embargo.

    ``days`` is the session calendar (unique keys of one kind). The test window is
    inclusive. Training is every session strictly before ``test_start`` that is not
    embargoed or purged.

    A training session's label interval is the next ``label_horizon`` sessions on the
    calendar; if that interval overlaps the test window, the session is purged.
    ``embargo_sessions`` sessions immediately before the first test session and immediately
    after the last are embargoed from training.
    """
    if not isinstance(embargo_sessions, int) or embargo_sessions < 0:
        raise ValueError("embargo_sessions must be a non-negative integer")
    if not isinstance(label_horizon, int) or label_horizon < 0:
        raise ValueError("label_horizon must be a non-negative integer")
    if (
        not isinstance(test_input_tail_days, int)
        or isinstance(test_input_tail_days, bool)
        or test_input_tail_days < 0
    ):
        raise ValueError("test_input_tail_days must be a non-negative integer")
    kind = _key_kind(test_start, "test_start")
    if _key_kind(test_end, "test_end") != kind:
        raise ValueError("test_start and test_end must be the same key kind")
    if test_start > test_end:
        raise ValueError("test_start must be on or before test_end")

    calendar = _unique_sorted_keys(days, kind)
    if len(calendar) > MAX_SPLIT_MEMBERS:
        raise ValueError("split lock exceeds the member limit")

    test = tuple(day for day in calendar if test_start <= day <= test_end)
    if not test:
        raise ValueError("test window contains no calendar days")

    first_test = calendar.index(test[0])
    last_test = calendar.index(test[-1])
    before = calendar[max(0, first_test - embargo_sessions) : first_test]
    after = calendar[last_test + 1 : last_test + 1 + embargo_sessions]
    embargo = tuple(before + after)

    test_set = set(test)
    embargo_set = set(embargo)
    purged: list[str] = []
    train: list[str] = []
    for index, day in enumerate(calendar):
        if day >= test_start:
            continue
        if day in embargo_set:
            continue
        if _label_overlaps_test(calendar, index, label_horizon, test_set):
            purged.append(day)
            continue
        train.append(day)

    if not train:
        raise ValueError("purged walk-forward has no training days")
    if len(train) + len(test) + len(embargo) + len(purged) > MAX_SPLIT_MEMBERS:
        raise ValueError("split lock exceeds the member limit")
    return PurgedWalkForward(
        train=tuple(train),
        test=test,
        purged=tuple(purged),
        embargo=embargo,
        test_start=test_start,
        test_end=test_end,
        embargo_sessions=embargo_sessions,
        label_horizon=label_horizon,
        key_kind=kind,
        test_input_tail_days=test_input_tail_days,
    )


def verify_policy_partitions(
    partitions: Mapping[str, Any], days: Sequence[str]
) -> PurgedWalkForward:
    """Rebuild a fold from a lock's ``policy`` partition and the calendar; refuse a mismatch.

    ``partitions`` maps names to ``SplitPartition`` (or its JSON). The lock must have been
    built by this policy: every partition must equal the rebuilt one, and nothing else may
    be present.
    """
    keys = {name: list(_keys_of(value)) for name, value in partitions.items()}
    policy = keys.get(POLICY_PARTITION)
    if not policy:
        raise ValueError("split lock was not built by a split policy")
    record: dict[str, str] = {}
    for entry in policy:
        name, sep, value = entry.partition("=")
        if not sep:
            raise ValueError("split policy record is malformed")
        record[name] = value
    if record.get("kind") != KIND:
        raise ValueError("split lock was not built by the purged walk-forward policy")
    try:
        rebuilt = purged_walk_forward(
            days,
            test_start=record["test_start"],
            test_end=record["test_end"],
            embargo_sessions=int(record["embargo_sessions"]),
            label_horizon=int(record["label_horizon"]),
            test_input_tail_days=int(record.get("test_input_tail_days", "0")),
        )
    except (KeyError, ValueError) as error:
        raise ValueError(f"split policy record cannot be rebuilt: {error}") from None
    expected = {name: list(value.keys) for name, value in rebuilt.partitions().items()}
    if keys != expected:
        raise ValueError("split lock membership differs from what its policy builds")
    return rebuilt


def _keys_of(value: Any) -> Sequence[str]:
    if isinstance(value, SplitPartition):
        return value.keys
    if isinstance(value, Mapping):
        return value.get("keys", ())
    return value


def _key_kind(value: str, name: str) -> str:
    if isinstance(value, str) and DAY_KEY_PATTERN.fullmatch(value):
        fmt, kind = "%Y-%m-%d", "day"
    elif isinstance(value, str) and TIMESTAMP_KEY_PATTERN.fullmatch(value):
        fmt, kind = "%Y-%m-%dT%H:%M:%SZ", "timestamp"
    else:
        raise ValueError(
            f"{name} must be a day key YYYY-MM-DD or a UTC timestamp key "
            "YYYY-MM-DDTHH:MM:SSZ, not a (day, entity) pair"
        )
    try:
        datetime.strptime(value, fmt)
    except ValueError:
        raise ValueError(f"{name} must be a real calendar day or instant") from None
    return kind


def _unique_sorted_keys(days: Sequence[str], kind: str) -> list[str]:
    if not days:
        raise ValueError("days must not be empty")
    seen: set[str] = set()
    ordered: list[str] = []
    for day in days:
        if _key_kind(day, "days") != kind:
            raise ValueError("calendar keys must all be the same kind as the test window")
        if day in seen:
            raise ValueError("day keys must be unique")
        seen.add(day)
        ordered.append(day)
    ordered.sort()
    return ordered


def _label_overlaps_test(
    calendar: Sequence[str],
    index: int,
    label_horizon: int,
    test_set: set[str],
) -> bool:
    if label_horizon <= 0:
        return False
    end = min(len(calendar), index + 1 + label_horizon)
    return any(calendar[position] in test_set for position in range(index + 1, end))


HOLDOUT_PARTITION = "holdout"
SPLIT_LOCK_MALFORMED = "split_lock_malformed"
TRAIN_TEST_OVERLAP = "train_test_overlap"
EMBARGO_TOO_SHORT = "embargo_too_short"
HOLDOUT_LEAK = "holdout_leak"
HOLDOUT_MISSING = "holdout_missing"
HOLDOUT_OUTSIDE_PLAN = "holdout_outside_plan"


def lock_policy_record(partitions: Mapping[str, Sequence[str]]) -> dict[str, str]:
    """The ``name=value`` policy record of a stored lock as a dict (empty if malformed)."""
    record: dict[str, str] = {}
    for entry in partitions.get(POLICY_PARTITION) or ():
        name, sep, value = entry.partition("=")
        if sep:
            record[name] = value
    return record


def walk_forward_lock_problem(
    partitions: Mapping[str, Sequence[str]],
    *,
    required_embargo_sessions: int,
    required_label_horizon: int,
    holdout_window: tuple[str, str] | None = None,
    require_holdout: bool = True,
) -> tuple[str, str] | None:
    """Why a stored lock is not valid purged walk-forward evidence, or ``None`` (fail closed).

    Checks, in order: the policy record (``split_lock_malformed``); pairwise disjoint train,
    test, embargo and purged sets with every train key before the test window
    (``train_test_overlap``); an embargo and label horizon at least the declared ones
    (``embargo_too_short``); a sealed ``holdout`` partition (required unless
    ``require_holdout`` is false: ``holdout_missing``) strictly after the test window and its
    embargo and disjoint from everything else (``holdout_leak``), inside ``holdout_window`` (the
    plan's sealed days) when one is given (``holdout_outside_plan``); and finally
    that the membership is exactly what the policy rebuilds over the lock's own calendar
    (``split_lock_malformed``), which proves the purge.
    """
    keys = {name: list(values) for name, values in partitions.items()}
    record: dict[str, str] = {}
    for entry in keys.get(POLICY_PARTITION) or ():
        name, sep, value = entry.partition("=")
        if not sep:
            return SPLIT_LOCK_MALFORMED, "the policy record is malformed"
        record[name] = value
    if record.get("kind") != KIND:
        return SPLIT_LOCK_MALFORMED, "the lock was not built by the purged walk-forward policy"
    try:
        embargo_sessions = int(record["embargo_sessions"])
        label_horizon = int(record["label_horizon"])
        test_start, test_end = record["test_start"], record["test_end"]
    except (KeyError, ValueError):
        return SPLIT_LOCK_MALFORMED, "the policy record is incomplete"
    allowed = {"train", "test", "embargo", "purged", POLICY_PARTITION, HOLDOUT_PARTITION}
    if not {"train", "test"} <= set(keys) or set(keys) - allowed:
        return SPLIT_LOCK_MALFORMED, "the lock must hold train and test and only policy sets"
    sets = {name: set(keys.get(name, ())) for name in ("train", "test", "embargo", "purged")}
    names = list(sets)
    for index, first in enumerate(names):
        for second in names[index + 1 :]:
            if sets[first] & sets[second]:
                return TRAIN_TEST_OVERLAP, f"{first} and {second} share sessions"
    if any(key >= test_start for key in sets["train"]):
        return TRAIN_TEST_OVERLAP, "a training session is not before the test window"
    if embargo_sessions < max(required_embargo_sessions, required_label_horizon) or (
        label_horizon < required_label_horizon
    ):
        return (
            EMBARGO_TOO_SHORT,
            f"embargo {embargo_sessions} / horizon {label_horizon} is below the declared "
            f"embargo {required_embargo_sessions} / horizon {required_label_horizon}",
        )
    holdout = set(keys.get(HOLDOUT_PARTITION, ()))
    if not holdout and require_holdout:
        return HOLDOUT_MISSING, "the lock carries no sealed holdout partition"
    if holdout:
        used = set().union(*sets.values())
        latest = max(sets["test"] | sets["embargo"] | {test_end})
        if holdout & used or min(holdout) <= latest:
            return HOLDOUT_LEAK, "the sealed holdout overlaps or precedes the walk-forward fold"
        if holdout_window is not None:
            first, last = holdout_window
            if any(key[:10] < first or key[:10] > last for key in holdout):
                return HOLDOUT_OUTSIDE_PLAN, "the sealed holdout is not inside the plan's window"
    calendar = sorted(set().union(*sets.values()))
    built = {name: values for name, values in keys.items() if name != HOLDOUT_PARTITION}
    try:
        verify_policy_partitions(built, calendar)
    except ValueError as error:
        return SPLIT_LOCK_MALFORMED, str(error)
    return None

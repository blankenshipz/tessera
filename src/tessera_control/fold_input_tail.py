"""A plan-declared test-input tail for event-bounded cuts (fold-cut honesty).

Pure functions over a split lock's policy record and member keys. A fold's declared test
input may be available after the fold's test end, up to test end + ``test_input_tail_days``
calendar days, only when it is a dated-rows cut whose ``event_bound`` is no later than the
fold's label limit and before the sealed window. See
docs/decisions/0348-event-bounded-cuts-and-test-input-tail.md. Every malformed value raises
``ValueError``; callers refuse with their existing codes.
"""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime, timedelta

TAIL_KEY = "test_input_tail_days"
MAX_TAIL_DAYS = 120  # core's upper bound; a larger declared tail admits nothing
_DAY = re.compile(r"^[0-9]{4}-[0-9]{2}-[0-9]{2}$")
_INSTANT = re.compile(r"^[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}Z$")
_TICK = timedelta(microseconds=1)


def policy_tail_days(record: Mapping[str, str]) -> int | None:
    """The record's declared tail in calendar days; None when the plan declares none.

    A declared tail must be a positive integer written without sign or padding (the policy
    record omits a zero tail)."""
    if TAIL_KEY not in record:
        return None
    text = record[TAIL_KEY]
    if not isinstance(text, str) or not text.isdigit() or text != str(int(text)) or text == "0":
        raise ValueError(f"{TAIL_KEY} must be a positive integer")
    return int(text)


def declared_plan_tail(policy: Mapping) -> tuple[int, int] | None:
    """``(tail_days, label_horizon_sessions)`` from a module's declared split policy (its
    ``split_policy`` hook output), or None when the plan declares no tail. A malformed tail or
    horizon raises ``ValueError``."""
    if TAIL_KEY not in policy:
        return None
    tail = policy_tail_days({TAIL_KEY: policy[TAIL_KEY]})
    horizon = policy.get("label_horizon_sessions")
    if isinstance(horizon, bool) or not isinstance(horizon, int) or horizon < 0:
        raise ValueError("the declared label_horizon_sessions is not a non-negative integer")
    return tail, horizon


def last_instant(key: str) -> datetime:
    """The last instant a key or bound covers: a day to its end, an instant itself. Public
    for the date seal (``sealed_windows``, ADR 0345); raises ``ValueError`` otherwise."""
    if isinstance(key, str) and _DAY.match(key):
        day = datetime.strptime(key, "%Y-%m-%d").replace(tzinfo=UTC)
        return day + timedelta(days=1) - _TICK
    if isinstance(key, str) and _INSTANT.match(key):
        return datetime.strptime(key, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=UTC)
    raise ValueError(f"{key!r} is not a UTC day or a ...Z instant")


_last_instant = last_instant  # the original private name, used below


def label_limit(
    test_keys: Sequence[str], later_keys: Sequence[str], label_horizon: int
) -> datetime:
    """The last instant the fold's labels may reach: the ``label_horizon``-th session after
    the last test key, read from the lock's own later sessions (its embargo keys); when the
    lock lists too few, for day keys the last test key + ``label_horizon`` calendar days
    (never later than the true session limit, since sessions are at least a day apart); for
    timestamp keys the last test key itself, since instant sessions may be closer together."""
    if not test_keys:
        raise ValueError("the fold has no test keys")
    if isinstance(label_horizon, bool) or not isinstance(label_horizon, int) or label_horizon < 0:
        raise ValueError("label_horizon must be a non-negative integer")
    last = max(test_keys)
    after = sorted(key for key in later_keys if key > last)
    if label_horizon == 0:
        return _last_instant(last)
    if len(after) >= label_horizon:
        return _last_instant(after[label_horizon - 1])
    if _INSTANT.match(last):
        return _last_instant(last)
    return _last_instant(last) + timedelta(days=label_horizon)


def tail_refusal(
    *,
    available_at: datetime,
    test_end: datetime,
    tail_days: int,
    event_bound: str,
    limit: datetime,
    sealed_start: str | None,
) -> tuple[str, str] | None:
    """Why an event-bounded test input past its test end is not admitted, or None.

    Returns ``("test_end" | "sealed", detail)``; the caller maps it to its refusal code."""
    if available_at > test_end + timedelta(days=tail_days):
        return "test_end", f"it is available after the fold's test end plus {tail_days} days"
    bound = _last_instant(event_bound)
    if bound > limit:
        return "test_end", f"its event_bound {event_bound} is after the fold's label limit"
    if sealed_start is not None:
        start = datetime.strptime(sealed_start, "%Y-%m-%d").replace(tzinfo=UTC)
        if bound >= start:
            return "sealed", (
                f"its event_bound {event_bound} reaches the sealed window starting {sealed_start}"
            )
    return None

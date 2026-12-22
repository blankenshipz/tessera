"""The trading plan's optional test-input tail (fold-cut honesty).

A plan may declare how long after a fold's test end its event-bounded test inputs may become
available (``days``, calendar days: settlement lags are declared by vendors in calendar days) and
the label horizon in sessions those inputs' event bound may reach past the last test key
(``horizon_sessions``). Core reads the plan's declared tail from this module's ``split_policy``
hook and requires the split lock's recorded tail to equal it
(``tessera_control.fold_input_tail``); this module only validates the plan's value and writes it
in the exact form core parses. Unset, it writes nothing, so existing policy records and digests
do not move. See docs/trading-fold-inputs.md and
docs/decisions/0348-event-bounded-cuts-and-test-input-tail.md. Every malformed value raises
``ValueError``.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from tessera_control.fold_input_tail import TAIL_KEY, policy_tail_days

MAX_TAIL_DAYS = 120
_FIELDS = frozenset({"days", "horizon_sessions"})


def _whole(value: Any, name: str, *, minimum: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < minimum:
        raise ValueError(f"test_input_tail.{name} must be an integer of at least {minimum}")
    return value


@dataclass(frozen=True)
class TestInputTail:
    """A validated tail: ``days`` after the fold's test end, bound by ``horizon_sessions``."""

    __test__ = False  # not a pytest class despite its name

    days: int
    horizon_sessions: int

    def __post_init__(self) -> None:
        _whole(self.days, "days", minimum=1)
        if self.days > MAX_TAIL_DAYS:
            raise ValueError(f"test_input_tail.days must be at most {MAX_TAIL_DAYS}")
        _whole(self.horizon_sessions, "horizon_sessions", minimum=1)


def parse_test_input_tail(value: Any) -> TestInputTail | None:
    """The plan's ``test_input_tail`` object as a ``TestInputTail``; None when unset.

    The object must hold exactly ``days`` and ``horizon_sessions``; a tail without a horizon,
    with extra keys, or with a non-integer, negative, zero or oversized value is refused."""
    if value is None:
        return None
    if not isinstance(value, Mapping):
        raise ValueError("test_input_tail must be an object")
    keys = set(value)
    if keys != _FIELDS:
        missing = sorted(_FIELDS - keys)
        extra = sorted(str(key) for key in keys - _FIELDS)
        raise ValueError(f"test_input_tail fields: missing {missing}, unexpected {extra}")
    return TestInputTail(days=value["days"], horizon_sessions=value["horizon_sessions"])


def split_policy_entries(tail: TestInputTail | None) -> dict[str, str]:
    """The split-policy record entries for ``tail``: empty when unset, else core's key with
    the day count written as core's ``policy_tail_days`` parses it."""
    if tail is None:
        return {}
    entries = {TAIL_KEY: str(tail.days)}
    if policy_tail_days(entries) != tail.days:  # pragma: no cover - guards a core format change
        raise ValueError("core does not read the tail back as written")
    return entries


def check_tail_matches_plan(tail: TestInputTail | None, *, label_horizon_sessions: int) -> None:
    """Plan validation: a declared tail's horizon must be the plan's label horizon, which is
    the horizon core reads from the plan (through the ``split_policy`` hook) when it bounds an
    event-bounded test input; a lock may only purge more."""
    if tail is None:
        return
    if tail.horizon_sessions != label_horizon_sessions:
        raise ValueError(
            "test_input_tail.horizon_sessions must equal label_horizon_sessions"
            f" ({tail.horizon_sessions} != {label_horizon_sessions})"
        )

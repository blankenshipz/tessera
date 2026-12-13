"""Startup failures: one bounded pool of fresh attempts, with backoff (ADR 0270).

A startup failure is an attempt that ended before the stage's own work could have told us
anything about the stage:

* a reallocation before any custody work began (``provider_reallocated_before_custody``,
  ADR 0179), already classified by the live check and the Salad provider;
* an exit 1 before any custody work began, on the guardian's own record
  (``infra_salad_exit_before_custody``, ADR 0300), classified by the Salad provider; or
* a container that exited with code 1 whose output was empty or byte-identical to an
  earlier exit-1 crash in the same organisation, with the guardian's stop confirmed and the
  attempt's exposure closed. These facts are read by the same recorded-facts reader the agents'
  exit-1 rerun rule uses (``agent_campaign_ops.exit1_facts`` and ``retry_exit1_identical``),
  never from the attempt's own words or its log text. An exit 1 with new output stays a
  permanent stage failure.

Both kinds share one pool per stage: ``retry.startup_pool`` (``max_reallocation_retries`` plus
``startup_retries``). Exit-1 retries are further limited to ``startup_retries`` alone, the part
of the pool the experiment-ceiling check counts (reallocation retries stay out of that check
because a move before custody costs little or nothing; a crash that ran may have been billed).
Every attempt in the pool is inside ``retry.hold_attempts``, the count the stage's task budget
and every per-task ceiling were approved over; the campaign cap, the open-exposure rule, the
attempt-number cap and each attempt's own hold, receipt and settlement are untouched. Nothing
here creates authority, releases a hold or settles a charge.

Timing: the runner records once, when it first reads a startup failure, the failed attempt's
end (``STARTUP_FAILURE_EVENT``, its ``updated_at`` as read then). The facts wait and the backoff
are timed from that recorded value, which later writes to the row (settlement) never move.

Backoff: the next attempt after a startup failure is placed no earlier than 1, 3 and then 10
minutes after the failure's recorded end, so a burst of provider moves does not spend the whole
pool in a few minutes. It only delays; it never adds an attempt.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Mapping, Sequence
from datetime import datetime, timedelta
from typing import Any

from .campaign_infra_retry import STARTUP_POOL_CLASSES

# Recorded once per retried exit-1 attempt (match: attempt_id), when its successor is due.
STARTUP_RETRY_EVENT = "campaign.startup_retry"
# Recorded once if the campaign began stopping after that event but before the successor was
# placed: the recorded retry never ran (match: attempt_id).
STARTUP_RETRY_CANCELLED_EVENT = "campaign.startup_retry_cancelled"
# Recorded once when the runner first reads a startup failure (match: attempt_id): the failed
# attempt's end as recorded then, the time the facts wait and the backoff count from.
STARTUP_FAILURE_EVENT = "campaign.startup_failure_seen"
STARTUP_EXIT1 = "startup_exit1"
# Delay before the next attempt after the 1st, 2nd and 3rd-or-later startup failure.
BACKOFF_SECONDS = (60, 180, 600)
# How long an exit-1 crash may wait for its stop confirmation and settlement to be recorded
# before it is decided on what is known (a permanent failure, as before this rule).
FACTS_WAIT_SECONDS = 900

RETRY = "retry"
WAIT = "wait"
NO = "no"


def parse_time(stamp: Any) -> datetime | None:
    """A stored ISO time with its zone, else None (unreadable)."""
    if not isinstance(stamp, str):
        return None
    try:
        moment = datetime.fromisoformat(stamp.replace("Z", "+00:00"))
    except ValueError:
        return None
    return moment if moment.tzinfo is not None else None


def backoff_seconds(startup_failures: int) -> int:
    """Delay before the attempt that follows the ``startup_failures``-th startup failure."""
    if startup_failures <= 0:
        return 0
    return BACKOFF_SECONDS[min(startup_failures, len(BACKOFF_SECONDS)) - 1]


def backoff_until(ended_at: datetime | None, startup_failures: int) -> datetime | None:
    """When the next attempt may be placed, or None when the failure's end is unknown."""
    if ended_at is None:
        return None
    return ended_at + timedelta(seconds=backoff_seconds(startup_failures))


def backoff_due(ended_at: datetime | None, startup_failures: int, now: datetime) -> bool:
    """True once the backoff after the latest startup failure has passed. An unknown end never
    shortens the wait: it is treated as not due (the runner records the end before it asks, so
    this is a guard, not a path)."""
    until = backoff_until(ended_at, startup_failures)
    return until is not None and now >= until


def startup_used(attempts: Sequence[Mapping[str, Any]], exit1_ids: set[str]) -> int:
    """Startup failures so far: pre-custody reallocations and exits before custody (ADR 0300),
    plus exit-1 crashes already retried under this rule (``exit1_ids``, read from their recorded
    events)."""
    moved = sum(1 for a in attempts if (a["failure_class"] or "") in STARTUP_POOL_CLASSES)
    return moved + sum(1 for a in attempts if a["id"] in exit1_ids)


def exit1_room(retry: Any, attempts: Sequence[Mapping[str, Any]], exit1_ids: set[str]) -> bool:
    """Whether one more exit-1 retry fits: inside ``startup_retries`` (the part of the pool the
    experiment-ceiling check counts) and inside the shared pool."""
    exit1_used = sum(1 for a in attempts if a["id"] in exit1_ids)
    return (
        exit1_used + 1 <= retry.startup_retries
        and startup_used(attempts, exit1_ids) + 1 <= retry.startup_pool
    )


def exit1_candidate(attempt: Mapping[str, Any]) -> bool:
    """The attempt row alone says this could be a startup exit-1 crash (code 1, a container
    exit). The recorded facts then decide (:func:`exit1_verdict`)."""
    from .agent_campaign_ops import CRASH_CLASSES

    return (
        attempt.get("status") == "failed_permanent"
        and attempt.get("failure_class") in CRASH_CLASSES
        and type(attempt.get("exit_code")) is int
        and attempt.get("exit_code") == 1
    )


def exit1_verdict(
    connection: sqlite3.Connection,
    attempt: Mapping[str, Any],
    org_id: str,
    now: datetime,
    ended_at: datetime | None,
) -> str:
    """RETRY when the recorded facts make this exit-1 crash a startup failure; WAIT while its
    stop confirmation or settlement is not recorded yet (bounded by ``FACTS_WAIT_SECONDS`` from
    ``ended_at``, the failure's recorded end); NO otherwise (new output, an unconfirmed stop
    past the wait, an unknown end, any unreadable fact). Reads digests and flags only, never
    log text."""
    from .agent_campaign_ops import exit1_facts, retry_exit1_identical

    if not exit1_candidate(attempt):
        return NO
    facts = exit1_facts(connection, attempt, org_id)
    why = retry_exit1_identical(
        attempt,
        stop_confirmed=facts["stop_confirmed"],
        exposure_open=facts["exposure_open"],
        output_sha256=facts["output_sha256"],
        earlier_exit1_sha256=facts["earlier_exit1_sha256"],
        # The stage's startup pool bounds these retries instead of the agents' rerun count.
        exit1_reruns_done=0,
    )
    if why is None:
        return RETRY
    if why in {"stop_unconfirmed", "output_unknown"}:
        if ended_at is not None and now < ended_at + timedelta(seconds=FACTS_WAIT_SECONDS):
            return WAIT
    return NO


__all__ = [
    "BACKOFF_SECONDS",
    "FACTS_WAIT_SECONDS",
    "NO",
    "RETRY",
    "STARTUP_EXIT1",
    "STARTUP_FAILURE_EVENT",
    "STARTUP_RETRY_CANCELLED_EVENT",
    "STARTUP_RETRY_EVENT",
    "WAIT",
    "backoff_due",
    "backoff_seconds",
    "exit1_candidate",
    "exit1_room",
    "exit1_verdict",
    "parse_time",
    "startup_used",
]

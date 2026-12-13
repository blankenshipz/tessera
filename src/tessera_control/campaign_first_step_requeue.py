"""ADR 0308: an opt-in, time-bounded requeue for a campaign's lost first steps.

When a Salad stage's latest attempt failed under an infrastructure or startup-pool class after
the stage's own pool for that class was used up (``retry.infra_retries``, or the startup pool),
and no stage other than this one and its own inputs has any attempt (so no later stage ran),
the runner may place a fresh attempt instead of failing the stage: after the 1, 3, then
10-minute backoff (``campaign_startup_retry.backoff_seconds``) from the failure's end, while the
stage's first such requeue is less than ``salad_first_step_requeue_minutes`` old.

The operator key lives in the campaign-providers file. Absent or null (the default) turns the
rule off and the runner decides exactly as before. Each requeue is one
``FIRST_STEP_REQUEUE_EVENT`` (match: attempt_id), recorded when it is decided. Nothing here
creates authority or raises a cap: each new attempt takes its own grant and hold under the
campaign's budget cap, the 5 attempt-number cap per stage still ends a stage, a sealed holdout
is never requeued, and a stopping campaign is never requeued. The failed attempt keeps its real
class; only the stage's next placement changes.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import datetime, timedelta
from typing import Any

from .campaign_infra_retry import STARTUP_POOL_CLASSES, is_infra_class
from .campaign_startup_retry import backoff_seconds, parse_time

CONFIG_KEY = "salad_first_step_requeue_minutes"
MIN_MINUTES = 10
MAX_MINUTES = 120
FIRST_STEP_REQUEUE_EVENT = "campaign.first_step_requeued"
# Recorded once (match: attempt_id) when an eligible loss is not requeued because the window
# has closed: the stage then fails exactly as it did before this rule.
FIRST_STEP_REQUEUE_ENDED_EVENT = "campaign.first_step_requeue_ended"
# Recorded once (match: attempt_id) when the campaign began stopping after a requeue was
# decided but before its attempt was placed: the recorded requeue never ran.
FIRST_STEP_REQUEUE_CANCELLED_EVENT = "campaign.first_step_requeue_cancelled"

RETRY = "retry"
WAIT = "wait"
NO = "no"


def requeue_minutes(document: Mapping[str, Any] | None) -> int | None:
    """The operator's ``salad_first_step_requeue_minutes``: None (off) when absent or null, else
    a non-bool integer from 10 to 120. Anything else is refused at load (fail closed)."""
    value = (document or {}).get(CONFIG_KEY)
    if value is None:
        return None
    if type(value) is not int or not MIN_MINUTES <= value <= MAX_MINUTES:
        raise ValueError(
            f"{CONFIG_KEY} must be null or an integer from {MIN_MINUTES} to {MAX_MINUTES}"
        )
    return value


def eligible_class(failure_class: object) -> bool:
    """An infrastructure class (``retry.infra_retries``) or a startup-pool class (ADR 0300)."""
    return is_infra_class(failure_class) or str(failure_class or "") in STARTUP_POOL_CLASSES


def later_stage_ran(attempted: Sequence[str], key: str, inputs: set[str]) -> bool:
    """True when a stage other than ``key`` and its own (transitive) ``inputs`` has an attempt."""
    allowed = {key, *inputs}
    return any(stage not in allowed for stage in attempted)


def decide(
    records: Sequence[Mapping[str, Any]],
    ended_at: datetime,
    now: datetime,
    minutes: int,
) -> dict[str, Any] | None:
    """The requeue record for a new eligible loss, or None when the window has closed.

    ``records`` are the stage's earlier requeue payloads, oldest first. The window starts at the
    first one's ``window_started_at`` (this failure's end when there is none). An unreadable
    start closes the window (fail closed: the stage fails as before)."""
    if records:
        start = parse_time(records[0].get("window_started_at"))
        if start is None:
            return None
    else:
        start = ended_at
    if (now - start).total_seconds() >= minutes * 60:
        return None
    number = len(records) + 1
    due = ended_at + timedelta(seconds=backoff_seconds(number))
    return {
        "requeue_number": number,
        "ended_at": ended_at.isoformat(),
        "window_started_at": start.isoformat(),
        "window_minutes": minutes,
        "due_at": due.isoformat(),
    }


__all__ = [
    "CONFIG_KEY",
    "FIRST_STEP_REQUEUE_CANCELLED_EVENT",
    "FIRST_STEP_REQUEUE_ENDED_EVENT",
    "FIRST_STEP_REQUEUE_EVENT",
    "MAX_MINUTES",
    "MIN_MINUTES",
    "NO",
    "RETRY",
    "WAIT",
    "decide",
    "eligible_class",
    "later_stage_ran",
    "requeue_minutes",
]

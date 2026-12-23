"""ADR 0298: a Salad read outage before the create is a wait bounded by time, not a use.

A create that was never sent because the guardian's Salad reads (or its rate read) kept failing
(the live receipt's ``create_preflight_refusal`` is ``provider_unreadable``) is released at 0 on
the existing never-sent proof and requeued ``not_started`` while the stage's first such release
is less than ``PROVIDER_WAIT_SECONDS`` old. The next placement is held 1, 3, then 10 minutes
(``campaign_startup_retry.backoff_seconds``) from the latest release; a lease that lapsed while
the executor waited out the same outage holds it the same way. Past the window the
ordinary never-sent handling applies unchanged; the attempt-number cap still ends the stage.
Nothing here can admit a run: each new attempt takes its own grant and guardian hold.
"""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any

from .campaign_autoreconcile import NOT_STARTED
from .campaign_startup_retry import backoff_seconds
from .store import _parse_utc

PROVIDER_UNREADABLE = "provider_unreadable"
PROVIDER_UNREADABLE_BEFORE_CREATE = "provider_unreadable_before_create"
PROVIDER_WAIT_SECONDS = 3600


def _waits(attempts: list[dict[str, Any]]) -> list[dict[str, Any]]:
    marker = f"({PROVIDER_UNREADABLE_BEFORE_CREATE})"
    return [
        a
        for a in attempts
        if a["failure_class"] == NOT_STARTED and marker in (a["failure_detail"] or "")
    ]


def _at(attempt: dict[str, Any]) -> datetime | None:
    try:
        return _parse_utc(attempt["updated_at"])
    except (KeyError, TypeError, ValueError):
        return None


def _held(attempts: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """``_waits`` plus the releases before the route whose recorded executor deferral was the
    same outage (ADR 0241 addendum): both hold the next placement, only the first count
    toward ``within_window``."""
    from .campaign_salad_lease_lapse import is_queue_wait

    marker = f"executor deferral: {PROVIDER_UNREADABLE}"
    return [
        a
        for a in attempts
        if _waits([a]) or (is_queue_wait(a) and marker in (a["failure_detail"] or ""))
    ]


def within_window(others: list[dict[str, Any]], now: datetime) -> bool:
    """True while this stage's first provider-unreadable release (among ``others``, the stage's
    other attempts) is less than PROVIDER_WAIT_SECONDS old, or there is none yet. An unreadable
    timestamp closes the window (fail closed: the ordinary handling applies)."""
    waits = _waits(others)
    if not waits:
        return True
    first = _at(waits[0])
    return first is not None and (now - first).total_seconds() < PROVIDER_WAIT_SECONDS


def hold_until(attempts: list[dict[str, Any]]) -> datetime | None:
    """When the next placement may happen after the latest attempt's provider-unreadable
    release, or None when the latest attempt is not one (place as before). An unreadable
    timestamp does not hold (the attempt-number cap still bounds the stage)."""
    if not attempts or not _held(attempts[-1:]):
        return None
    latest = _at(attempts[-1])
    if latest is None:
        return None
    count = len(_held(attempts))
    return latest + timedelta(seconds=backoff_seconds(count))

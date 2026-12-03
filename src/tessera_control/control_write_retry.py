"""Bounded, jittered retry for the executor's small liveness writes to the control database.

A heartbeat, a lease renewal or a rejection record is one short ``BEGIN IMMEDIATE`` write.
With the default control busy wait (45 s) a single stalled write could hold the executor's
serial pass for most of a lease window, so renewals behind it lapsed. These writes instead wait
a short bounded time per attempt, retry with jittered backoff inside one total budget, and when
the budget is spent raise the original ``sqlite3.OperationalError`` and report the give-up, so
the caller's existing transient handling (and its caps) still applies and nothing is silent.

Only ``sqlite3.OperationalError`` is retried. Refusals (Conflict, Forbidden, NotFound) and every
other error propagate at once. A retry never changes a key, epoch or grant: the same call is
repeated, and the store re-checks authority inside each attempt.
"""

from __future__ import annotations

import random
import sqlite3
import time
from collections.abc import Callable
from typing import TypeVar

T = TypeVar("T")

ATTEMPT_LOCK_WAIT_SECONDS = 2.0
TOTAL_BUDGET_SECONDS = 12.0
MAX_ATTEMPTS = 6
BACKOFF_BASE_SECONDS = 0.1
BACKOFF_CAP_SECONDS = 1.5


def retry_control_write(
    kind: str,
    call: Callable[[], T],
    *,
    on_event: Callable[[str, str], None] | None = None,
    attempt_wait: float = ATTEMPT_LOCK_WAIT_SECONDS,
    budget: float = TOTAL_BUDGET_SECONDS,
    max_attempts: int = MAX_ATTEMPTS,
    sleep: Callable[[float], None] = time.sleep,
    clock: Callable[[], float] = time.monotonic,
    rng: Callable[[], float] = random.random,
) -> T:
    """Run ``call`` with a short lock wait per attempt; retry lock stalls with jittered backoff."""
    from .store import bounded_lock_wait

    started = clock()
    attempt = 0
    while True:
        attempt += 1
        try:
            with bounded_lock_wait(attempt_wait):
                result = call()
        except sqlite3.OperationalError as error:
            elapsed = clock() - started
            delay = min(BACKOFF_CAP_SECONDS, BACKOFF_BASE_SECONDS * 2 ** (attempt - 1))
            delay *= 0.5 + 0.5 * rng()
            if attempt >= max_attempts or elapsed + delay >= budget:
                if on_event is not None:
                    on_event(
                        "control_write_gave_up",
                        f"{kind} {type(error).__name__} after {attempt} attempts, {elapsed:.1f}s",
                    )
                raise
            sleep(delay)
            continue
        if attempt > 1 and on_event is not None:
            on_event("control_write_retried", f"{kind} succeeded on attempt {attempt}")
        return result

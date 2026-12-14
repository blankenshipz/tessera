"""Bounded, jittered retry for the executor's small liveness writes to the control database.

A heartbeat, a lease renewal or a rejection record is one short ``BEGIN IMMEDIATE`` write.
With the default control busy wait (45 s) a single stalled write could hold the executor's
serial pass for most of a lease window, so renewals behind it lapsed. These writes instead wait
a short bounded time per attempt, retry with jittered backoff inside one total budget, and when
the budget is spent raise the original ``sqlite3.OperationalError`` and report the give-up, so
the caller's existing transient handling (and its caps) still applies and nothing is silent.

Only a lock or busy ``sqlite3.OperationalError`` ("database is locked", SQLITE_BUSY or
SQLITE_LOCKED) is retried. Read-only, disk-full, cannot-open and every other error, and every
refusal (Conflict, Forbidden, NotFound), propagate at once.

Each attempt repeats the same call and the store re-checks authority, epoch, grant and hard
expiry inside it. The callers build a fresh idempotency key per attempt; that is safe because a
failed attempt rolls its whole transaction back (no idempotency row, no event survives), and a
repeated heartbeat, renewal (capped at the hard expiry) or rejection record (deduplicated
inside its transaction) is harmless even after an ambiguous failure.

Worst case per call: the budget is checked before each backoff sleep, so the last attempt may
start just under ``TOTAL_BUDGET_SECONDS`` and itself wait up to about two lock waits
(``BEGIN IMMEDIATE`` and ``COMMIT``): roughly
``TOTAL_BUDGET_SECONDS + 2 * ATTEMPT_LOCK_WAIT_SECONDS``
(16 s), never the old 45 s per statement. The ``_Keepalive`` thread calls this from its own thread
and its give-up entries reach the executor journal through ``on_event``.
"""

from __future__ import annotations

import random
import sqlite3
import time
from collections.abc import Callable
from typing import TypeVar

from .sqlite_diagnostics import log_sqlite_error

T = TypeVar("T")

ATTEMPT_LOCK_WAIT_SECONDS = 2.0
TOTAL_BUDGET_SECONDS = 12.0
MAX_ATTEMPTS = 6
BACKOFF_BASE_SECONDS = 0.1
BACKOFF_CAP_SECONDS = 1.5
# v0.149.0 item 2: a lease renewal whose soft lease has under LOW_SOFT_LIFE_SECONDS left may keep
# trying for RENEWAL_LOW_LIFE_BUDGET_SECONDS in all (same per-attempt lock wait), so a control
# stall of 12-20 s does not cost the lease. Heartbeats and every other write keep the default.
LOW_SOFT_LIFE_SECONDS = 60.0
RENEWAL_LOW_LIFE_BUDGET_SECONDS = 20.0
RENEWAL_LOW_LIFE_MAX_ATTEMPTS = 10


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
    lease_soft_seconds_left: float | None = None,
) -> T:
    """Run ``call`` with a short lock wait per attempt; retry lock stalls with jittered backoff.

    ``lease_soft_seconds_left`` is given only by a lease renewal: under ``LOW_SOFT_LIFE_SECONDS``
    the total budget rises to ``RENEWAL_LOW_LIFE_BUDGET_SECONDS`` (attempt wait unchanged)."""
    from .store import _lock_wait_ran_out, bounded_lock_wait

    if lease_soft_seconds_left is not None and lease_soft_seconds_left < LOW_SOFT_LIFE_SECONDS:
        budget = max(budget, RENEWAL_LOW_LIFE_BUDGET_SECONDS)
        max_attempts = max(max_attempts, RENEWAL_LOW_LIFE_MAX_ATTEMPTS)

    started = clock()
    attempt = 0
    while True:
        attempt += 1
        try:
            with bounded_lock_wait(attempt_wait):
                result = call()
        except sqlite3.OperationalError as error:
            if not _lock_wait_ran_out(error):
                raise
            elapsed = clock() - started
            delay = min(BACKOFF_CAP_SECONDS, BACKOFF_BASE_SECONDS * 2 ** (attempt - 1))
            delay *= 0.5 + 0.5 * rng()
            if attempt >= max_attempts or elapsed + delay >= budget:
                log_sqlite_error(error, label=kind, started=started, clock=clock)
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

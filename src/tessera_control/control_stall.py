"""In-process record of control database stalls (v0.149.0, item 2).

``tessera serve`` hosts both control's writers and the campaign runner, so the process that
judges a lease's lapse is the one that measured how long its own database work held or waited
for the lock. This module keeps those wall-clock intervals (each at least
``MIN_STALL_SECONDS``) so a lease or heartbeat that aged only because control itself was
stalled can be credited, within caps, before any route effect exists.

The record is empty at process start (no credit after a restart: today's behaviour), bounded
to ``MAX_INTERVALS`` intervals and ``HISTORY_SECONDS`` of history, thread-safe, and never
raises into its callers.
"""

from __future__ import annotations

import logging
import threading
import time
from collections import deque
from datetime import datetime

log = logging.getLogger(__name__)

# The executor's per-try lock wait (``control_write_retry``): shorter holds never cost a try.
MIN_STALL_SECONDS = 2.0
MAX_INTERVALS = 256
HISTORY_SECONDS = 30 * 60

_lock = threading.Lock()
_intervals: deque[tuple[float, float]] = deque(maxlen=MAX_INTERVALS)


def _seconds(value: datetime | float) -> float:
    if isinstance(value, datetime):
        return value.timestamp()
    return float(value)


def _forget(now: float) -> None:
    cutoff = now - HISTORY_SECONDS
    if any(end < cutoff for _start, end in _intervals):
        kept = [interval for interval in _intervals if interval[1] >= cutoff]
        _intervals.clear()
        _intervals.extend(kept)


def note(started: datetime | float, ended: datetime | float) -> None:
    """Record that this process held or waited for the database lock from ``started`` to
    ``ended`` (wall clock); ignored below ``MIN_STALL_SECONDS``. Never raises."""
    try:
        start, end = _seconds(started), _seconds(ended)
        if not end - start >= MIN_STALL_SECONDS:
            return
        with _lock:
            _intervals.append((start, end))
            _forget(time.time())
    except Exception as error:  # noqa: BLE001 - a measurement never breaks control's work
        log.debug("control stall not recorded: %s", type(error).__name__)


def note_monotonic(started_monotonic: float, ended_monotonic: float | None = None) -> None:
    """``note`` for a span measured on ``time.monotonic()``, anchored at the wall clock now."""
    try:
        now_mono = time.monotonic()
        end_mono = now_mono if ended_monotonic is None else ended_monotonic
        duration = end_mono - started_monotonic
        if not duration >= MIN_STALL_SECONDS:
            return
        end_wall = time.time() - (now_mono - end_mono)
        note(end_wall - duration, end_wall)
    except Exception as error:  # noqa: BLE001 - as ``note``
        log.debug("control stall not recorded: %s", type(error).__name__)


def stalled_seconds(since: datetime | float, until: datetime | float) -> float:
    """Seconds of ``[since, until]`` covered by recorded stalls (overlaps merged); 0 on any
    unreadable input."""
    try:
        lo, hi = _seconds(since), _seconds(until)
        if not hi > lo:
            return 0.0
        with _lock:
            _forget(time.time())
            spans = sorted(
                (max(start, lo), min(end, hi))
                for start, end in _intervals
                if end > lo and start < hi
            )
        total = 0.0
        current_start: float | None = None
        current_end = 0.0
        for start, end in spans:
            if current_start is None or start > current_end:
                if current_start is not None:
                    total += current_end - current_start
                current_start, current_end = start, end
            else:
                current_end = max(current_end, end)
        if current_start is not None:
            total += current_end - current_start
        return total
    except Exception as error:  # noqa: BLE001 - no credit on unreadable input
        log.debug("control stalls not read: %s", type(error).__name__)
        return 0.0


def clear() -> None:
    """Forget every interval (tests)."""
    with _lock:
        _intervals.clear()

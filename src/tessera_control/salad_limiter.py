"""The guardian's own Salad request limiter (v0.150.0, lane 5).

Pure and in-memory: a sliding 60 s window and a 10 s burst window of send times, a 429
penalty with a reduced effective limit, and a service-wide circuit breaker for 5xx,
timeouts and connection failures. Four priority classes:

- ``P0`` effect: a stop and the reads inside a stopping tick. Always admitted, never
  delayed, also while the breaker is open or a 429 penalty runs. Counted like any other.
- ``P1`` binding: bind, fresh custody read, close check, probe, a strict price read, a
  promoted poll. Admitted while the 60 s count is below ``L - 10``.
- ``P2`` poll: a loop tick or loop price refresh. Below ``L - 30``.
- ``P3`` background: absence, list, events, logs, operator reads, settled delete. Below
  ``L - 50``.

``admit`` has no side effect; ``note_send`` counts a request just before (or, when the
transport reports it, as) it is sent; ``note_result`` feeds the penalty and the breaker.
The limiter never sleeps: a caller that may wait does so itself, outside a pass.

With a shared ledger (``salad_request_ledger``, ADR 0349: a guardian of more than four frames)
the executor's live checks are counted too: P1, P2 and P3 also need room under the shared limit
with the same reserves. P0 never asks. Without a usable ledger only the own limit applies.
"""

from __future__ import annotations

import random
import threading
import time
from collections import deque

from .salad_request_ledger import GUARDIAN, RequestLedger

DEFAULT_REQUESTS_PER_MINUTE = 150
# Never below the largest class reserve (P3's 50) plus room: at 60 the polls (P2) keep 30 and
# the background reads (P3) keep 10 a minute. It equals LIMIT_FLOOR, the 429 penalty's floor.
MIN_REQUESTS_PER_MINUTE = 60
MAX_REQUESTS_PER_MINUTE = 220

CLASSES = ("P0", "P1", "P2", "P3")
# Room each class leaves free in the 60 s window (P0 is never refused).
RESERVED = {"P1": 10, "P2": 30, "P3": 50}
WINDOW_SECONDS = 60.0
BURST_SECONDS = 10.0
# Burst room each class leaves free in the 10 s window (of ``limit // 4``).
BURST_RESERVED = {"P1": 0, "P2": 2, "P3": 4}

RETRY_AFTER_CAP_SECONDS = 60
BACKOFF_SECONDS = (2, 4, 8, 16, 30)
LIMIT_FLOOR = 60
RESTORE_PER_MINUTE = 10
assert MIN_REQUESTS_PER_MINUTE >= LIMIT_FLOOR > max(RESERVED.values())
PENALTY_P1_SPACING_SECONDS = 2.0

BREAKER_CONSECUTIVE = 5
BREAKER_WINDOW_SECONDS = 30.0
BREAKER_MIN_REQUESTS = 10
BREAKER_PROBE_SECONDS = 5.0
BREAKER_PROBE_MAX_SECONDS = 30.0
BREAKER_P1_SPACING_SECONDS = 1.0
BREAKER_CLOSE_SUCCESSES = 2

FAILURE_OUTCOMES = frozenset({"5xx", "timeout", "connect", "reset"})
# Outcomes where the provider answered (the breaker counts them as successes).
ANSWERED_OUTCOMES = frozenset({"2xx", "3xx", "404", "4xx", "malformed"})


def validate_requests_per_minute(value):
    """Refuse an out-of-range ``salad_requests_per_minute`` with its closed name."""
    if type(value) is not int or not MIN_REQUESTS_PER_MINUTE <= value <= MAX_REQUESTS_PER_MINUTE:
        raise ValueError("invalid_salad_requests_per_minute")
    return value


class SaladLimiter:
    """Thread-safe (daemon threads send too); every time comes from the injected clock."""

    def __init__(
        self,
        limit=DEFAULT_REQUESTS_PER_MINUTE,
        *,
        clock=time.monotonic,
        rng=None,
        shared: RequestLedger | None = None,
    ):
        self.limit = validate_requests_per_minute(limit)
        self.shared = shared
        self._clock = clock
        self._rng = rng if rng is not None else random.random
        self._lock = threading.Lock()
        self._sends = deque()  # send times within WINDOW_SECONDS
        self._effective = self.limit
        self._restore_from = None  # time from which clean minutes count
        self._penalty_until = None
        self._consecutive_429 = 0
        self._last_429_at = None
        self._last_p1_at = None
        self._results = deque()  # (time, failed) within BREAKER_WINDOW_SECONDS
        self._consecutive_failures = 0
        self._open = False
        self._close_successes = 0
        self._probe_interval = BREAKER_PROBE_SECONDS
        self._next_probe_at = None
        self._opened_total = 0
        self._deferred = {name: 0 for name in CLASSES}
        self._promoted = 0

    # -- internal, lock held ------------------------------------------------------------
    def _prune(self, now):
        while self._sends and self._sends[0] <= now - WINDOW_SECONDS:
            self._sends.popleft()
        while self._results and self._results[0][0] <= now - BREAKER_WINDOW_SECONDS:
            self._results.popleft()
        if self._penalty_until is not None and now >= self._penalty_until:
            self._penalty_until = None
        if self._effective < self.limit and self._restore_from is not None:
            minutes = int((now - self._restore_from) // 60)
            if minutes > 0:
                self._effective = min(self.limit, self._effective + RESTORE_PER_MINUTE * minutes)
                self._restore_from += 60 * minutes
                if self._effective >= self.limit:
                    self._restore_from = None

    def _burst_count(self, now):
        return sum(1 for at in self._sends if at > now - BURST_SECONDS)

    def _admit(self, cls, n, now):
        if cls == "P0":
            return True
        if cls not in RESERVED:
            cls = "P3"
        n = max(1, int(n))
        limit = self._effective
        if len(self._sends) + n > max(0, limit - RESERVED[cls]):
            return False
        burst = max(1, limit // 4 - BURST_RESERVED[cls])
        if self._burst_count(now) + n > burst:
            return False
        if self._penalty_until is not None:
            if cls != "P1":
                return False
            if self._last_p1_at is not None and now - self._last_p1_at < (
                PENALTY_P1_SPACING_SECONDS
            ):
                return False
        if self._open:
            if cls == "P3":
                return False
            if cls == "P2":
                return self._next_probe_at is None or now >= self._next_probe_at
            if self._last_p1_at is not None and now - self._last_p1_at < (
                BREAKER_P1_SPACING_SECONDS
            ):
                return False
        return True

    # -- public -------------------------------------------------------------------------
    def admit(self, cls, n=1):
        """Whether ``n`` requests of class ``cls`` may be sent now. No side effect."""
        with self._lock:
            now = self._clock()
            self._prune(now)
            if not self._admit(cls, n, now):
                return False
            own = len(self._sends)
        if self.shared is None or cls == "P0":
            return True
        others = self.shared.others(GUARDIAN)
        room = self.shared.limit - RESERVED.get(cls, RESERVED["P3"])
        return others is None or own + others + max(1, int(n)) <= room

    def note_send(self, cls):
        """Count one request (every class, P0 included)."""
        with self._lock:
            now = self._clock()
            self._prune(now)
            self._sends.append(now)
            if cls == "P1":
                self._last_p1_at = now
            elif cls == "P2" and self._open:
                # The breaker's probe: the next one waits longer (doubling to the cap).
                self._probe_interval = min(BREAKER_PROBE_MAX_SECONDS, self._probe_interval * 2)
                self._next_probe_at = now + self._probe_interval
        if self.shared is not None:
            self.shared.record(GUARDIAN)

    def note_result(self, outcome, retry_after=None):
        """A request's closed outcome token (and Retry-After seconds when the answer had one)."""
        with self._lock:
            now = self._clock()
            self._prune(now)
            if outcome == "429":
                self._consecutive_429 += 1
                self._last_429_at = now
                if type(retry_after) is int and retry_after >= 0:
                    wait = float(min(retry_after, RETRY_AFTER_CAP_SECONDS))
                else:
                    step = min(self._consecutive_429, len(BACKOFF_SECONDS)) - 1
                    wait = BACKOFF_SECONDS[step] * (0.5 + 0.5 * self._rng())
                until = now + wait
                if self._penalty_until is None or until > self._penalty_until:
                    self._penalty_until = until
                self._effective = max(min(LIMIT_FLOOR, self.limit), self._effective // 2)
                self._restore_from = now
                return
            if outcome in FAILURE_OUTCOMES:
                failed = True
            elif outcome in ANSWERED_OUTCOMES:
                failed = False
                self._consecutive_429 = 0
            else:
                return  # never sent ("local"): neither a success nor a failure
            self._results.append((now, failed))
            if failed:
                self._consecutive_failures += 1
                self._close_successes = 0
                total = len(self._results)
                bad = sum(1 for _, f in self._results if f)
                if not self._open and (
                    self._consecutive_failures >= BREAKER_CONSECUTIVE
                    or (total >= BREAKER_MIN_REQUESTS and 2 * bad >= total)
                ):
                    self._open = True
                    self._opened_total += 1
                    self._probe_interval = BREAKER_PROBE_SECONDS
                    self._next_probe_at = now + BREAKER_PROBE_SECONDS
            else:
                self._consecutive_failures = 0
                if self._open:
                    self._close_successes += 1
                    if self._close_successes >= BREAKER_CLOSE_SUCCESSES:
                        self._open = False
                        self._close_successes = 0
                        self._next_probe_at = None
                        self._probe_interval = BREAKER_PROBE_SECONDS
                        self._results.clear()

    def note_deferred(self, cls):
        with self._lock:
            if cls in self._deferred:
                self._deferred[cls] += 1

    def note_promoted(self):
        with self._lock:
            self._promoted += 1

    @property
    def is_open(self):
        with self._lock:
            return self._open

    def stats(self):
        """The ``limiter`` block (integers, closed tokens and monotonic seconds only)."""
        shared = {}
        if self.shared is not None:
            # None: the shared ledger could not be read just now (the own limit still applies).
            shared["shared_limit"] = self.shared.limit
            shared["others_in_window_60s"] = self.shared.others(GUARDIAN)
        with self._lock:
            now = self._clock()
            self._prune(now)
            state = "open" if self._open else "penalty" if self._penalty_until else "closed"
            return {
                "limit": self.limit,
                "effective_limit": self._effective,
                "in_window_60s": len(self._sends),
                "deferred": dict(self._deferred),
                "promoted_polls": self._promoted,
                "state": state,
                "opened_total": self._opened_total,
                # Monotonic seconds (this limiter's clock), not wall time: named apart from the
                # call counter's wall-clock ``last_429_at`` in the same health block.
                "penalty_until_monotonic": self._penalty_until,
                "last_429_monotonic": self._last_429_at,
                **shared,
            }

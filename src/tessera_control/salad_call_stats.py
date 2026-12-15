"""In-memory counter of the guardian's own Salad API requests (ADR 0320).

The transport reports every request it attempts through an observer: a closed request
kind, a closed outcome token, the elapsed seconds and a few boolean flags. The guardian
adds a closed purpose (why it asked). Nothing else is kept: no organization, project,
group name, provider id, path, header or body. The counter never changes a request,
result, retry or timing; it is memory only and resets with the process.
"""

from __future__ import annotations

import math
import threading
from collections import deque

SCHEMA = "tessera.guardian-salad-calls.v1"

KINDS = frozenset(
    {
        "availability",
        "create",
        "delete",
        "gpu_classes",
        "list",
        "other",
        "quotas",
        "read_events",
        "read_group",
        "read_instance",
        "read_logs",
        "start",
        "stop",
    }
)
OUTCOMES = frozenset(
    {"2xx", "404", "429", "4xx", "5xx", "3xx", "timeout", "connect", "reset", "malformed", "local"}
)
PURPOSES = frozenset(
    {
        "price",
        "poll",
        "poll_stopping",
        "custody_fresh",
        "bind",
        "probe",
        "close_check",
        "stop",
        "delete",
        "list",
        "absence",
        "events",
        "logs",
        "operator_read",
        "other",
    }
)

MINUTE_SECONDS = 60
COMPLETE_MINUTES = 5
SAMPLE_CAP = 512
SLIDING_SECONDS = 60


def stale_resend(outcome, flags):
    """True when one reported request was two on the wire: a reused kept connection was
    stale, and the request was sent again on a new connection that did connect."""
    return (
        isinstance(flags, dict)
        and flags.get("stale_retry") is True
        and outcome not in ("connect", "local")
    )


def outcome_for_status(status):
    """The closed outcome token for an HTTP status the provider answered with."""
    if type(status) is not int:
        return "malformed"
    if 200 <= status < 300:
        return "2xx"
    if status == 404:
        return "404"
    if status == 429:
        return "429"
    if 300 <= status < 400:
        return "3xx"
    if 400 <= status < 500:
        return "4xx"
    if 500 <= status < 600:
        return "5xx"
    return "malformed"


def _nearest_rank(ordered, percent):
    if not ordered:
        return None
    rank = max(1, math.ceil(percent / 100 * len(ordered)))
    return ordered[rank - 1]


def _new_bucket(start):
    return {"start": start, "total": 0, "by_kind": {}, "by_purpose": {}}


def _new_kind():
    return {"n": 0, "outcomes": {}, "samples": [], "samples_capped": False}


def _kind_block(kind):
    ordered = sorted(kind["samples"])
    return {
        "n": kind["n"],
        "outcomes": dict(sorted(kind["outcomes"].items())),
        "p50_ms": _nearest_rank(ordered, 50),
        "p95_ms": _nearest_rank(ordered, 95),
        "max_ms": ordered[-1] if ordered else None,
        "samples_capped": kind["samples_capped"],
    }


def _merge_kind(into, kind):
    into["n"] += kind["n"]
    for outcome, count in kind["outcomes"].items():
        into["outcomes"][outcome] = into["outcomes"].get(outcome, 0) + count
    room = SAMPLE_CAP * COMPLETE_MINUTES - len(into["samples"])
    into["samples"].extend(kind["samples"][: max(0, room)])
    into["samples_capped"] = into["samples_capped"] or kind["samples_capped"]


class SaladCallStats:
    """Thread-safe per-minute request counts (daemon threads report too)."""

    def __init__(self, now):
        self._lock = threading.Lock()
        self._since = now
        self._buckets = {}  # minute start (int) -> bucket
        self._sends = deque()  # send times within the last SLIDING_SECONDS
        self._total = 0
        self._rate_limited_total = 0
        self._last_429_at = None
        self._retry_after_seen = 0
        self._retry_after_last = None
        self._html_bodies_total = 0
        self._peak_minute_total = 0
        self._peak_sliding = 0
        self._stale_reconnects_total = 0

    @staticmethod
    def _minute(now):
        return int(now // MINUTE_SECONDS) * MINUTE_SECONDS

    def _prune(self, now):
        current = self._minute(now)
        oldest = current - COMPLETE_MINUTES * MINUTE_SECONDS
        for start in [s for s in self._buckets if s < oldest]:
            del self._buckets[start]
        while self._sends and self._sends[0] <= now - SLIDING_SECONDS:
            self._sends.popleft()

    def note(self, kind, purpose, outcome, seconds, flags, now):
        """Count one request. Unknown tokens are counted as ``other``/``local``, never kept."""
        kind = kind if kind in KINDS else "other"
        purpose = purpose if purpose in PURPOSES else "other"
        outcome = outcome if outcome in OUTCOMES else "local"
        flags = flags if isinstance(flags, dict) else {}
        sample = None
        if type(seconds) in (int, float) and math.isfinite(seconds) and seconds >= 0:
            sample = int(round(seconds * 1000))
        retry_after = flags.get("retry_after")
        with self._lock:
            self._prune(now)
            start = self._minute(now)
            bucket = self._buckets.get(start)
            if bucket is None:
                bucket = self._buckets[start] = _new_bucket(start)
            bucket["total"] += 1
            entry = bucket["by_kind"].setdefault(kind, _new_kind())
            entry["n"] += 1
            entry["outcomes"][outcome] = entry["outcomes"].get(outcome, 0) + 1
            if sample is not None:
                if len(entry["samples"]) < SAMPLE_CAP:
                    entry["samples"].append(sample)
                else:
                    entry["samples_capped"] = True
            bucket["by_purpose"][purpose] = bucket["by_purpose"].get(purpose, 0) + 1
            self._sends.append(now)
            self._total += 1
            if outcome == "429":
                self._rate_limited_total += 1
                self._last_429_at = now
            if type(retry_after) is int and retry_after >= 0:
                self._retry_after_seen += 1
                self._retry_after_last = retry_after
            if flags.get("html") is True:
                self._html_bodies_total += 1
            if flags.get("stale_retry") is True:
                self._stale_reconnects_total += 1
                if stale_resend(outcome, flags):
                    # The stale first attempt was its own wire request: count it too (as a
                    # ``reset`` of the same kind and purpose, without a latency sample).
                    bucket["total"] += 1
                    entry["n"] += 1
                    entry["outcomes"]["reset"] = entry["outcomes"].get("reset", 0) + 1
                    bucket["by_purpose"][purpose] += 1
                    self._sends.append(now)
                    self._total += 1
            self._peak_minute_total = max(self._peak_minute_total, bucket["total"])
            self._peak_sliding = max(self._peak_sliding, len(self._sends))

    def _minutes(self, now):
        current = self._minute(now)
        starts = [current - i * MINUTE_SECONDS for i in range(COMPLETE_MINUTES, -1, -1)]
        return [(s, self._buckets.get(s) or _new_bucket(s), s != current) for s in starts]

    @staticmethod
    def _last_5m(minutes):
        merged = {"total": 0, "by_kind": {}, "by_purpose": {}}
        for _, bucket, complete in minutes:
            if not complete:
                continue
            merged["total"] += bucket["total"]
            for name, kind in bucket["by_kind"].items():
                _merge_kind(merged["by_kind"].setdefault(name, _new_kind()), kind)
            for name, count in bucket["by_purpose"].items():
                merged["by_purpose"][name] = merged["by_purpose"].get(name, 0) + count
        return merged

    def snapshot(self, now):
        """The full ``salad_calls`` block for the health file."""
        with self._lock:
            self._prune(now)
            minutes = self._minutes(now)
            merged = self._last_5m(minutes)
            return {
                "schema": SCHEMA,
                "now": now,
                "since": self._since,
                "total": self._total,
                "sliding_60s": len(self._sends),
                "peak_sliding_60s": self._peak_sliding,
                "peak_minute_total": self._peak_minute_total,
                "rate_limited_total": self._rate_limited_total,
                "last_429_at": self._last_429_at,
                "retry_after": {
                    "seen": self._retry_after_seen,
                    "last_seconds": self._retry_after_last,
                },
                "html_bodies_total": self._html_bodies_total,
                "stale_reconnects_total": self._stale_reconnects_total,
                "minutes": [
                    {
                        "start": start,
                        "complete": complete,
                        "total": bucket["total"],
                        "by_kind": {
                            k: _kind_block(v) for k, v in sorted(bucket["by_kind"].items())
                        },
                        "by_purpose": dict(sorted(bucket["by_purpose"].items())),
                    }
                    for start, bucket, complete in minutes
                ],
                "last_5m": {
                    "total": merged["total"],
                    "by_kind": {k: _kind_block(v) for k, v in sorted(merged["by_kind"].items())},
                    "by_purpose": dict(sorted(merged["by_purpose"].items())),
                },
            }

    def summary(self, now):
        """The compact block for the capacity answer (a handful of integers)."""
        with self._lock:
            self._prune(now)
            minutes = self._minutes(now)
            complete = [bucket for _, bucket, done in minutes if done]
            outcomes = {}
            for bucket in complete:
                for kind in bucket["by_kind"].values():
                    for outcome, count in kind["outcomes"].items():
                        outcomes[outcome] = outcomes.get(outcome, 0) + count
            return {
                "sliding_60s": len(self._sends),
                "last_minute_total": complete[-1]["total"],
                "last_5m_total": sum(bucket["total"] for bucket in complete),
                "rate_limited_5m": outcomes.get("429", 0),
                "timeouts_5m": outcomes.get("timeout", 0),
            }

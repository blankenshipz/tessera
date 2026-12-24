"""Timestamp synchronization checks over an episode manifest. Pure Python, no media access."""

from __future__ import annotations

import math
from itertools import pairwise
from typing import Any, Literal

from tessera_robotics.models import StrictModel

from tessera_robotics_datasets.schema import EpisodeManifest, StreamDescriptor

NS_PER_MS = 1_000_000
NS_PER_S = 1_000_000_000

SyncIssueCode = Literal[
    "clock_skew",
    "no_timed_stream",
    "duration_mismatch",
    "non_monotonic_timestamps",
    "timestamp_out_of_bounds",
    "timestamp_count_mismatch",
    "excess_jitter",
    "frame_count_mismatch",
    "excess_dropped_frames",
    "stream_out_of_bounds",
    "event_out_of_bounds",
    "unpaired_intervention",
]


class SyncIssue(StrictModel):
    code: SyncIssueCode
    message: str
    stream_id: str | None = None
    event_index: int | None = None


class SyncCheckReport(StrictModel):
    """``timestamps_checked`` is False if any stream lists too few timestamps to check their order
    and jitter. ``passed`` then does not cover those checks for that stream:
    ``stats["streams"][id]["timestamps_checked"]`` says which one.

    ``timestamps_complete`` is True only if every stream lists a timestamp for every frame.
    Otherwise ``timestamps_checked`` may be True for a sample as small as two timestamps: only the
    listed ones were checked, and a gap of whole periods between them is not reported."""

    passed: bool
    timestamps_checked: bool
    timestamps_complete: bool
    issues: tuple[SyncIssue, ...]
    stats: dict[str, Any]


def _max_jitter_ns(stamps: tuple[int, ...], period_ns: float, dropped: int | None) -> float:
    """Largest deviation of an interval from a whole number of nominal periods.

    With every frame listed, ``dropped`` is the number of declared drops: only that many
    extra periods are excused, largest gaps first, so an undeclared gap counts as jitter. With a
    sample (``dropped`` None) the stride is unknown, so any whole number of periods is accepted.
    """
    worst = 0.0
    for gap in sorted((later - earlier for earlier, later in pairwise(stamps)), reverse=True):
        extra = max(0, round(gap / period_ns) - 1)
        if dropped is not None:
            extra = min(extra, dropped)
            dropped -= extra
        worst = max(worst, abs(gap - (extra + 1) * period_ns))
    return worst


def _check_stream(
    stream: StreamDescriptor, max_drop_ratio: float, max_jitter_ms: float
) -> tuple[list[SyncIssue], dict[str, Any]]:
    issues: list[SyncIssue] = []
    stats: dict[str, Any] = {}

    def add(code: SyncIssueCode, message: str) -> None:
        issues.append(SyncIssue(code=code, message=message, stream_id=stream.stream_id))

    stamps = stream.timestamps_ns or ()
    complete = len(stamps) == stream.frame_count
    monotonic = all(later > earlier for earlier, later in pairwise(stamps))
    stats["timestamps_checked"] = complete or len(stamps) > 1
    stats["timestamps_complete"] = complete
    if stamps:
        if not monotonic:
            add("non_monotonic_timestamps", "timestamps must be strictly increasing")
        if min(stamps) < stream.start_timestamp_ns or max(stamps) > stream.end_timestamp_ns:
            add("timestamp_out_of_bounds", "a timestamp is outside the stream's start and end")
        if len(stamps) > stream.frame_count:
            add("timestamp_count_mismatch", "more timestamps are listed than frames")
    if stream.nominal_hz is None:
        return issues, stats

    if len(stamps) > 1 and monotonic:
        dropped = stream.dropped_frame_count if complete else None
        jitter = _max_jitter_ns(stamps, NS_PER_S / stream.nominal_hz, dropped) / NS_PER_MS
        stats["max_jitter_ms"] = jitter
        if jitter > max_jitter_ms:
            add("excess_jitter", f"interval jitter {jitter:.3f} ms exceeds {max_jitter_ms} ms")

    # First and last frame are both counted, so a span of n periods holds n + 1 frames. One frame
    # of slack also admits an end timestamp taken after the last frame's period.
    span = stream.end_timestamp_ns - stream.start_timestamp_ns
    expected = round(span * stream.nominal_hz / NS_PER_S) + 1
    recorded = stream.frame_count + stream.dropped_frame_count
    # Undeclared missing frames count against the drop budget, exactly like declared ones.
    missing = max(stream.dropped_frame_count, expected - 1 - stream.frame_count)
    ratio = missing / max(expected, recorded)
    stats |= {"expected_frame_count": expected, "dropped_frame_ratio": ratio}
    if abs(recorded - expected) > max(1.0, max_drop_ratio * expected):
        add("frame_count_mismatch", f"{recorded} frames including drops, expected {expected}")
    if ratio > max_drop_ratio:
        add("excess_dropped_frames", f"dropped frame ratio {ratio:.4f} exceeds {max_drop_ratio}")
    return issues, stats


def _check_events(episode: EpisodeManifest, start: int, end: int) -> list[SyncIssue]:
    issues: list[SyncIssue] = []

    def add(code: SyncIssueCode, message: str, index: int) -> None:
        issues.append(SyncIssue(code=code, message=message, event_index=index))

    open_start: int | None = None
    ordered = sorted(enumerate(episode.events), key=lambda pair: pair[1].timestamp_ns)
    for index, event in ordered:
        if not start <= event.timestamp_ns <= end:
            add("event_out_of_bounds", f"{event.event_type} is outside the episode", index)
        if event.event_type == "intervention_start":
            if open_start is not None:
                add("unpaired_intervention", "intervention_start has no end", open_start)
            open_start = index
        elif event.event_type == "intervention_end":
            if open_start is None:
                add("unpaired_intervention", "intervention_end has no start", index)
            open_start = None
    if open_start is not None:
        add("unpaired_intervention", "intervention_start has no end", open_start)
    return issues


def check_episode_sync(
    episode: EpisodeManifest,
    max_clock_skew_ms: float = 20.0,
    max_dropped_frame_ratio: float = 0.02,
    max_jitter_ms: float = 15.0,
) -> SyncCheckReport:
    """Check stream alignment, frame counts, jitter, drops and event times of one episode.

    The episode spans the earliest start to the latest end of its rated streams; a stream without
    ``nominal_hz`` only has to lie inside it. Timestamps are compared as declared: the check does
    not convert between clock domains, and lists them in ``stats``.
    """
    for name, limit in (
        ("max_clock_skew_ms", max_clock_skew_ms),
        ("max_dropped_frame_ratio", max_dropped_frame_ratio),
        ("max_jitter_ms", max_jitter_ms),
    ):
        if not math.isfinite(limit) or limit < 0:
            raise ValueError(f"{name} must be finite and not negative")

    issues: list[SyncIssue] = []
    stream_stats: dict[str, Any] = {}
    for stream in episode.streams:
        found, stream_stats[stream.stream_id] = _check_stream(
            stream, max_dropped_frame_ratio, max_jitter_ms
        )
        issues += found

    rated = [stream for stream in episode.streams if stream.nominal_hz is not None]
    if not rated:
        issues.append(
            SyncIssue(code="no_timed_stream", message="no stream with a nominal rate to align")
        )
    reference = rated or list(episode.streams)
    starts = [stream.start_timestamp_ns for stream in reference]
    ends = [stream.end_timestamp_ns for stream in reference]
    start, end = min(starts), max(ends)
    skews = {"start": (max(starts) - start) / NS_PER_MS, "end": (end - min(ends)) / NS_PER_MS}
    for side, skew in skews.items():
        if skew > max_clock_skew_ms:
            issues.append(
                SyncIssue(
                    code="clock_skew",
                    message=f"stream {side}s differ by {skew:.3f} ms, over {max_clock_skew_ms} ms",
                )
            )
    if abs((end - start) - episode.duration_ns) > max_clock_skew_ms * NS_PER_MS:
        issues.append(
            SyncIssue(code="duration_mismatch", message="duration_ns does not match the streams")
        )
    for stream in episode.streams:
        if stream.start_timestamp_ns < start or stream.end_timestamp_ns > end:
            issues.append(
                SyncIssue(
                    code="stream_out_of_bounds",
                    message="stream is outside the episode",
                    stream_id=stream.stream_id,
                )
            )
    issues += _check_events(episode, start, end)
    return SyncCheckReport(
        passed=not issues,
        timestamps_checked=all(item["timestamps_checked"] for item in stream_stats.values()),
        timestamps_complete=all(item["timestamps_complete"] for item in stream_stats.values()),
        issues=tuple(issues),
        stats={
            "start_timestamp_ns": start,
            "end_timestamp_ns": end,
            "start_skew_ms": skews["start"],
            "end_skew_ms": skews["end"],
            "clock_domains": sorted({stream.clock_domain for stream in episode.streams}),
            "streams": stream_stats,
        },
    )

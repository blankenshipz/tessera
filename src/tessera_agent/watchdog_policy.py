"""One deterministic, side-effect-free watchdog policy for an agent's own live campaigns.

ADR 0281. The supervisor's watchdog runner builds a ``Snapshot`` from honest
reads (stage-status style facts, host RAM/swap from ``/proc/meminfo``, give-up/lost-lease
events from a sanctioned source, and the agent's own op audit) and asks ``decide`` what to do.
``decide`` never reads anything, never calls a model and never acts: the runner executes the
returned decisions through ``AgentOps`` (own campaign, rate guard, audit, digest).

Rules (Fable's review; each is a field of ``WatchdogConfig`` and a named test):

* Pause ONLY for: a genuinely lost lease on a healthy stage; >= 3 DISTINCT give-up events in 10
  minutes; swap used >= 10 GB; available RAM < 0.5 GB. Database-busy / HTTP 503 /
  OperationalError never pause (counted and reported only). A lone hung or lease-less attempt
  never pauses its campaign.
* Resume after 5 calm minutes with available RAM >= 1.0 GB. Events are deduped by id; one
  event never causes two pauses.
* A hung attempt blocks only its own campaign. Predicted clear = first lease issue + 7200 s,
  reported once. RECOMMEND_END_HUNG only when now >= predicted clear + 1800 s AND the lease is
  fenced.
* Unknown inputs (None) never cause a pause, except host RAM/swap (read locally).
* Exit-1 rerun (parent's added requirement): a stage that ended ``failed_permanent`` with
  ``salad_container_exited_nonzero``, exit code exactly 1, guardian stop confirmed with no
  exposure left open, and empty output or an output sha256 already seen on an earlier exit-1
  crash, is rerun through the guarded stage retry; at most 2 reruns per campaign (counted from
  the audit). Anything else is report-only.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from typing import Any

PAUSE, RESUME, REPORT_HANG, RECOMMEND_END_HUNG, RERUN, REPORT, NOOP = (
    "pause",
    "resume",
    "report_hang",
    "recommend_end_hung",
    "rerun",
    "report",
    "noop",
)
GB = 1024**3
EXIT1_FAILURE_CODE = "salad_container_exited_nonzero"
EMPTY_SHA256 = "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855"
# Event kinds: only these two can count toward a pause.
GIVE_UP, LOST_LEASE = "give_up", "lost_lease"
# Transient answers: counted and reported, never a pause.
TRANSIENT_KINDS = frozenset({"database_busy", "http_503", "operational_error"})


@dataclass(frozen=True)
class WatchdogConfig:
    """Fable's defaults."""

    poll_seconds: int = 300
    give_up_window_seconds: int = 600
    give_up_pause_count: int = 3
    swap_pause_bytes: int = 10 * GB
    ram_pause_below_bytes: int = GB // 2
    resume_calm_seconds: int = 300
    resume_ram_at_least_bytes: int = GB
    route_window_seconds: int = 7200
    end_hung_after_clear_seconds: int = 1800
    exit1_max_reruns_per_campaign: int = 2


DEFAULT_CONFIG = WatchdogConfig()  # frozen, so one shared default is safe


@dataclass(frozen=True)
class Event:
    event_id: str
    kind: str
    campaign_id: str | None
    at: float
    stage_healthy: bool | None = None  # for lost_lease: the stage was otherwise healthy


@dataclass(frozen=True)
class Attempt:
    campaign_id: str
    stage_key: str
    attempt: int | None = None
    state: str | None = None  # running / failed_permanent / ...
    hung: bool | None = None  # lease fenced or no outcome while the live check still runs
    lease_fenced: bool | None = None
    first_lease_issued_at: float | None = None
    failure_code: str | None = None
    exit_code: int | None = None
    stop_confirmed: bool | None = None  # guardian reports the group stopped
    exposure_open: bool | None = None
    output_bytes: int | None = None
    output_sha256: str | None = None


@dataclass(frozen=True)
class Snapshot:
    now: float
    campaigns: tuple[str, ...]  # the agent's own live campaigns
    paused: frozenset[str] = frozenset()  # campaigns this watchdog paused and has not resumed
    attempts: tuple[Attempt, ...] = ()
    events: tuple[Event, ...] | None = None  # None = the event source is unknown
    ram_available_bytes: int | None = None
    swap_used_bytes: int | None = None
    history: tuple[Mapping[str, Any], ...] = ()  # the agent's own op audit records
    seen_exit1_sha256: frozenset[str] = frozenset()  # from sanctioned redacted digests


@dataclass(frozen=True)
class Decision:
    kind: str
    campaign_id: str | None = None
    reason: str = ""
    stage_key: str | None = None
    event_ids: tuple[str, ...] = ()
    predicted_clear_at: float | None = None
    rerun_number: int | None = None
    detail: Mapping[str, Any] = field(default_factory=dict)


# -- helpers ----------------------------------------------------------------------------------


def _distinct(events: Iterable[Event]) -> list[Event]:
    seen: dict[str, Event] = {}
    for event in events:
        if event.event_id and event.event_id not in seen:
            seen[event.event_id] = event
    return list(seen.values())


def _history_event_ids(history: Iterable[Mapping[str, Any]], action: str) -> set[str]:
    ids: set[str] = set()
    for record in history:
        if record.get("action") == action:
            ids.update(str(i) for i in record.get("event_ids") or ())
    return ids


def _last_done(history: Iterable[Mapping[str, Any]], campaign: str, action: str) -> float | None:
    times = [
        float(r.get("at") or 0)
        for r in history
        if r.get("campaign_id") == campaign
        and r.get("action") == action
        and r.get("outcome") == "done"
    ]
    return max(times) if times else None


def exit1_reruns(history: Iterable[Mapping[str, Any]], campaign: str) -> int:
    """Watchdog exit-1 reruns already made on this campaign (from the audit; survives restart)."""
    return sum(
        1
        for r in history
        if r.get("campaign_id") == campaign
        and r.get("action") == "retry"
        and r.get("rule") == "exit1_identical"
        and r.get("outcome") == "done"
    )


def exit1_shas(history: Iterable[Mapping[str, Any]]) -> set[str]:
    return {str(r["output_sha256"]) for r in history if r.get("output_sha256")}


def _handled(
    history: Iterable[Mapping[str, Any]], kind: str, campaign: str, stage: str, attempt: int | None
) -> bool:
    return any(
        r.get("campaign_id") == campaign
        and r.get("stage_key") == stage
        and r.get("attempt") == attempt
        and (r.get("action") == kind or r.get("watchdog") == kind)
        for r in history
    )


def exit1_verdict(
    attempt: Attempt, seen: set[str] | frozenset[str], reruns: int, cfg: WatchdogConfig
) -> tuple[str, str]:
    """``(RERUN|REPORT|NOOP, why)`` for one finished attempt under the exit-1 rule."""
    if attempt.state != "failed_permanent" or attempt.failure_code != EXIT1_FAILURE_CODE:
        return NOOP, "not_exit1_crash"
    if attempt.exit_code != 1:
        return REPORT, "exit_code_not_1"
    if attempt.stop_confirmed is not True or attempt.exposure_open is not False:
        return REPORT, "stop_unconfirmed"
    empty = attempt.output_bytes == 0 or attempt.output_sha256 == EMPTY_SHA256
    if not empty:
        if attempt.output_bytes is None or not attempt.output_sha256:
            return REPORT, "output_unknown"
        if attempt.output_sha256 not in seen:
            return REPORT, "output_new"
    if reruns >= cfg.exit1_max_reruns_per_campaign:
        return REPORT, "rerun_limit"
    return RERUN, "empty_output" if empty else "identical_output"


# -- the policy -------------------------------------------------------------------------------


def decide(snap: Snapshot, cfg: WatchdogConfig = DEFAULT_CONFIG) -> list[Decision]:
    """The decisions for one tick, in order. Pure."""
    out: list[Decision] = []
    own = set(snap.campaigns)
    history = tuple(snap.history)
    paused_ids = _history_event_ids(history, "pause")

    # 1. host pressure (read locally: the only input that may pause when other inputs are unknown)
    host_reason = None
    if snap.swap_used_bytes is not None and snap.swap_used_bytes >= cfg.swap_pause_bytes:
        host_reason = "the host's swap use reached 10 GB"
    elif (
        snap.ram_available_bytes is not None
        and snap.ram_available_bytes < cfg.ram_pause_below_bytes
    ):
        host_reason = "the host had less than half a gigabyte of memory free"

    # 2. events: distinct, unknown source = no event-based pause
    events = _distinct(snap.events) if snap.events is not None else []
    recent = [e for e in events if snap.now - e.at <= cfg.give_up_window_seconds]
    transient = [e for e in recent if e.kind in TRANSIENT_KINDS]
    trigger: dict[str, tuple[str, tuple[str, ...]]] = {}
    for campaign in sorted(own):
        give_ups = [e for e in recent if e.kind == GIVE_UP and e.campaign_id == campaign]
        new = tuple(sorted(e.event_id for e in give_ups if e.event_id not in paused_ids))
        if len(give_ups) >= cfg.give_up_pause_count and new:
            trigger[campaign] = (
                f"{len(give_ups)} different runs gave up within 10 minutes",
                tuple(sorted(e.event_id for e in give_ups)),
            )
            continue
        lost = [
            e
            for e in recent
            if e.kind == LOST_LEASE
            and e.campaign_id == campaign
            and e.stage_healthy is True
            and e.event_id not in paused_ids
        ]
        if lost:
            trigger[campaign] = (
                "a healthy stage lost its lease",
                tuple(sorted(e.event_id for e in lost)),
            )
    if host_reason:
        for campaign in sorted(own):
            trigger.setdefault(campaign, (host_reason, ()))

    for campaign in sorted(own):
        if campaign in trigger:
            if campaign not in snap.paused:
                why, ids = trigger[campaign]
                out.append(Decision(PAUSE, campaign, why, event_ids=ids))
            continue
        if campaign in snap.paused:
            last_trigger = max(
                [
                    e.at
                    for e in events
                    if e.campaign_id == campaign and e.kind in (GIVE_UP, LOST_LEASE)
                ]
                + [_last_done(history, campaign, "pause") or 0.0]
            )
            calm = snap.now - last_trigger >= cfg.resume_calm_seconds
            ram_ok = (
                snap.ram_available_bytes is not None
                and snap.ram_available_bytes >= cfg.resume_ram_at_least_bytes
            )
            if calm and ram_ok and snap.events is not None:
                out.append(Decision(RESUME, campaign, "five calm minutes with memory to spare"))

    # 3. hangs: block only their own campaign; report once; recommend end only past clear+30m
    for attempt in snap.attempts:
        if attempt.campaign_id not in own or attempt.hung is not True:
            continue
        if attempt.first_lease_issued_at is None:
            continue  # unknown: nothing to predict, nothing destructive
        clear = attempt.first_lease_issued_at + cfg.route_window_seconds
        if not _handled(
            history, "report_hang", attempt.campaign_id, attempt.stage_key, attempt.attempt
        ):
            out.append(
                Decision(
                    REPORT_HANG,
                    attempt.campaign_id,
                    "a live check is stuck",
                    stage_key=attempt.stage_key,
                    predicted_clear_at=clear,
                    detail={"attempt": attempt.attempt},
                )
            )
        if (
            attempt.lease_fenced is True
            and snap.now >= clear + cfg.end_hung_after_clear_seconds
            and not _handled(
                history,
                "recommend_end_hung",
                attempt.campaign_id,
                attempt.stage_key,
                attempt.attempt,
            )
        ):
            out.append(
                Decision(
                    RECOMMEND_END_HUNG,
                    attempt.campaign_id,
                    "the stuck live check outlived its expected clear time by 30 minutes",
                    stage_key=attempt.stage_key,
                    predicted_clear_at=clear,
                    detail={"attempt": attempt.attempt},
                )
            )

    # 4. exit-1 identical-output reruns
    seen = set(snap.seen_exit1_sha256) | exit1_shas(history)
    planned: dict[str, int] = {}
    for attempt in snap.attempts:
        if attempt.campaign_id not in own:
            continue
        if _handled(history, "exit1", attempt.campaign_id, attempt.stage_key, attempt.attempt):
            continue
        reruns = exit1_reruns(history, attempt.campaign_id) + planned.get(attempt.campaign_id, 0)
        verdict, why = exit1_verdict(attempt, seen, reruns, cfg)
        detail = {
            "attempt": attempt.attempt,
            "exit_code": attempt.exit_code,
            "why": why,
            "output_sha256": attempt.output_sha256,
        }
        if verdict == RERUN:
            planned[attempt.campaign_id] = planned.get(attempt.campaign_id, 0) + 1
            out.append(
                Decision(
                    RERUN,
                    attempt.campaign_id,
                    "the stage crashed with exit code 1 and identical output",
                    stage_key=attempt.stage_key,
                    rerun_number=reruns + 1,
                    detail=detail,
                )
            )
        elif verdict == REPORT:
            out.append(
                Decision(
                    REPORT,
                    attempt.campaign_id,
                    f"exit crash not rerun: {why}",
                    stage_key=attempt.stage_key,
                    detail=detail,
                )
            )
        if attempt.exit_code == 1 and attempt.output_sha256:
            seen.add(attempt.output_sha256)

    # 5. transient answers: counted and reported, never a pause
    if transient:
        out.append(
            Decision(
                REPORT,
                None,
                "the platform was briefly busy",
                detail={"transient_count": len(transient)},
            )
        )
    return out or [Decision(NOOP)]


__all__ = [
    "EMPTY_SHA256",
    "EXIT1_FAILURE_CODE",
    "GIVE_UP",
    "LOST_LEASE",
    "NOOP",
    "PAUSE",
    "RECOMMEND_END_HUNG",
    "REPORT",
    "REPORT_HANG",
    "RERUN",
    "RESUME",
    "Attempt",
    "Decision",
    "Event",
    "Snapshot",
    "WatchdogConfig",
    "decide",
    "exit1_reruns",
    "exit1_verdict",
]

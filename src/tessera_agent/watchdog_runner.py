"""The supervisor's watchdog runner (ADR 0281): no model call, ever.

Every tick (at most every ``WatchdogConfig.poll_seconds``, and only while the agent has live
campaigns) it reads its inputs through injectable readers, asks the pure
:func:`watchdog_policy.decide`, and executes PAUSE / RESUME / RERUN through the agent's guarded
operation boundary (``PolicyToolExecutor.operate``: own campaign only, reason, key, rate guard,
audit on the proposal). REPORT_HANG, RECOMMEND_END_HUNG and REPORT are recorded as ``reported``
audit records so they reach the plain-words digest. Every read's duration is kept in the tick's
result. A reader that fails returns "unknown", which never leads to a destructive action.

Signal sources:
* host RAM/swap: ``/proc/meminfo`` (``meminfo_reader``);
* lease / hang / exit facts and lost-lease events: the campaign's watch-facts read
  (``tessera_campaign_watch_facts``, ``Readers.watch_facts``); without it, the stage-status
  read gives attempt facts only and events stay unknown. When every watch-facts read answers
  with its lost-lease list, "no lost lease" is a known empty list;
* give-up and lease-expiry events: no control-side record exists (they are in the guardian's
  private records), so the default event reader answers None (unknown) and they never pause.
"""

from __future__ import annotations

import time
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field
from types import SimpleNamespace
from typing import Any

from . import watchdog_policy as wp
from .agent_ops import REPORTED

WATCHDOG = "watchdog"
_TOOLS = {
    wp.PAUSE: "tessera_pause_campaign",
    wp.RESUME: "tessera_resume_campaign",
    wp.RERUN: "tessera_rerun_campaign",
}
_REPORTS = {
    wp.REPORT_HANG: "report_hang",
    wp.RECOMMEND_END_HUNG: "recommend_end_hung",
    wp.REPORT: "report",
}


def meminfo_reader(path: str = "/proc/meminfo") -> tuple[int | None, int | None]:
    """``(available_bytes, swap_used_bytes)`` from /proc/meminfo; None where unreadable."""
    try:
        fields: dict[str, int] = {}
        with open(path, encoding="ascii") as handle:
            for line in handle:
                name, _, rest = line.partition(":")
                parts = rest.split()
                if parts and parts[0].isdigit():
                    fields[name] = int(parts[0]) * 1024
    except (OSError, ValueError):
        return None, None
    available = fields.get("MemAvailable")
    swap = None
    if "SwapTotal" in fields and "SwapFree" in fields:
        swap = max(0, fields["SwapTotal"] - fields["SwapFree"])
    return available, swap


def _ts(value: Any) -> float | None:
    from datetime import datetime

    if not isinstance(value, str):
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def attempts_from_stage_status(campaign_id: str, view: Mapping[str, Any]) -> list[wp.Attempt]:
    """Lease/hang/exit facts the policy needs from one stage-status answer. Facts the read does
    not carry (guardian stop, output digest) stay None (unknown)."""
    out: list[wp.Attempt] = []
    for stage in view.get("stages") or ():
        latest = stage.get("latest_attempt") if isinstance(stage, Mapping) else None
        if not isinstance(latest, Mapping):
            continue
        lease = latest.get("lease") if isinstance(latest.get("lease"), Mapping) else {}
        exit_code = latest.get("exit_code")
        out.append(
            wp.Attempt(
                campaign_id=campaign_id,
                stage_key=str(stage.get("stage_key")),
                attempt=latest.get("attempt") if type(latest.get("attempt")) is int else None,
                state=latest.get("status") if isinstance(latest.get("status"), str) else None,
                lease_fenced=lease.get("fenced") if type(lease.get("fenced")) is bool else None,
                first_lease_issued_at=_ts(lease.get("first_issued_at")),
                failure_code=latest.get("failure_class"),
                exit_code=exit_code if type(exit_code) is int else None,
            )
        )
    return out


def attempts_from_watch_facts(
    campaign_id: str, view: Mapping[str, Any]
) -> tuple[list[wp.Attempt], list[wp.Event] | None]:
    """Policy inputs from one ``tessera_campaign_watch_facts`` answer (the server's
    ``attempt_facts``): hang, exit code, stop confirmation, output digest, and the distinct
    lost-lease events. Anything not a well-typed value stays None (unknown)."""

    def b(value: Any) -> bool | None:
        return value if type(value) is bool else None

    out: list[wp.Attempt] = []
    for row in view.get("attempts") or ():
        if not isinstance(row, Mapping):
            continue
        sha = row.get("output_sha256")
        out.append(
            wp.Attempt(
                campaign_id=campaign_id,
                stage_key=str(row.get("stage_key")),
                attempt=row.get("attempt") if type(row.get("attempt")) is int else None,
                state=row.get("state") if isinstance(row.get("state"), str) else None,
                hung=b(row.get("hung")),
                lease_fenced=b(row.get("lease_fenced")),
                first_lease_issued_at=_ts(row.get("first_lease_issued_at")),
                failure_code=row.get("failure_class"),
                exit_code=row.get("exit_code") if type(row.get("exit_code")) is int else None,
                stop_confirmed=b(row.get("stop_confirmed")),
                exposure_open=b(row.get("exposure_open")),
                output_sha256=sha if isinstance(sha, str) and len(sha) == 64 else None,
            )
        )
    ids = view.get("lost_lease_event_ids")
    events = None
    if isinstance(ids, list):
        # A lost route is the lease lost; whether the stage was otherwise healthy is unknown.
        times = view.get("lost_lease_event_at")
        times = times if isinstance(times, list) and len(times) == len(ids) else [None] * len(ids)
        events = [
            wp.Event(event_id=f"lost:{i}", kind=wp.LOST_LEASE, campaign_id=campaign_id, at=at)
            for i, at in ((i, _ts(t)) for i, t in zip(ids, times, strict=True))
            if at is not None
        ]
    return out, events


def paused_by_watchdog(history: Iterable[Mapping[str, Any]], campaign: str) -> bool:
    """True when the campaign's latest done pause/resume is a pause the watchdog itself made.
    A pause the model loop (or anyone else) made is never the watchdog's to resume."""
    latest = None
    for record in history:
        if (
            record.get("campaign_id") == campaign
            and record.get("action") in {"pause", "resume"}
            and record.get("outcome") == "done"
            and (latest is None or float(record.get("at") or 0) >= float(latest.get("at") or 0))
        ):
            latest = record
    return latest is not None and latest.get("action") == "pause" and latest.get("by") == WATCHDOG


@dataclass
class Readers:
    """Injectable inputs. Each returns its value or raises; a raise means unknown."""

    live_campaigns: Callable[[], Iterable[str]]
    stage_status: Callable[[str], Mapping[str, Any]]
    memory: Callable[[], tuple[int | None, int | None]] = meminfo_reader
    events: Callable[[], Iterable[wp.Event] | None] = lambda: None
    # ``tessera_campaign_watch_facts``; when set it replaces stage status for attempt facts
    watch_facts: Callable[[str], Mapping[str, Any]] | None = None
    # the campaign's current revision (pause/resume are compare-and-set on it); None = unknown
    revision: Callable[[str], int | None] = lambda _campaign: None


@dataclass
class Tick:
    ran: bool
    decisions: list[wp.Decision] = field(default_factory=list)
    outcomes: list[tuple[str, str | None]] = field(default_factory=list)
    read_seconds: dict[str, float] = field(default_factory=dict)
    live: tuple[str, ...] = ()


class WatchdogRunner:
    """Evaluates the policy on a cadence and acts only through the guarded boundary."""

    def __init__(
        self,
        gate: Any,
        readers: Readers,
        *,
        clock: Callable[[], float] = time.time,
        monotonic: Callable[[], float] = time.monotonic,
        config: wp.WatchdogConfig = wp.WatchdogConfig(),  # noqa: B008 - frozen
        spec_for: Callable[[str], Any] | None = None,
    ):
        self.gate, self.readers, self.clock, self.monotonic = gate, readers, clock, monotonic
        self.config = config
        # The registry's spec for an operation tool (the control executor needs its route);
        # without a registry (unit tests) a bare name.
        self.spec_for = spec_for or (lambda name: SimpleNamespace(name=name))
        self.last_tick: float | None = None

    def _timed(self, name: str, durations: dict[str, float], read: Callable[[], Any]) -> Any:
        start = self.monotonic()
        try:
            return read()
        except Exception:  # noqa: BLE001 - an unreadable input is unknown
            return None
        finally:
            durations[name] = self.monotonic() - start

    def due(self, now: float) -> bool:
        return self.last_tick is None or now - self.last_tick >= self.config.poll_seconds

    def tick(self) -> Tick:
        now = self.clock()
        durations: dict[str, float] = {}
        campaigns = self._timed("live_campaigns", durations, self.readers.live_campaigns)
        live = tuple(sorted(str(c) for c in campaigns)) if campaigns else ()
        if not live or not self.due(now):
            return Tick(ran=False, read_seconds=durations, live=live)
        self.last_tick = now
        attempts: list[wp.Attempt] = []
        lost: list[wp.Event] = []
        # Events are known only when every campaign's watch-facts read answered with its
        # lost-lease list; then "no event" is an empty list, not unknown (so resume can fire).
        facts_known = self.readers.watch_facts is not None
        for campaign in live:
            if self.readers.watch_facts is not None:
                facts = self._timed(
                    f"watch_facts:{campaign}",
                    durations,
                    lambda c=campaign: self.readers.watch_facts(c),  # type: ignore[misc]
                )
                if isinstance(facts, Mapping):
                    found, events_ = attempts_from_watch_facts(campaign, facts)
                    attempts.extend(found)
                    lost.extend(events_ or ())
                    facts_known = facts_known and events_ is not None
                else:
                    facts_known = False
                continue
            view = self._timed(
                f"stage_status:{campaign}",
                durations,
                lambda c=campaign: self.readers.stage_status(c),
            )
            if isinstance(view, Mapping):
                attempts.extend(attempts_from_stage_status(campaign, view))
        memory = self._timed("meminfo", durations, self.readers.memory) or (None, None)
        events = self._timed("events", durations, self.readers.events)
        if lost or facts_known:
            events = [*(events or ()), *lost]
        history = tuple(self.gate.ops.records())
        paused = frozenset(c for c in live if paused_by_watchdog(history, c))
        snapshot = wp.Snapshot(
            now=now,
            campaigns=live,
            paused=paused,
            attempts=tuple(attempts),
            events=None if events is None else tuple(events),
            ram_available_bytes=memory[0],
            swap_used_bytes=memory[1],
            history=history,
        )
        decisions = wp.decide(snapshot, self.config)
        result = Tick(ran=True, decisions=decisions, read_seconds=durations, live=live)
        for decision in decisions:
            result.outcomes.append(self._execute(decision, now, durations))
        return result

    def _execute(
        self, decision: wp.Decision, now: float, durations: Mapping[str, float]
    ) -> tuple[str, str | None]:
        note = {
            "watchdog": decision.kind,
            "event_ids": list(decision.event_ids) or None,
            "read_seconds": {k: round(v, 3) for k, v in durations.items()},
            "attempt": (decision.detail or {}).get("attempt"),
        }
        if decision.kind in {wp.RERUN, wp.REPORT} and decision.stage_key:
            note["watchdog"] = "exit1"  # the policy's once-per-attempt marker
        if decision.kind in _TOOLS:
            args: dict[str, Any] = {"campaign_id": decision.campaign_id, "reason": decision.reason}
            if decision.kind in {wp.PAUSE, wp.RESUME}:
                revision = self._timed(
                    f"revision:{decision.campaign_id}",
                    dict(durations),
                    lambda: self.readers.revision(decision.campaign_id),  # type: ignore[arg-type]
                )
                if type(revision) is not int:
                    # Unknown revision: no action (fail closed), audited, tried again next tick.
                    proposal = self.gate.ops.owned(decision.campaign_id)
                    if proposal is not None:
                        self.gate.ops.record(
                            proposal,
                            decision.kind,
                            args,
                            outcome="refused",
                            code="revision_unknown",
                            run_id=WATCHDOG,
                            by=WATCHDOG,
                            now=now,
                            **{k: v for k, v in note.items() if v is not None},
                        )
                    return decision.kind, "revision_unknown"
                args["expected_revision"] = revision
            if decision.kind == wp.RERUN:
                args.update(mode="failed_stages", stage_keys=[decision.stage_key])
                note.update(
                    rule="exit1_identical",
                    rerun_number=decision.rerun_number,
                    output_sha256=(decision.detail or {}).get("output_sha256"),
                    stage_key=decision.stage_key,
                )
            key = f"watchdog:{decision.kind}:{decision.campaign_id}:{int(now)}"
            outcome = self.gate.operate(
                self.spec_for(_TOOLS[decision.kind]),
                args,
                by=WATCHDOG,
                run_id=WATCHDOG,
                idempotency_key=key,
                audit_note=note,
            )
            refusal = getattr(outcome, "refusal", None)
            return decision.kind, None if refusal is None else refusal.code
        action = _REPORTS.get(decision.kind)
        if action is None or decision.campaign_id is None:
            return decision.kind, None
        proposal = self.gate.ops.owned(decision.campaign_id)
        if proposal is None:
            return decision.kind, "not_own_campaign"
        self.gate.ops.record(
            proposal,
            action,
            {
                "campaign_id": decision.campaign_id,
                "stage_key": decision.stage_key,
                "reason": decision.reason,
            },
            outcome=REPORTED,
            code=None,
            run_id=WATCHDOG,
            by=WATCHDOG,
            now=now,
            predicted_clear_at=decision.predicted_clear_at,
            why=(decision.detail or {}).get("why"),
            **{k: v for k, v in note.items() if v is not None},
        )
        return decision.kind, None


__all__ = [
    "Readers",
    "Tick",
    "WatchdogRunner",
    "attempts_from_stage_status",
    "attempts_from_watch_facts",
    "meminfo_reader",
    "paused_by_watchdog",
]

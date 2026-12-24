"""One Salad slot ledger across every width limit (ADR 0241, control half).

Control's route width (``salad_max_concurrent_routes``), the executor's own route limit and the
guardian's open-frame limit used to be three separate counts that could disagree. The ledger
reads all of them for one Salad provider instance and answers one question: how many more
routes may control grant now, and which limit binds.

Read-only: it never writes, grants, or settles. Every limit that is declared but unreadable
fails closed (``defer_reason``, no free slot); an executor that never reported a capacity keeps
the old control-width-only rule (``legacy``).

Held reasons:

* ``live_route``: a Salad attempt that holds a grant and a live route phase.
* ``unknown_unreconciled``: an ``unknown`` attempt whose grant is unreconciled and whose route
  end control has not confirmed (ADR 0208, ADR 0233: a reconciled grant holds nothing).
* ``open_frame_no_live_attempt``: control's own latest guardian read of the attempt's frame is
  ``open`` although the attempt is terminal, its frame ended, or its grant is reconciled: the
  guardian may still hold a frame that no live attempt explains.

``executor_fenced`` is not derivable in control today (a fenced lease leaves no per-attempt
state control can read), so it is not reported.
"""

from __future__ import annotations

import json
import sqlite3
import sys
from collections.abc import Callable, Sequence
from datetime import UTC, datetime
from typing import Any

from .worker_models import SALAD_ROUTE_WIDTH_MAX

CAPACITY_STALE_SECONDS = 300

HELD_LIVE = "live_route"
HELD_UNKNOWN = "unknown_unreconciled"
HELD_OPEN_FRAME = "open_frame_no_live_attempt"

LIMIT_CONTROL = "control_width"
LIMIT_EXECUTOR = "executor_route_limit"
LIMIT_GUARDIAN = "guardian_frame_limit"

DEFER_EXECUTOR_STALE = "executor_capacity_stale"
DEFER_EXECUTOR_UNREADABLE = "executor_capacity_unreadable"
DEFER_GUARDIAN_UNREADABLE = "guardian_open_frames_unreadable"
DEFER_GUARDIAN_STALE = "guardian_capacity_stale"
GUARDIAN_STALE_EXIT = "the executor re-samples the guardian or drops the stale figures"

FINDING_WIDTH_BELOW_CONTROL = "salad_executor_width_below_control"


class _Reader:
    """``rows``/``one`` over a connection (or any object that already has both)."""

    def __init__(self, source: Any) -> None:
        self._source = source

    def rows(self, sql: str, params: Sequence[Any] = ()) -> list[dict[str, Any]]:
        if hasattr(self._source, "rows"):
            return self._source.rows(sql, tuple(params))
        previous = self._source.row_factory
        self._source.row_factory = sqlite3.Row
        try:
            return [dict(r) for r in self._source.execute(sql, tuple(params)).fetchall()]
        finally:
            self._source.row_factory = previous

    def one(self, sql: str, params: Sequence[Any] = ()) -> dict[str, Any] | None:
        if hasattr(self._source, "one"):
            return self._source.one(sql, tuple(params))
        found = self.rows(sql, params)
        return found[0] if found else None


def _is_int(value: Any, low: int = 0, high: int | None = None) -> bool:
    return type(value) is int and value >= low and (high is None or value <= high)


def _parse(stamp: str) -> datetime:
    return datetime.fromisoformat(stamp.replace("Z", "+00:00")).astimezone(UTC)


def provider_workers(provider: Any, project_id: str | None = None) -> list[str]:
    """The worker principals of the provider's operator profiles (of one project when given)."""
    profiles = getattr(getattr(provider, "profiles", None), "profiles", None) or []
    return sorted(
        {
            p.worker_principal_id
            for p in profiles
            if project_id is None or p.project_id == project_id
        }
    )


def executor_report(reader: _Reader, worker: str) -> dict[str, Any] | None:
    """The latest heartbeat of ``worker`` that carries ``salad_route_capacity``, or None when
    it never reported one. ``valid`` is False for a report this module cannot read."""
    row = reader.one(
        """SELECT payload_json, created_at FROM events WHERE event_type='worker.heartbeat'
        AND actor_principal_id=? AND json_extract(payload_json,'$.salad_route_capacity') IS NOT NULL
        ORDER BY cursor DESC LIMIT 1""",
        (worker,),
    )
    if row is None:
        return None
    try:
        capacity = json.loads(row["payload_json"])["salad_route_capacity"]
    except (TypeError, ValueError, KeyError):
        capacity = None
    report: dict[str, Any] = {"worker": worker, "reported_at": row["created_at"], "valid": False}
    if not isinstance(capacity, dict):
        return report
    maximum = capacity.get("max_concurrent_paid_routes")
    if not (
        _is_int(maximum, 1, SALAD_ROUTE_WIDTH_MAX)
        and _is_int(capacity.get("in_flight"))
        and _is_int(capacity.get("leased_pending"))
    ):
        return report
    sampled = capacity.get("guardian_sampled_at")
    sampled_at = None
    if isinstance(sampled, str):
        try:
            sampled_at = _parse(sampled)
        except ValueError:
            sampled_at = None
    guardian_open = capacity.get("guardian_open_frames")
    guardian_max = capacity.get("guardian_max_open_frames")
    if guardian_open is None and guardian_max is None:
        guardian_state = "absent"
    elif guardian_open is None and _is_int(guardian_max, 1) and sampled_at is not None:
        # An older executor's well-formed report whose count aged out while its limit was still
        # fresh: there is no count to bound with, exactly as when both are absent (the guardian
        # still enforces its own limit at reserve). Deferring here would stop every placement.
        # Without a readable sample time the report is malformed and stays inconsistent.
        guardian_state = "absent"
    elif _is_int(guardian_open) and _is_int(guardian_max, 1):
        guardian_state = "present"
    else:
        guardian_state = "inconsistent"
    report.update(
        valid=True,
        guardian_state=guardian_state,
        guardian_sampled_at=sampled_at,
        max=maximum,
        in_flight=capacity["in_flight"],
        leased_pending=capacity["leased_pending"],
        guardian_open_frames=guardian_open if _is_int(guardian_open) else None,
        guardian_max_open_frames=guardian_max if _is_int(guardian_max, 1) else None,
        lease_at_admission=capacity.get("lease_at_admission") is True,
    )
    return report


def latest_executor_width(connection: sqlite3.Connection, worker: str) -> int | None:
    """The executor's reported ``max_concurrent_paid_routes`` (latest report), else None."""
    report = executor_report(_Reader(connection), worker)
    return report["max"] if report is not None and report["valid"] else None


def _open_frame_holders(reader: _Reader, held_ids: set[str]) -> list[dict[str, Any]]:
    """Attempts whose latest guardian read is ``open`` but that hold no slot above."""
    from .campaign_runner import TERMINAL_ATTEMPT
    from .execution_frames import TERMINAL_STATES

    holders = []
    for row in reader.rows(
        """SELECT f.campaign_attempt_id AS attempt_id, f.state AS frame_state,
        a.campaign_id, a.stage_key, a.status, g.status AS grant_status,
        (SELECT r.verdict FROM execution_frame_guardian_records r WHERE r.frame_id=f.frame_id
         ORDER BY r.sequence DESC LIMIT 1) AS verdict
        FROM execution_frames f JOIN campaign_stage_attempts a ON a.id=f.campaign_attempt_id
        LEFT JOIN execution_grants g ON g.id=a.grant_id
        WHERE f.provider_id='salad' AND f.campaign_attempt_id IS NOT NULL
        ORDER BY f.campaign_attempt_id"""
    ):
        if row["verdict"] != "open" or row["attempt_id"] in held_ids:
            continue
        ended = (
            row["status"] in TERMINAL_ATTEMPT
            or row["frame_state"] in TERMINAL_STATES | {"settling", "closed"}
            or row["grant_status"] == "reconciled"
        )
        if ended:
            holders.append(
                {
                    "attempt_id": row["attempt_id"],
                    "campaign_id": row["campaign_id"],
                    "stage_key": row["stage_key"],
                    "reason": HELD_OPEN_FRAME,
                }
            )
    return holders


def _live_holders(reader: _Reader) -> list[dict[str, Any]]:
    from .campaign_provider_salad import ROUTE_SLOT_SQL, route_slot_params

    return [
        {
            "attempt_id": row["id"],
            "campaign_id": row["campaign_id"],
            "stage_key": row["stage_key"],
            "reason": HELD_LIVE,
            "phase": row["phase"],
        }
        for row in reader.rows(
            f"""SELECT a.id, a.campaign_id, a.stage_key,
            COALESCE(sa.phase,'awaiting_lease') AS phase
            FROM campaign_stage_attempts a
            LEFT JOIN campaign_salad_attempts sa ON sa.attempt_id=a.id
            WHERE {ROUTE_SLOT_SQL} ORDER BY a.id""",
            route_slot_params(),
        )
    ]


def _stage_keys(reader: _Reader) -> dict[str, Any]:
    return {
        r["id"]: r["stage_key"]
        for r in reader.rows("SELECT id, stage_key FROM campaign_stage_attempts")
    }


def unknown_holders(reader: _Reader) -> list[dict[str, Any]]:
    """The ``unknown`` holders with the route-end verdict: ONE indexed latest-state lookup
    per unknown route (``unknown_route_slot_holders``). Compute once per pass and hand it
    to ``_held`` / ``slot_mismatch`` instead of letting every call repeat it."""
    from .campaign_provider_salad import unknown_route_slot_holders

    stage_of = _stage_keys(reader)
    return [
        {
            "attempt_id": h["attempt_id"],
            "campaign_id": h["campaign_id"],
            "stage_key": stage_of.get(h["attempt_id"]),
            "reason": HELD_UNKNOWN,
        }
        for h in unknown_route_slot_holders(reader)  # type: ignore[arg-type]
    ]


def _held(
    reader: _Reader, provider: Any, unknown: list[dict[str, Any]] | None = None
) -> list[dict[str, Any]]:
    """Every held slot. ``unknown`` (from ``unknown_holders``) replaces the events scan for the
    unknown-route verdicts; None computes it here, as before."""
    live = _live_holders(reader)
    held = live + (unknown_holders(reader) if unknown is None else unknown)
    return held + _open_frame_holders(reader, {h["attempt_id"] for h in held})


def held_unverified(reader: _Reader) -> list[dict[str, Any]]:
    """The holders a state fingerprint needs, with no events scan: live routes, every
    unknown-route row (whatever its route-end verdict) and the open-frame holders. A cheap,
    indexed superset-or-equal of ``_held`` that moves when any holder is taken or freed; a
    route-end confirmation that arrives during a pass is picked up by the next pass."""
    from .campaign_provider_salad import UNKNOWN_ROUTE_SQL

    stage_of = _stage_keys(reader)
    unknown = [
        {
            "attempt_id": row["attempt_id"],
            "campaign_id": row["campaign_id"],
            "stage_key": stage_of.get(row["attempt_id"]),
            "reason": HELD_UNKNOWN,
            "route_id": row["route_id"],
        }
        for row in reader.rows(UNKNOWN_ROUTE_SQL)
    ]
    held = _live_holders(reader) + unknown
    return held + _open_frame_holders(reader, {h["attempt_id"] for h in held})


def _controls_count(reader: _Reader, held: list[dict[str, Any]], workers: list[str]) -> int:
    """Control's own count of the workers' attempts that hold a lease (or may still run):
    live holders past ``awaiting_lease`` and unconfirmed unknown holders, by grant worker."""
    if not workers or not held:
        return 0
    counted = [h for h in held if h["reason"] == HELD_UNKNOWN or h.get("phase") != "awaiting_lease"]
    counted = [h for h in counted if h["reason"] in (HELD_LIVE, HELD_UNKNOWN)]
    ids = [h["attempt_id"] for h in counted]
    if not ids:
        return 0
    marks = ",".join("?" for _ in ids)
    wmarks = ",".join("?" for _ in workers)
    row = reader.one(
        f"""SELECT count(*) AS n FROM campaign_stage_attempts a
        JOIN execution_grants g ON g.id=a.grant_id
        WHERE a.id IN ({marks}) AND g.worker_principal_id IN ({wmarks})""",
        (*ids, *workers),
    )
    return int(row["n"]) if row else 0


def _project_limits(reader: _Reader, project_id: str | None) -> dict[str, Any] | None:
    if project_id is None:
        return None
    from .concurrency_ceiling import operator_concurrency_ceiling

    limits = reader.one(
        "SELECT max_concurrency FROM execution_project_limits WHERE project_id=?", (project_id,)
    )
    unresolved = reader.one(
        """SELECT count(*) AS n FROM execution_grants WHERE project_id=?
        AND status IN ('active','cancel_requested')""",
        (project_id,),
    )
    if limits is None:
        return {"max_concurrency": None, "unresolved": int(unresolved["n"] if unresolved else 0)}
    return {
        "max_concurrency": operator_concurrency_ceiling().admits(limits["max_concurrency"]),
        "unresolved": int(unresolved["n"] if unresolved else 0),
    }


def ledger(
    connection: Any,
    provider: Any,
    *,
    now: datetime,
    project_id: str | None = None,
    worker_principal_id: str | None = None,
) -> dict[str, Any]:
    """The slot ledger of one Salad provider instance.

    ``connection`` is a sqlite connection (or a runner with ``rows``/``one``). ``project_id``
    scopes the profiles' workers and adds the project's concurrency; ``worker_principal_id``
    narrows the executor limit to the worker a stage would run on."""
    reader = _Reader(connection)
    workers = (
        [worker_principal_id] if worker_principal_id else provider_workers(provider, project_id)
    )
    held = _held(reader, provider)
    width = getattr(provider, "route_width", None)

    reports = [r for r in (executor_report(reader, w) for w in workers) if r is not None]
    executor: dict[str, Any] | None = None
    defer: str | None = None
    guardian: dict[str, Any] | None = None
    executor_free: int | None = None
    guardian_free: int | None = None
    legacy = not reports
    if reports:
        fresh = all(
            (now - _parse(r["reported_at"])).total_seconds() <= CAPACITY_STALE_SECONDS
            for r in reports
        )
        valid = all(r["valid"] for r in reports)
        reported_at = min(r["reported_at"] for r in reports)
        if not valid:
            defer = DEFER_EXECUTOR_UNREADABLE
            executor = {"reported_at": reported_at, "fresh": fresh, "readable": False}
        else:
            maximum = sum(r["max"] for r in reports)
            reported = sum(r["in_flight"] + r["leased_pending"] for r in reports)
            own = _controls_count(reader, held, [r["worker"] for r in reports])
            used = max(reported, own)
            executor = {
                "max": maximum,
                "in_flight": sum(r["in_flight"] for r in reports),
                "leased_pending": sum(r["leased_pending"] for r in reports),
                "control_count": own,
                "reported_at": reported_at,
                "fresh": fresh,
                "lease_at_admission": all(r["lease_at_admission"] for r in reports),
            }
            executor_free = max(maximum - used, 0)
            if not fresh:
                defer = DEFER_EXECUTOR_STALE
            # The guardian figures bind only while their own sample is fresh. Absent figures
            # impose no bound (the guardian enforces its limit at reserve); an inconsistent
            # report or a stale sample defers.
            with_figures = [r for r in reports if r["guardian_state"] == "present"]
            if any(r["guardian_state"] == "inconsistent" for r in reports):
                defer = defer or DEFER_GUARDIAN_UNREADABLE
                guardian = {"max_open_frames": None, "open_frames": None}
            elif with_figures:
                stale = [
                    r
                    for r in with_figures
                    if r["guardian_sampled_at"] is None
                    or (now - r["guardian_sampled_at"]).total_seconds() > CAPACITY_STALE_SECONDS
                ]
                gmax = sum(r["guardian_max_open_frames"] for r in with_figures)
                gopen = sum(r["guardian_open_frames"] for r in with_figures)
                guardian = {"max_open_frames": gmax, "open_frames": gopen}
                if stale:
                    defer = defer or DEFER_GUARDIAN_STALE
                    guardian["sampled_at_stale"] = True
                    guardian["exit"] = GUARDIAN_STALE_EXIT
                else:
                    guardian_free = max(gmax - gopen, 0)

    control_free = None if width is None else max(width - len(held), 0)
    candidates = [
        (LIMIT_CONTROL, control_free),
        (LIMIT_EXECUTOR, executor_free),
        (LIMIT_GUARDIAN, guardian_free),
    ]
    known = [(name, free) for name, free in candidates if free is not None]
    free_slots: int | None
    binding: str | None
    if defer is not None:
        free_slots, binding = 0, None
    elif known:
        binding, free_slots = min(known, key=lambda item: item[1])
    else:
        free_slots, binding = None, None
    return {
        "provider": getattr(provider, "provider_id", "salad"),
        "held": held,
        "limits": {
            "control_width": width,
            "executor": executor,
            "guardian": guardian,
            "project": _project_limits(reader, project_id),
        },
        "legacy": legacy,
        "free_slots": free_slots,
        "binding_limit": binding,
        "defer_reason": defer,
    }


def slot_mismatch(
    connection: Any,
    provider: Any,
    *,
    now: datetime,
    project_id: str,
    worker: str,
    held: list[dict[str, Any]] | Callable[[], list[dict[str, Any]]] | None = None,
) -> dict[str, Any] | None:
    """Evidence (counts only) when a fresh executor report disagrees with control's ledger:
    the executor has more routes in flight than control has ``executing`` attempts on that
    worker, or the guardian has more open frames than control holds slots. None otherwise.

    ``held`` (a list, or a callable returning it) is the provider-wide held list a caller
    computed once for many workers; None computes it here, per call."""
    reader = _Reader(connection)
    report = executor_report(reader, worker)
    if report is None or not report["valid"]:
        return None
    if (now - _parse(report["reported_at"])).total_seconds() > CAPACITY_STALE_SECONDS:
        return None
    row = reader.one(
        """SELECT count(*) AS n FROM campaign_stage_attempts a
        JOIN campaign_salad_attempts sa ON sa.attempt_id=a.id
        JOIN execution_grants g ON g.id=a.grant_id
        WHERE sa.phase='executing' AND g.worker_principal_id=?""",
        (worker,),
    )
    executing = int(row["n"]) if row else 0
    if held is None:
        held_list = _held(reader, provider)
    else:
        held_list = held() if callable(held) else held
    held_count = len(held_list)
    evidence: dict[str, Any] = {
        "executor_in_flight": report["in_flight"],
        "control_executing": executing,
        "guardian_open_frames": report["guardian_open_frames"],
        "control_held": held_count,
    }
    over_executor = report["in_flight"] > executing
    opened = report["guardian_open_frames"]
    over_guardian = opened is not None and opened > held_count
    return evidence if over_executor or over_guardian else None


def held_summary(entry: dict[str, Any]) -> str:
    """Held slots as counts per reason, for a wait event."""
    counts: dict[str, int] = {}
    for holder in entry["held"]:
        counts[holder["reason"]] = counts.get(holder["reason"], 0) + 1
    return ", ".join(f"{n} {reason}" for reason, n in sorted(counts.items())) or "none"


def utcnow() -> datetime:
    return datetime.now(UTC)


def project_ledgers(store: Any, principal: Any, project_id: str) -> dict[str, Any]:
    """The read route's body: the ledger of each registered Salad provider instance, read as
    ``principal``. The held list (ids, stage keys, phases) holds only holders whose campaign is
    in ``project_id``, in the reader's organization, and readable by the reader; every other
    holder (the width is shared provider-wide) is reduced to its reason, as counts in
    ``held_elsewhere``."""
    from .campaign_providers import get_provider
    from .campaign_read_scope import may_read
    from .store import _connect

    connection = _connect(store.database_path)
    try:
        actor = store._read_actor(connection, principal)
        store._project(connection, actor, project_id)
        try:
            provider = get_provider("salad")
        except KeyError:
            return {"project_id": project_id, "providers": []}
        entry = ledger(connection, provider, now=utcnow(), project_id=project_id)
        scope = {
            row["id"]
            for row in connection.execute(
                "SELECT id FROM campaigns WHERE project_id=? AND org_id=?",
                (project_id, actor["org_id"]),
            )
        }
        visible: list[dict[str, Any]] = []
        elsewhere: dict[str, int] = {}
        for held in entry["held"]:
            campaign_id = held.get("campaign_id")
            if campaign_id in scope and may_read(connection, actor, campaign_id):
                visible.append(held)
            else:
                elsewhere[held["reason"]] = elsewhere.get(held["reason"], 0) + 1
        entry["held"] = describe_holders(connection, visible, now=utcnow())
        entry["held_elsewhere"] = dict(sorted(elsewhere.items()))
        return {"project_id": project_id, "providers": [entry]}
    finally:
        connection.close()


def width_below_control_refusal(state_dir: Any) -> str | None:
    """At serve start: the named refusal when every Salad worker's fresh executor report has a
    summed ``max_concurrent_paid_routes`` below control's ``salad_max_concurrent_routes``, else
    None. Control could otherwise grant routes the executor will never lease. Only fresh
    reports count (an old one is the executor's past config, and control is the service the
    executor reports to); an unreadable or absent database is not a refusal here.

    Also refuses control's width above 4 unless the database is in WAL mode (ADR 0349): an absent
    one is refused here, and one whose mode cannot be read raises ``JournalModeUnreadable``, so
    serve does not start either way."""
    from pathlib import Path

    from .campaign_providers import get_provider
    from .store import _database_path

    try:
        provider = get_provider("salad")
    except KeyError:
        return None
    width = getattr(provider, "route_width", None)
    from .db_journal import JournalModeUnreadable, width_needs_wal_refusal

    # ADR 0349: a width above 4 needs the control database in WAL mode.
    try:
        journal = width_needs_wal_refusal(Path(state_dir), "salad_max_concurrent_routes", width)
    except JournalModeUnreadable as error:
        # The caller prints only a generic line for a failure that is not a refused setting.
        print(f"serve not started: {error}", file=sys.stderr)
        raise
    if journal is not None:
        return journal
    workers = provider_workers(provider)
    path = Path(_database_path(Path(state_dir)))
    if width is None or not workers or not path.exists():
        return None
    try:
        connection = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=5)
    except sqlite3.Error:
        return None
    try:
        reader = _Reader(connection)
        now = utcnow()
        widths = []
        for worker in workers:
            report = executor_report(reader, worker)
            if (
                report is None
                or not report["valid"]
                or (now - _parse(report["reported_at"])).total_seconds() > CAPACITY_STALE_SECONDS
            ):
                return None
            widths.append(report["max"])
    except sqlite3.Error:
        return None
    finally:
        connection.close()
    if sum(widths) >= width:
        return None
    return (
        f"{FINDING_WIDTH_BELOW_CONTROL}: the executor reports max_concurrent_paid_routes "
        f"{sum(widths)}, below control's salad_max_concurrent_routes {width}; set control's "
        "width to at most the executor's, or raise the executor's"
    )


# ADR 0294: plain words for each held slot (who holds it, why it counts, since when).
_REASON_WORDS = {
    HELD_LIVE: "a live route",
    HELD_UNKNOWN: "an attempt whose outcome is unknown and whose route end control has not "
    "confirmed",
    HELD_OPEN_FRAME: "a guardian frame that still reads open although the attempt has ended",
}


def _age_words(seconds: float) -> str:
    seconds = max(int(seconds), 0)
    if seconds >= 2 * 86400:
        return f"{seconds // 86400} days"
    if seconds >= 2 * 3600:
        return f"{seconds // 3600} hours"
    if seconds >= 120:
        return f"{seconds // 60} minutes"
    return f"{seconds} seconds"


def describe_holders(
    connection: Any, held: list[dict[str, Any]], *, now: datetime
) -> list[dict[str, Any]]:
    """Each holder with its attempt number, grant, campaign status, ``held_since`` (the
    attempt's creation), ``age_seconds`` and a plain-words ``explanation``. Read-only; a holder
    whose rows cannot be read keeps its fields and gets a shorter explanation."""
    reader = _Reader(connection)
    described = []
    for holder in held:
        row = reader.one(
            """SELECT a.attempt, a.status, a.grant_id, a.created_at, c.status AS campaign_status,
            g.revision AS grant_revision
            FROM campaign_stage_attempts a JOIN campaigns c ON c.id=a.campaign_id
            LEFT JOIN execution_grants g ON g.id=a.grant_id WHERE a.id=?""",
            (holder["attempt_id"],),
        )
        entry = dict(holder)
        why = _REASON_WORDS.get(holder["reason"], holder["reason"])
        who = f"{holder.get('campaign_id')} ({holder.get('stage_key')})"
        if row is None:
            entry["explanation"] = f"slot held by {who}: {why}"
            described.append(entry)
            continue
        since = row["created_at"]
        try:
            age = (now - _parse(since)).total_seconds()
        except (TypeError, ValueError):
            age = None
        entry.update(
            attempt=row["attempt"],
            attempt_status=row["status"],
            campaign_status=row["campaign_status"],
            held_since=since,
            age_seconds=None if age is None else int(age),
        )
        ended = row["campaign_status"] in ("succeeded", "stopped", "failed", "cancelled")
        run = f"{row['campaign_status']} run" if ended else "run"
        text = f"slot held by {run} {who} attempt {row['attempt']} since {str(since)[:10]}"
        if age is not None:
            text += f" ({_age_words(age)})"
        text += f": {why}"
        if holder["reason"] == HELD_UNKNOWN and row["grant_id"] is not None:
            text += (
                f". Check the container with `tessera campaign salad-group-state --attempt-id "
                f"{holder['attempt_id']}`; if the group is gone, the guardian final is settled "
                "and the run has ended, it is safe to release with `tessera campaign "
                f"reconcile-retryable --grant-id {row['grant_id']} --expected-revision "
                f"{row['grant_revision']} --dry-run` (ADR 0294), then without --dry-run"
            )
        entry["explanation"] = text
        described.append(entry)
    return described

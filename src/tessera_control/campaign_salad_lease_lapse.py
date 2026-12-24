"""A Salad attempt whose worker authority lapsed before its route started (ADR 0046).

Between packaging and ``start_route`` a Salad attempt can wait a long time for its plan and
source-use reviews. The execution lease the executor took at packaging has a fixed hard expiry
(the grant, the worker credential and the task's own duration bound, counted from the lease),
and a soft lease that lapsed is never renewed outside a running live check. So a long review
wait can leave the attempt holding authority that can no longer route, and the executor's
worker registration can go stale while it has nothing current to renew. Nothing was ever sent
to the provider in these phases.

Such an attempt is not a permanent failure of the stage. The runner unwinds it through the
existing unclaimed path (cancel any proposed route, revoke the grant, reconcile at 0 on the
store's own no-claim proof) and requeues the stage as ``not_started``: an attempt number, not a
scientific retry, with a fresh grant and lease. The identical-repeat bound of ADR 0046 still
holds (``MAX_AUTO_REQUEUES``): past it the attempt keeps ``t1_salad_unclaimed`` and the stage's
own scientific retry bound decides.

The same unwind also takes an attempt whose lease is still current but can no longer cover its
route window (``LEASE_WINDOW_SHORT_BEFORE_ROUTE``): the lease's hard expiry is fixed at issue,
before packaging, so a long review or a long executor/guardian queue comes out of the run itself,
and the guardian would cut the workload at the shortened deadline (a permanent
``route_deadline_reached``). Before ``start_route`` and while a started route has no launch effect
(the executor has not marked it executing and nothing was ever sent), a lease that lost more than
``PRE_ROUTE_WAIT_TOLERANCE_SECONDS`` to waiting and whose remaining hard life is shorter than the
route window is requeued for a fresh grant and lease, at 0 on the store's own no-claim proof,
under the same repeat bound. The route still never runs past its lease, grant or credential.
The run a lease must still cover is the route window, but never more than any lease is issued
for (declared duration plus provisioning allowance), and when no fresh lease could cover it either
(a credential, grant or approval expiry binds) the attempt is closed ``lease_capped_by_expiry``
instead of being requeued in a loop, or ``lease_bound_by_grant_ttl`` (the stage fails) when the
stage's own grant lifetime is what caps it (``campaign_salad_lease_cap``).

Everything here is read from the store, never parsed from a refusal message, and it applies
only before the route ran: a completed ``start_route`` takes this path only while the route has no
create or start effect, and a claimed provider effect still takes the claimed unwind inside
``unwind``. A refusal that is not about
worker authority (a review, policy, capability or configuration refusal) is untouched and stays
fail-closed.
"""

from __future__ import annotations

import json
import math
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any

from . import campaign_salad_lease_cap as lease_cap
from . import control_stall
from .campaign_autoreconcile import MAX_AUTO_REQUEUES, NOT_STARTED, repeat_count
from .salad_precreate import launch_effects
from .store import _parse_utc, _utc_string
from .workers import heartbeat_stale

if TYPE_CHECKING:
    import sqlite3

    from .campaign_runner import _Ctx
    from .campaign_salad import SaladStageDriver

# Most a soft lease may be past its expiry before the route when control itself was stalled.
SOFT_LAPSE_CREDIT_CAP_SECONDS = 300
# Most a lease's hard expiry is extended, once, before the route for control's own stall.
HARD_CREDIT_CAP_SECONDS = 600
LEASE_STALL_CREDITED_EVENT = "execution.lease_stall_credited"
# The lease the attempt was packaged under can no longer authorize its route.
LEASE_LAPSED_BEFORE_ROUTE = "lease_lapsed_before_route"
# Control refused a pre-route step because the attempt's worker is not ready or not seen
# within its heartbeat window (``WorkerRegistryStore.require_ready_worker``).
WORKER_UNAVAILABLE_BEFORE_ROUTE = "worker_unavailable_before_route"
REQUEUE_EVENT = "campaign.salad_requeued_before_route"
# Phases checked before their handler runs. ``awaiting_review`` is left to finish its review
# first: a requeue there would only open a new review stop for every lapse while a person is
# away; once the review is approved the next phase is checked and requeued once.
CHECKED_PHASES = frozenset({"leased", "reviewed", "capability_ready", "route_proposed"})
# Phases whose handler refusals are examined (every pre-route phase).
PRE_ROUTE = frozenset(
    {"leased", "awaiting_review", "reviewed", "capability_ready", "route_proposed"}
)
# The lease is current but its remaining hard life no longer covers the route window, after more
# than PRE_ROUTE_WAIT_TOLERANCE_SECONDS of waiting since it was issued (reviews, queues).
LEASE_WINDOW_SHORT_BEFORE_ROUTE = "lease_window_short_before_route"
# Waiting before the route that a lease may absorb: the route window already carries a 1500 s
# provisioning allowance beyond the declared run (ADR 0206), so a few minutes of review or queue
# leave the run whole. Past this the attempt takes a fresh lease instead of a shortened run.
PRE_ROUTE_WAIT_TOLERANCE_SECONDS = 600
# Phases checked for a short lease window: just before ``start_route``, and a started route the
# executor has not launched yet (no create or start effect).
WINDOW_CHECKED_PHASES = frozenset({"route_proposed", "route_started"})
_DETAILS = {
    LEASE_WINDOW_SHORT_BEFORE_ROUTE: (
        "the lease's remaining hard life no longer covered the route window after waiting "
        "before the route; nothing was sent to the provider"
    ),
}


def _control_now() -> datetime:
    """Control's own clock: it judges lease and heartbeat bounds on wall-clock UTC (never the
    runner's scheduling clock), so these checks agree with the refusal they anticipate."""
    return datetime.now(UTC)


def lease_problem(driver: SaladStageDriver, row: dict[str, Any], now: datetime) -> str | None:
    """Why the attempt's recorded lease can no longer authorize a route, or None."""
    if row.get("lease_id") is None:
        return None
    lease = driver.runner._one(
        "SELECT epoch, expires_at, hard_expires_at, renewed_at FROM execution_leases WHERE id=?",
        (row["lease_id"],),
    )
    if lease is None:
        return LEASE_LAPSED_BEFORE_ROUTE
    try:
        soft = _parse_utc(lease["expires_at"])
        hard = _parse_utc(lease["hard_expires_at"])
    except (TypeError, ValueError):
        return LEASE_LAPSED_BEFORE_ROUTE
    if row.get("epoch") is not None and lease["epoch"] != row["epoch"]:
        return LEASE_LAPSED_BEFORE_ROUTE
    if hard <= now:
        return LEASE_LAPSED_BEFORE_ROUTE
    # A soft lease that lapsed only while control itself was stalled is not yet lost: the
    # executor renews a lapsed pre-route lease in process (same epoch, fenced as ever), so it
    # gets as long past its expiry as control was stalled since its last renewal, capped.
    if soft <= now and (now - soft).total_seconds() > soft_lapse_credit(lease, now):
        return LEASE_LAPSED_BEFORE_ROUTE
    return None


def soft_lapse_credit(lease: Any, now: datetime) -> float:
    """Seconds a soft lease may be past its expiry before the route (item 2): the control stall
    recorded since its last renewal, at most ``SOFT_LAPSE_CREDIT_CAP_SECONDS``; 0 if unreadable."""
    try:
        renewed = _parse_utc(lease["renewed_at"])
    except (KeyError, IndexError, TypeError, ValueError):
        return 0.0
    return min(SOFT_LAPSE_CREDIT_CAP_SECONDS, control_stall.stalled_seconds(renewed, now))


def window_shortfall(
    issued: datetime, hard: datetime, now: datetime, window_seconds: int, *, margin: float = 0
) -> int | None:
    """Seconds by which the lease's remaining hard life (at ``now + margin``) falls short of the
    route window, or None when it covers it or when the lease waited at most
    ``PRE_ROUTE_WAIT_TOLERANCE_SECONDS`` since it was issued.

    Only time lost to waiting counts: a lease that a grant or credential clamped from its issue
    would be no longer if taken again, so it is never short here before it has waited. Shared by
    the runner (before ``start_route``) and the executor (before ``mark_executing``)."""
    at = now + timedelta(seconds=margin)
    remaining = (hard - at).total_seconds()
    if remaining >= window_seconds:
        return None
    if (at - issued).total_seconds() <= PRE_ROUTE_WAIT_TOLERANCE_SECONDS:
        return None
    return math.ceil(window_seconds - remaining)


def window_problem(driver: SaladStageDriver, row: dict[str, Any], now: datetime) -> str | None:
    """``LEASE_WINDOW_SHORT_BEFORE_ROUTE`` when the attempt's lease can no longer cover its route
    window (``window_shortfall``) and nothing was sent for the route, else None."""
    return None if short_need(driver, row, now) is None else LEASE_WINDOW_SHORT_BEFORE_ROUTE


def short_need(driver: SaladStageDriver, row: dict[str, Any], now: datetime) -> int | None:
    """The seconds the lease must still cover (``lease_cap.needed_seconds``) when it falls short
    of them after waiting and nothing was sent for the route, else None.

    Only a route with no create or start effect, no provider reference and no live receipt, in
    ``route_proposed`` or ``route_started`` (never ``executing``) qualifies. Anything unreadable
    is None here: the ordinary checks still apply."""
    if (
        row.get("phase") not in WINDOW_CHECKED_PHASES
        or row.get("lease_id") is None
        or row.get("route_id") is None
        or row.get("provider_id") is not None
        or row.get("live_receipt_json") is not None
    ):
        return None
    state = driver.route_state(row["route_id"])
    if state is None or state.get("provider_id") is not None or launch_effects(state):
        return None
    try:
        window = int(state["proposal"]["selection"]["resources"]["max_seconds"])
    except (KeyError, TypeError, ValueError):
        return None
    lease = driver.runner._one(
        """SELECT l.issued_at, l.hard_expires_at, t.max_duration_seconds
        FROM execution_leases l LEFT JOIN execution_grants g ON g.id = l.grant_id
        LEFT JOIN tasks t ON t.id = g.task_id WHERE l.id=?""",
        (row["lease_id"],),
    )
    if lease is None:
        return None
    try:
        issued = _parse_utc(lease["issued_at"])
        hard = _parse_utc(lease["hard_expires_at"])
    except (TypeError, ValueError):
        return None
    need = lease_cap.needed_seconds(window, lease["max_duration_seconds"])
    if window_shortfall(issued, hard, now, need) is None:
        return None
    return need


def stall_credit(
    driver: SaladStageDriver,
    ctx: _Ctx,
    attempt: dict[str, Any],
    row: dict[str, Any],
    need: int,
    now: datetime,
) -> bool:
    """Extend a short lease's hard expiry once by the time control itself was stalled (item 2,
    step E), instead of requeueing; True when it was credited.

    Only before ``start_route`` (``route_proposed``, start not completed) with no create or start
    effect, no provider reference, no live receipt and no observation for the grant. Every
    condition is re-checked in the ONE write transaction that moves ``hard_expires_at`` and
    records ``LEASE_STALL_CREDITED_EVENT``: lease epoch current (attempt, grant and task epoch),
    grant active and unexpired, no earlier credit for the lease. The shortfall is measured at the
    executor's launch margin (``EXECUTOR_WINDOW_MARGIN_SECONDS``) so the executor's own window
    check agrees; it must be at most ``min(HARD_CREDIT_CAP_SECONDS, stalled since issue)``, and
    the new hard expiry ``min(grant expiry, worker credential expiry, old hard + shortfall)`` must
    cover all of it, else nothing is written and the attempt requeues as before. Anything
    unreadable or refused is False (fail closed); a runner that lost its own lease raises."""
    from .campaign_runner import _LeaseLost
    from .campaign_salad_executor import EXECUTOR_WINDOW_MARGIN_SECONDS

    try:
        with driver.runner.store.runner_connection() as connection:
            return _credit(
                driver, connection, ctx, attempt, row, need, now, EXECUTOR_WINDOW_MARGIN_SECONDS
            )
    except _LeaseLost:
        raise
    except Exception:  # noqa: BLE001 - any failure leaves the lease as it was: requeue
        return False


def _credit(
    driver: SaladStageDriver,
    connection: Any,
    ctx: _Ctx,
    attempt: dict[str, Any],
    row: dict[str, Any],
    need: int,
    now: datetime,
    margin: int,
) -> bool:
    driver.runner._hold_lease(connection)
    salad = connection.execute(
        """SELECT phase, lease_id, epoch, route_id, provider_id, live_receipt_json
        FROM campaign_salad_attempts WHERE attempt_id=?""",
        (attempt["id"],),
    ).fetchone()
    if (
        salad is None
        or salad["phase"] != "route_proposed"
        or salad["lease_id"] is None
        or salad["lease_id"] != row.get("lease_id")
        or salad["route_id"] is None
        or salad["provider_id"] is not None
        or salad["live_receipt_json"] is not None
    ):
        return False
    if driver.runner.steps.completed(
        connection, ctx.campaign["id"], attempt["stage_key"], attempt["attempt"], "start_route", 0
    ):
        return False
    lease = connection.execute(
        "SELECT * FROM execution_leases WHERE id=?", (salad["lease_id"],)
    ).fetchone()
    if lease is None or (salad["epoch"] is not None and lease["epoch"] != salad["epoch"]):
        return False
    grant = connection.execute(
        "SELECT * FROM execution_grants WHERE id=?", (lease["grant_id"],)
    ).fetchone()
    if grant is None or grant["status"] != "active" or grant["epoch"] != lease["epoch"]:
        return False
    task_epoch = connection.execute(
        "SELECT epoch FROM execution_task_epochs WHERE task_id=?", (grant["task_id"],)
    ).fetchone()
    if task_epoch is None or task_epoch["epoch"] != lease["epoch"]:
        return False
    if connection.execute(
        "SELECT 1 FROM execution_observations WHERE grant_id=? LIMIT 1", (grant["id"],)
    ).fetchone():
        return False
    state = connection.execute(
        """SELECT payload_json FROM events WHERE event_type='remote_execution.state'
        AND json_extract(payload_json,'$.id')=? ORDER BY cursor DESC LIMIT 1""",
        (salad["route_id"],),
    ).fetchone()
    if state is None:
        return False
    route = json.loads(state["payload_json"])
    if route.get("provider_id") is not None or launch_effects(route):
        return False
    if connection.execute(
        """SELECT 1 FROM events WHERE event_type=?
        AND json_extract(payload_json,'$.lease_id')=? LIMIT 1""",
        (LEASE_STALL_CREDITED_EVENT, lease["id"]),
    ).fetchone():
        return False
    credential_expiry = _worker_credential_expiry(connection, lease, grant)
    if credential_expiry is None:
        return False
    issued = _parse_utc(lease["issued_at"])
    hard = _parse_utc(lease["hard_expires_at"])
    grant_expiry = _parse_utc(grant["expires_at"])
    if hard <= now or grant_expiry <= now or credential_expiry <= now:
        return False
    short = window_shortfall(issued, hard, now, need, margin=margin)
    if short is None:
        return False
    stalled = control_stall.stalled_seconds(issued, now)
    if short > min(HARD_CREDIT_CAP_SECONDS, stalled):
        return False
    wanted = hard + timedelta(seconds=short)
    if min(grant_expiry, credential_expiry, wanted) < wanted:
        return False  # the grant or credential bounds leave it short: requeue as before
    updated = connection.execute(
        """UPDATE execution_leases SET hard_expires_at=?
        WHERE id=? AND epoch=? AND hard_expires_at=?""",
        (_utc_string(wanted), lease["id"], lease["epoch"], lease["hard_expires_at"]),
    )
    if updated.rowcount != 1:
        return False
    driver.runner.store.record_runner_event(
        connection,
        ctx.campaign,
        LEASE_STALL_CREDITED_EVENT,
        {
            "attempt_id": attempt["id"],
            "grant_id": grant["id"],
            "lease_id": lease["id"],
            "epoch": lease["epoch"],
            "seconds": int(short),
            "stalled_seconds": round(stalled, 3),
        },
        task_id=grant["task_id"],
    )
    return True


def capped_problem(
    driver: SaladStageDriver, ctx: _Ctx, attempt: dict[str, Any], need: int, now: datetime
) -> str | None:
    """``LEASE_CAPPED_BY_EXPIRY`` (its record emitted once) when no fresh grant and lease could
    cover ``need`` seconds either, so a requeue would only loop, or ``LEASE_BOUND_BY_GRANT_TTL``
    when the stage's own grant lifetime is what caps it (waiting could never end); else None
    (requeue)."""
    from .campaign_salad import salad_config
    from .campaign_steps import StepFailed

    try:
        worker = driver._grant(attempt)["worker_principal_id"]
        ttl = salad_config(driver._spec(ctx, attempt["stage_key"])).grant_ttl_seconds
        record = lease_cap.shortfall(driver.runner, ctx.approval, worker, ttl, need, now)
    except (KeyError, TypeError, ValueError, StepFailed):
        return None  # unreadable: the ordinary bounded requeue still applies
    if record is None:
        return None
    driver._emit_once(
        ctx,
        lease_cap.CAPPED_EVENT,
        {"attempt_id": attempt["id"]},
        {
            "stage_key": attempt["stage_key"],
            "attempt": attempt["attempt"],
            "worker_principal_id": worker,
            **record,
        },
    )
    if lease_cap.is_static(record):
        return lease_cap.LEASE_BOUND_BY_GRANT_TTL
    return lease_cap.LEASE_CAPPED_BY_EXPIRY


def _worker_credential_expiry(
    connection: sqlite3.Connection, lease: Any, grant: Any
) -> datetime | None:
    """The expiry that bounds a hard credit: the worker's own (``audience='worker'``) live
    credential (``credentials.principal_id`` is unique, so at most one row). When the worker
    registry binds a credential in the grant's project, only that one counts. None (no
    credit) when no live worker credential binds or an expiry is unreadable."""
    rows = connection.execute(
        """SELECT id, expires_at FROM credentials WHERE principal_id=?
        AND audience='worker' AND revoked_at IS NULL""",
        (lease["worker_principal_id"],),
    ).fetchall()
    if not rows:
        return None
    try:
        expiries = {row["id"]: _parse_utc(row["expires_at"]) for row in rows}
    except (TypeError, ValueError):
        return None
    bound = connection.execute(
        """SELECT credential_id FROM worker_registry WHERE worker_principal_id=?
        AND project_id=? AND org_id=(SELECT org_id FROM projects WHERE id=?)""",
        (lease["worker_principal_id"], grant["project_id"], grant["project_id"]),
    ).fetchall()
    if bound:
        # The registry names the credential the worker uses: only that one bounds the
        # credit; when it is revoked or not a worker credential, there is no credit.
        used = {row["credential_id"] for row in bound} & set(expiries)
        return expiries[used.pop()] if len(used) == 1 else None
    return next(iter(expiries.values()))


def worker_problem(driver: SaladStageDriver, grant: dict[str, Any], now: datetime) -> str | None:
    """Why control's ``require_ready_worker`` would refuse the grant's worker with a Conflict
    (not ready, invalid liveness, not seen within its heartbeat window), or None.

    Read the way control reads it: the registry row of the worker's own credential in the
    grant's org and project. A missing row is control's Forbidden "not registered", a
    configuration problem, never a transient lapse, so it is None here too."""
    worker = driver.runner._one(
        """SELECT registry.lifecycle_state, registry.last_seen_at FROM worker_registry registry
        JOIN credentials ON credentials.id = registry.credential_id
        WHERE registry.worker_principal_id=? AND credentials.principal_id=?
        AND registry.project_id=?
        AND registry.org_id=(SELECT org_id FROM projects WHERE id=?)""",
        (
            grant["worker_principal_id"],
            grant["worker_principal_id"],
            grant["project_id"],
            grant["project_id"],
        ),
    )
    if worker is None:
        return None
    if worker["lifecycle_state"] != "ready":
        return WORKER_UNAVAILABLE_BEFORE_ROUTE
    try:
        seen = _parse_utc(worker["last_seen_at"])
    except (TypeError, ValueError):
        return WORKER_UNAVAILABLE_BEFORE_ROUTE
    if heartbeat_stale(seen, now):
        return WORKER_UNAVAILABLE_BEFORE_ROUTE
    return None


# ``+project_id``: same rows, but SQLite seeks ``events_by_type_cursor`` (this event type only)
# instead of scanning every event of the project through ``events_by_project_cursor``.
RECORDED_REASON_SQL = (
    "SELECT json_extract(payload_json,'$.reason') AS reason FROM events "
    "WHERE +project_id=? AND event_type=? "
    "AND json_extract(payload_json,'$.campaign_id')=? "
    "AND json_extract(payload_json,'$.attempt_id')=? LIMIT 1"
)


def recorded_reason(driver: SaladStageDriver, ctx: _Ctx, attempt: dict[str, Any]) -> str | None:
    """The reason this attempt was already taken off its route for, if it was."""
    event = driver.runner._one(
        RECORDED_REASON_SQL,
        (ctx.campaign["project_id"], REQUEUE_EVENT, ctx.campaign["id"], attempt["id"]),
    )
    return None if event is None else str(event["reason"])


def _started(driver: SaladStageDriver, ctx: _Ctx, attempt: dict[str, Any]) -> bool:
    with driver.runner.store.runner_connection() as connection:
        return (
            driver.runner.steps.completed(
                connection,
                ctx.campaign["id"],
                attempt["stage_key"],
                attempt["attempt"],
                "start_route",
                0,
            )
            is not None
        )


# ADR 0241: requeue reasons that are a lapse of the lease or worker authority before the route.
LAPSE_REASONS = frozenset(
    {LEASE_LAPSED_BEFORE_ROUTE, LEASE_WINDOW_SHORT_BEFORE_ROUTE, WORKER_UNAVAILABLE_BEFORE_ROUTE}
)
# The ``waiting_reason`` prefix of an executor-reported deferral (``record_salad_deferral``).
EXECUTOR_DEFERRED_PREFIX = "executor_deferred:"


def deferral_reason(driver: SaladStageDriver, attempt_id: str) -> str | None:
    """The executor's last reported deferral of the attempt's route, or None."""
    row = driver.runner._one(
        "SELECT waiting_reason FROM campaign_salad_attempts WHERE attempt_id=?", (attempt_id,)
    )
    reason = None if row is None else row["waiting_reason"]
    if isinstance(reason, str) and reason.startswith(EXECUTOR_DEFERRED_PREFIX):
        return reason[len(EXECUTOR_DEFERRED_PREFIX) :][:120]
    return None


# ADR 0241 addendum: executor/guardian capacity waits (``_defer`` tokens of
# ``campaign_salad_executor``). A release whose recorded deferral is one of these is a queue wait,
# not a use of the stage; unreadable-state tokens (``lease_unreadable``,
# ``guardian_capacity_unreadable``, ``lease_window_short``) are not.
QUEUE_WAIT_DEFERRALS = frozenset(
    {
        "draining_after_no_receipt",
        "executor_route_limit",
        "guardian_frame_limit",
        "guardian_limit_unknown",
        # ADR 0298: the guardian's own Salad reads are failing; a launch waits the outage out.
        "provider_unreadable",
    }
)
# The executor's token for a lease that waited too long (``_lease_covers_window``).
LEASE_WINDOW_SHORT_DEFERRAL = "lease_window_short"
# The unambiguous token this module writes into the detail of a queue-wait release.
QUEUE_WAIT_TOKEN = "(queue_wait)"
# The longest the next placement is held after a queue-wait release while the executor still
# reports itself full: past the longest route window plus its provisioning allowance a full
# executor is stuck rather than busy, and the stage goes on under its attempt-number cap.
QUEUE_WAIT_HOLD_MAX_SECONDS = 4 * 3600
QUEUE_WAIT_HOLD_EVENT = "campaign.salad_queue_wait_hold"


def is_queue_wait(attempt: dict[str, Any]) -> bool:
    """True for a ``not_started`` release this module marked as an executor queue wait."""
    return attempt["failure_class"] == NOT_STARTED and QUEUE_WAIT_TOKEN in (
        attempt["failure_detail"] or ""
    )


def queue_wait_releases(attempts: list[dict[str, Any]]) -> int:
    """Attempts of a stage released before their route only because the executor queue was
    full (``is_queue_wait``)."""
    return sum(1 for attempt in attempts if is_queue_wait(attempt))


def queue_wait_hold(
    runner: Any, ctx: _Ctx, latest: dict[str, Any], now: datetime
) -> dict[str, Any] | None:
    """The executor's capacity report when the stage's next placement should wait: the latest
    attempt is a queue-wait release, at most ``QUEUE_WAIT_HOLD_MAX_SECONDS`` ago, and its
    worker's latest capacity report is readable, fresh and still full, by the executor's own
    width or by the guardian's open frames it sampled (an old sample says nothing). Else None
    (place now, as before). Placing into a full executor or guardian would only spend another
    attempt number on a wait."""
    from . import campaign_salad_slots as slots

    if not is_queue_wait(latest) or latest["grant_id"] is None:
        return None
    released = runner._one(
        """SELECT created_at FROM events WHERE project_id=? AND event_type=?
        AND json_extract(payload_json,'$.campaign_id')=?
        AND json_extract(payload_json,'$.attempt_id')=? LIMIT 1""",
        (ctx.campaign["project_id"], REQUEUE_EVENT, ctx.campaign["id"], latest["id"]),
    )
    grant = runner._one(
        "SELECT worker_principal_id FROM execution_grants WHERE id=?", (latest["grant_id"],)
    )
    if released is None or grant is None:
        return None
    try:
        if (now - _parse_utc(released["created_at"])).total_seconds() > (
            QUEUE_WAIT_HOLD_MAX_SECONDS
        ):
            return None
        report = slots.executor_report(slots._Reader(runner), grant["worker_principal_id"])
        if report is None or not report["valid"]:
            return None
        if (now - _parse_utc(report["reported_at"])).total_seconds() > (
            slots.CAPACITY_STALE_SECONDS
        ):
            return None
        guardian_full = (
            report["guardian_state"] == "present"
            and report["guardian_sampled_at"] is not None
            and (now - report["guardian_sampled_at"]).total_seconds()
            <= slots.CAPACITY_STALE_SECONDS
            and report["guardian_open_frames"] >= report["guardian_max_open_frames"]
        )
    except (TypeError, ValueError, KeyError):
        return None
    if report["in_flight"] + report["leased_pending"] < report["max"] and not guardian_full:
        return None
    return {
        "in_flight": report["in_flight"],
        "leased_pending": report["leased_pending"],
        "max_concurrent_paid_routes": report["max"],
        **(
            {
                "guardian_open_frames": report["guardian_open_frames"],
                "guardian_max_open_frames": report["guardian_max_open_frames"],
            }
            if guardian_full
            else {}
        ),
    }


def requeue(
    driver: SaladStageDriver,
    ctx: _Ctx,
    attempt: dict[str, Any],
    reason: str,
) -> bool:
    """Unwind the attempt (possibly over several passes) and close it ``not_started`` within
    ADR 0046's repeat bound; True when this pass made progress."""
    key = attempt["stage_key"]
    deferral = deferral_reason(driver, attempt["id"])
    driver._emit_once(
        ctx,
        REQUEUE_EVENT,
        {"attempt_id": attempt["id"]},
        {
            "stage_key": key,
            "attempt": attempt["attempt"],
            "reason": reason,
            # ADR 0241: why the executor last held the route back (its own report), if it did.
            "deferral_reason": deferral,
        },
    )
    if not driver.unwind(ctx, key, attempt):
        return True
    settled = driver.runner._attempt(attempt["id"])
    if settled["settled_cents"] is None:
        return True  # blocked by the unwind (a settlement mismatch): its own state stands
    if settled["settlement_basis"] != "unclaimed_zero" or settled["settled_cents"] != 0:
        # A person reconciled the grant, or a provider effect was charged: not a release at 0,
        # so never free and never "not started". The stage's own retry bound decides.
        driver.runner._set_attempt(
            attempt["id"],
            status="failed_transient",
            failure_class="t1_salad_unclaimed",
            failure_detail=(
                f"{reason}: worker authority lapsed before the route started; settled at "
                f"{settled['settled_cents']} cents ({settled['settlement_basis']})"
            )[:500],
        )
        return True
    if reason in (lease_cap.LEASE_CAPPED_BY_EXPIRY, lease_cap.LEASE_BOUND_BY_GRANT_TTL):
        # No fresh lease could cover the run: not requeued (that would loop), not a scientific
        # retry. A renewable bound makes the stage wait for it; the stage's own grant lifetime
        # fails the stage, since no renewal lifts it (``campaign_salad_lease_cap``).
        record = lease_cap.recorded(driver.runner, ctx, attempt["id"]) or {
            "binding": "unreadable",
            "available_seconds": None,
            "need_seconds": None,
        }
        static = reason == lease_cap.LEASE_BOUND_BY_GRANT_TTL
        driver.runner._set_attempt(
            attempt["id"],
            status="failed_permanent" if static else "failed_transient",
            failure_class=reason,
            failure_detail=lease_cap.detail(
                {**record, "binding": lease_cap.STATIC_BINDING} if static else record
            )[:500],
        )
        return True
    why = _DETAILS.get(
        reason,
        "worker authority lapsed before the route started; nothing was sent to the provider",
    )
    detail = f"{reason}: {why}; released at 0 ({reason})"
    if deferral:
        detail = f"{detail}; executor deferral: {deferral}"
    others = [a for a in driver.runner._attempts(ctx, key) if a["id"] != attempt["id"]]
    repeats = repeat_count(others, reason)
    failure_class = NOT_STARTED
    if repeats >= MAX_AUTO_REQUEUES and reason not in LAPSE_REASONS:
        # ADR 0046's identical-repeat bound: the release at 0 stands, but the stage's own
        # scientific retry bound decides from here.
        failure_class = "t1_salad_unclaimed"
        detail = f"{detail}; not requeued as not started: {reason} repeated {repeats + 1} times"
    if failure_class == NOT_STARTED and deferral in QUEUE_WAIT_DEFERRALS:
        # ADR 0241 addendum: only the executor's own capacity queue held it back.
        detail = f"{QUEUE_WAIT_TOKEN} {detail}"  # first: survives the 500 cut
    # ADR 0241: a lapse of worker authority before the route is never the stage's own failure,
    # however often it repeats; it stays ``not_started`` and the attempt-number cap ends it
    # (``not_started_exhausted``), never a scientific retry.
    driver.runner._set_attempt(
        attempt["id"],
        status="failed_transient",
        failure_class=failure_class,
        failure_detail=detail[:500],
    )
    return True


def before_handler(
    driver: SaladStageDriver,
    ctx: _Ctx,
    attempt: dict[str, Any],
    row: dict[str, Any],
) -> str | None:
    """The reason to requeue this pre-route attempt instead of running its phase, or None."""
    phase = row["phase"]
    if phase not in PRE_ROUTE and phase != "route_started":
        return None
    recorded = recorded_reason(driver, ctx, attempt)
    if recorded is not None:
        return recorded  # an unwind already under way finishes on later passes
    now = _control_now()
    if phase in CHECKED_PHASES and not _started(driver, ctx, attempt):
        lapsed = lease_problem(driver, row, now)
        if lapsed is not None:
            return lapsed
    need = short_need(driver, row, now)
    if need is None:
        return None
    if phase == "route_proposed" and stall_credit(driver, ctx, attempt, row, need, now):
        return None
    return capped_problem(driver, ctx, attempt, need, now) or LEASE_WINDOW_SHORT_BEFORE_ROUTE


# The refusal classes control itself raises when a step's worker authority is not current
# (``require_ready_worker``'s Conflict; a lapsed or fenced lease's Conflict). A refusal the
# runner raised locally (``step_refused_*``: operator configuration, capability declaration,
# an intent that no longer matches) or any other class is never a lapse.
CONTROL_AUTHORITY_REFUSALS = frozenset({"Conflict"})


def after_refusal(
    driver: SaladStageDriver,
    ctx: _Ctx,
    attempt: dict[str, Any],
    row: dict[str, Any],
    error: Any,
) -> str | None:
    """A pre-route step was refused: the reason to requeue, or None.

    Only a refusal control itself returned with the authority class (a Conflict, not a local
    ``step_refused``, a Forbidden or a replay of some other failure), and only when the store
    then shows that very authority lapsed: the attempt's lease, or its worker as
    ``require_ready_worker`` reads it. Review, policy and configuration refusals stay
    fail-closed."""
    if getattr(error, "error_class", None) not in CONTROL_AUTHORITY_REFUSALS:
        return None
    if row["phase"] not in PRE_ROUTE or _started(driver, ctx, attempt):
        return None
    now = _control_now()
    return lease_problem(driver, row, now) or worker_problem(driver, driver._grant(attempt), now)


__all__ = [
    "HARD_CREDIT_CAP_SECONDS",
    "LEASE_LAPSED_BEFORE_ROUTE",
    "LEASE_STALL_CREDITED_EVENT",
    "LEASE_WINDOW_SHORT_BEFORE_ROUTE",
    "LEASE_WINDOW_SHORT_DEFERRAL",
    "QUEUE_WAIT_DEFERRALS",
    "QUEUE_WAIT_TOKEN",
    "REQUEUE_EVENT",
    "WORKER_UNAVAILABLE_BEFORE_ROUTE",
    "after_refusal",
    "before_handler",
    "is_queue_wait",
    "queue_wait_hold",
    "queue_wait_releases",
    "requeue",
    "stall_credit",
    "window_shortfall",
]

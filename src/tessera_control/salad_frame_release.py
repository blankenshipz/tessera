"""The guardian's billable-frame fence follows control's settlement of an attempt.

When control settles or terminates a Salad attempt (an unclaimed zero, a human reconcile or
charge, a guardian-confirmed stop), the guardian may still hold that attempt's reservation open,
and with ``max_open_billable_frames`` 1 an open frame refuses every later reserve. This module is
the control half: a bounded, idempotent sweep (run by the provider's ``sweep``, so also after a
restart) that finds settled Salad attempts whose guardian frame is not yet known closed and asks
the guardian to close it. The guardian releases only on its own provider reads: a never-bound
frame on an exact-name 404 plus a complete project-list read, a bound one on an exact stopped
group. Nothing here releases anything; a sweep that stops asking leaves the frame to the
guardian's own deadline + margin path (fail closed).

Every ask is receipted as a runner event (frame id, attempt, reason, outcome, closed code, cents,
``tries``, ``not_before``, ``final``). The latest receipt of an attempt decides whether it is
asked again:

- ``released`` / ``already_closed``: done.
- a final refusal (the guardian answered with a closed code that no retry can change, such as
  ``close_frame_not_applicable`` or ``reservation_missing``): ``final`` true, never asked again.
- anything else (``requested``, ``unavailable``, another refusal): retried after an exponential
  backoff (``not_before``); after ``MAX_TRIES`` answers (``answered``) the receipt is ``final`` and
  the sweep stops. ``unavailable`` is no answer: it backs off and does not count towards
  ``MAX_TRIES``, so a guardian outage of hours or days abandons no frame. A guardian that gave no
  answer for ``UNAVAILABLE_MAX_AGE_SECONDS`` in a row (and at least ``MAX_TRIES`` asks) is taken as
  gone for good (a retired service, a removed profile): that receipt is ``final`` too. The run of
  unanswered asks is dated by ``unavailable_since`` and counted by ``unavailable_asks``, both
  present from its second receipt on; any answer ends the run.

So every attempt is receipted at most ``MAX_TRIES`` times by a guardian that answers, and at most
once per ``BACKOFF_MAX_SECONDS``, for a bounded time, by one that stays unreachable. Due attempts
are asked newest first, at most ``limit`` per sweep and within ``budget_seconds`` of guardian-call
time, so attempts the guardian keeps refusing can never hold the sweep's slots ahead of a newly
settled attempt.

Receipts are written in short batches, never one write transaction per ask and never a write
transaction held across a guardian call: the guardian is asked first, each answer is kept in
memory, and every ``RECEIPT_BATCH`` answers (and the rest at the end of the sweep) are receipted
in one transaction, with a short pause between batches so the first pass over a large settled
history cannot starve the control writers (heartbeats, lease renewals) that share the database.
An answer whose batch could not be written is asked again by the next sweep (the guardian's close
is idempotent), exactly as a failed single receipt was.

Receipts are read incrementally: one query for receipt events after the last cursor seen by this
runner (a rowid range on ``events``), cached in the runner's provider scratch space, instead of a
``json_extract`` scan of the event log per candidate attempt.
"""

from __future__ import annotations

import json
import logging
import time
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Any

from .sqlite_diagnostics import loop_error_label
from .store import canonical_digest

log = logging.getLogger(__name__)

EVENT = "salad.guardian_frame_release_recorded"
# Attempt phases control has closed: proven unclaimed (zero) or settled.
CLOSED_PHASES = ("unclaimed", "settled")
SWEEP_LIMIT = 20
# Wall-clock bound on guardian calls per sweep (each call is itself bounded by the client).
SWEEP_BUDGET_SECONDS = 20.0
# Retry schedule for an outcome that may still change: BASE * 2**(tries-1), capped.
BACKOFF_BASE_SECONDS = 60
BACKOFF_MAX_SECONDS = 3600
MAX_TRIES = 8
# How long a run of unanswered asks may last before the sweep stops asking (7 days: longer than
# any planned guardian outage). Nothing is released by giving up: the frame stays with the
# guardian's own deadline + margin path, as for every other final receipt.
UNAVAILABLE_MAX_AGE_SECONDS = 7 * 86400
# Answers receipted per write transaction, and the pause between two batches of one sweep.
RECEIPT_BATCH = 10
BATCH_PAUSE_SECONDS = 0.1
DONE_OUTCOMES = frozenset({"released", "already_closed"})
# Closed guardian refusal codes that no later ask can change for this frame.
FINAL_REFUSALS = frozenset(
    {
        "close_frame_not_applicable",
        "release_unclaimed_not_applicable",
        "reconcile_not_applicable",
        "reservation_missing",
        "invalid_admin_request",
    }
)
_STATE_KEY = "salad.guardian_frame_release"


def _now(runner: Any) -> datetime:
    clock = getattr(runner, "now", None)
    value = clock() if callable(clock) else datetime.now(UTC)
    return value if value.tzinfo is not None else value.replace(tzinfo=UTC)


def _latest_receipts(runner: Any) -> dict[str, dict[str, Any]]:
    """The latest receipt per attempt, read incrementally after the last cursor seen."""
    state = getattr(runner, "provider_state", None)
    cache = state.get(_STATE_KEY) if isinstance(state, dict) else None
    if cache is None:
        cache = {"cursor": 0, "latest": {}}
        if isinstance(state, dict):
            state[_STATE_KEY] = cache
    for row in runner.rows(
        "SELECT cursor, payload_json FROM events WHERE cursor>? AND event_type=? ORDER BY cursor",
        (cache["cursor"], EVENT),
    ):
        cache["cursor"] = row["cursor"]
        try:
            payload = json.loads(row["payload_json"])
            cache["latest"][payload["attempt_id"]] = payload
        except (ValueError, KeyError, TypeError):
            continue
    return cache["latest"]


def _due(receipt: dict[str, Any] | None, now: datetime) -> bool:
    if receipt is None:
        return True
    if receipt.get("outcome") in DONE_OUTCOMES or receipt.get("final"):
        return False
    not_before = receipt.get("not_before")
    if not not_before:
        return True
    try:
        return now >= datetime.fromisoformat(not_before)
    except (TypeError, ValueError):
        return True


def _unavailable_since(receipt: dict[str, Any] | None) -> str | None:
    """When the run of unanswered asks that ``receipt`` belongs to began, else None.

    The first receipt of a run carries no field of its own: its time is its ``not_before`` less
    the backoff it was given (so a receipt from before this field dates a run as well)."""
    if receipt is None or receipt.get("outcome") != "unavailable":
        return None
    try:
        if receipt.get("unavailable_since") is not None:
            since = datetime.fromisoformat(receipt["unavailable_since"])
        else:
            since = datetime.fromisoformat(receipt["not_before"]) - _backoff(int(receipt["tries"]))
    except (KeyError, TypeError, ValueError):
        return None  # an unreadable receipt starts a new run
    # A time without a zone is read as UTC, as ``_now`` reads the runner's clock.
    return (since if since.tzinfo is not None else since.replace(tzinfo=UTC)).isoformat()


def _unavailable_asks(receipt: dict[str, Any] | None) -> int:
    """The asks in the run of unanswered asks that ``receipt`` belongs to (0 without a run).

    A receipt without the count is the first of its run, or older than the count: read as one
    ask, which can only make the sweep ask a few times more."""
    if _unavailable_since(receipt) is None:
        return 0
    try:
        return max(int(receipt.get("unavailable_asks", 1)), 1)
    except (TypeError, ValueError):
        return 1


PAGE = 200


def _pending(runner: Any, limit: int, now: datetime) -> list[dict[str, Any]]:
    """Closed Salad attempts with a route that are due an ask, newest first.

    Candidates are read in keyset pages of ``PAGE`` rows (newest first) and the scan stops as
    soon as ``limit`` due attempts are found. Receipted-final rows ahead of a new attempt can
    never starve it, but they are not free: each is skipped only after it is read, so a sweep
    that finds fewer than ``limit`` due attempts pages through every closed attempt (one query
    per ``PAGE`` rows). The receipt lookup is cached in ``runner.provider_state`` and read
    incrementally; when that is not a dict nothing is kept, and every sweep rereads all
    receipts from the start."""
    marks = ",".join("?" for _ in CLOSED_PHASES)
    latest = _latest_receipts(runner)
    due: list[dict[str, Any]] = []
    after = ("\U0010ffff", "\U0010ffff")
    while len(due) < limit:
        page = runner.rows(
            f"""SELECT sa.attempt_id, sa.phase, sa.route_id, sa.proposal_digest,
            sa.updated_at, a.campaign_id, a.settled_cents
            FROM campaign_salad_attempts sa JOIN campaign_stage_attempts a ON a.id = sa.attempt_id
            WHERE sa.phase IN ({marks}) AND sa.route_id IS NOT NULL
            AND sa.proposal_digest IS NOT NULL AND (sa.updated_at, sa.attempt_id) < (?, ?)
            ORDER BY sa.updated_at DESC, sa.attempt_id DESC LIMIT ?""",  # noqa: S608 - fixed names
            (*CLOSED_PHASES, after[0], after[1], PAGE),
        )
        for row in page:
            receipt = latest.get(row["attempt_id"])
            if _due(receipt, now):
                row["tries"] = int((receipt or {}).get("tries") or (1 if receipt else 0))
                # A receipt from before ``answered`` counts every ask, as it did then.
                row["answered"] = int((receipt or {}).get("answered", row["tries"]))
                row["unavailable_since"] = _unavailable_since(receipt)
                row["unavailable_asks"] = _unavailable_asks(receipt)
                due.append(row)
                if len(due) >= limit:
                    return due
        if len(page) < PAGE:
            break
        after = (page[-1]["updated_at"], page[-1]["attempt_id"])
    return due


def release_settled_frames(
    runner: Any,
    reader: Any,
    limit: int = SWEEP_LIMIT,
    *,
    budget_seconds: float = SWEEP_BUDGET_SECONDS,
    monotonic: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], None] = time.sleep,
) -> int:
    """Ask the guardian to close each due frame; returns how many receipts were written.

    ``reader`` is the guardian reader (``read`` and ``release``); without one nothing is asked
    and nothing is receipted. Stops after ``limit`` attempts or once ``budget_seconds`` of
    ``monotonic`` time has been spent. Never raises out of a guardian call: a failed ask is
    receipted and retried after its backoff."""
    from .campaign_runner import _LeaseLost

    release = getattr(reader, "release", None)
    if reader is None or release is None:
        return 0
    started = monotonic()
    now = _now(runner)
    written = 0
    batch: list[tuple[dict[str, Any], str, bool, dict[str, Any]]] = []
    flushed = 0

    def flush() -> None:
        nonlocal written, flushed
        if not batch:
            return
        if flushed:
            sleep(BATCH_PAUSE_SECONDS)  # yield to other control writers between batches
        flushed += 1
        entries = list(batch)
        batch.clear()
        try:
            written += _receipt_batch(runner, entries, now)
        except _LeaseLost:
            raise
        except Exception as error:  # noqa: BLE001 - unreceipted: asked again next sweep
            log.error("guardian frame release receipt failed: %s", loop_error_label(error))

    for row in _pending(runner, limit, now):
        if monotonic() - started >= budget_seconds:
            break
        reservation = canonical_digest([row["route_id"], row["proposal_digest"]])
        unclaimed = row["phase"] == "unclaimed"
        try:
            record = reader.read(reservation)
            if record is not None and record["verdict"] != "open":
                result = {"outcome": "already_closed", "code": None}
            else:
                result = release(
                    reservation,
                    "unclaimed" if unclaimed else "close",
                    "reconcile_unclaimed",
                )
        except _LeaseLost:
            raise
        except Exception as error:  # noqa: BLE001 - a failed ask is retried after its backoff
            log.error("guardian frame release ask failed: %s", loop_error_label(error))
            result = {"outcome": "unavailable", "code": None}
        batch.append((row, reservation, unclaimed, result))
        if len(batch) >= RECEIPT_BATCH:
            flush()
    flush()
    return written


def _backoff(tries: int) -> timedelta:
    delay = BACKOFF_BASE_SECONDS * 2 ** min(tries - 1, MAX_TRIES)
    return timedelta(seconds=min(delay, BACKOFF_MAX_SECONDS))


def _given_up(asks: int, since: str | None, now: datetime) -> bool:
    """True once a run of ``asks`` unanswered asks begun at ``since`` is past its age bound. The
    asks of this run are counted too, so a control plane that was itself down for a week does not
    give up at once."""
    return (
        since is not None
        and asks >= MAX_TRIES
        and (now - datetime.fromisoformat(since)).total_seconds() >= UNAVAILABLE_MAX_AGE_SECONDS
    )


def _schedule(
    tries: int,
    answered: int,
    result: dict[str, Any],
    now: datetime,
    since: str | None = None,
    asks: int = 0,
) -> tuple[bool, str | None]:
    """(final, not_before) for an ask made ``tries`` times and answered ``answered`` times;
    ``since`` is when the current run of unanswered asks began and ``asks`` counts that run."""
    if result["outcome"] in DONE_OUTCOMES:
        return False, None
    if result["outcome"] == "refused" and result.get("code") in FINAL_REFUSALS:
        return True, None
    if result["outcome"] == "unavailable":
        if _given_up(asks, since, now):
            return True, None
    elif answered >= MAX_TRIES:
        return True, None
    return False, (now + _backoff(tries)).isoformat()


def _payload(row, reservation, unclaimed, result, now) -> dict[str, Any]:
    tries = row["tries"] + 1
    answered = row["answered"] + (result["outcome"] != "unavailable")
    since = row["unavailable_since"] if result["outcome"] == "unavailable" else None
    asks = row["unavailable_asks"] + 1
    final, not_before = _schedule(tries, answered, result, now, since, asks)
    payload = {
        "attempt_id": row["attempt_id"],
        "frame_id": reservation,
        "route_id": row["route_id"],
        "reason": "reconcile_unclaimed" if unclaimed else "attempt_settled",
        "request": "unclaimed" if unclaimed else "close",
        "outcome": result["outcome"],
        "code": result["code"],
        "tries": tries,
        "answered": answered,
        "not_before": not_before,
        "final": final,
        "settlement_cents": int(row["settled_cents"] or 0),
        "operational_only": True,
    }
    if since is not None:
        payload["unavailable_since"] = since
        payload["unavailable_asks"] = asks
    return payload


def _receipt_batch(runner, entries, now) -> int:
    """Receipt every answer of ``entries`` in ONE short transaction (all or none); returns how
    many were written. Nothing is asked of the guardian while the transaction is open."""
    payloads = [(row, _payload(row, *rest, now)) for row, *rest in entries]
    with runner.connection() as connection:
        hold = getattr(runner, "_hold_lease", None)
        if callable(hold):
            hold(connection)
        campaigns: dict[str, dict[str, Any] | None] = {}
        count = 0
        for row, payload in payloads:
            campaign_id = row["campaign_id"]
            if campaign_id not in campaigns:
                found = connection.execute(
                    "SELECT * FROM campaigns WHERE id=?", (campaign_id,)
                ).fetchone()
                campaigns[campaign_id] = None if found is None else dict(found)
            if campaigns[campaign_id] is None:
                continue  # no campaign to attribute it to: unreceipted, asked again
            runner.store.record_runner_event(connection, campaigns[campaign_id], EVENT, payload)
            count += 1
    return count

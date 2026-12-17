"""The single campaign settlement routine.

This module is the only code that moves campaign attempt money: it settles an attempt's
hold (``settle_attempt``), attaches a late charge to an existing settlement
(``apply_late_charge``) and relabels a provisional settlement once its charge is known
(``confirm_settlement``). No other module writes ``settled_cents``, ``held_cents`` or
``settlement_basis`` on ``campaigns`` or ``campaign_stage_attempts``; the one exception is
the hold reservation in ``CampaignRunner._reserve_hold``, which adds a new attempt's hold
before any settlement exists. ``tests/test_campaign_settlement.py`` enforces this.

ADR 0041 ("Execution frames") stage 3: ``settle_frame`` is the single settlement path for
a framed attempt. It wraps ``settle_attempt``'s idempotency (a second call with the same
request digest returns the stored settlement and writes nothing, a different digest raises
``Conflict``, and the compare and swap on ``settled_cents IS NULL`` stays as a second
guard), records the frame settlement, releases the experiment hold for a zero ``final``
basis with evidence (ADR 0041 Q3) and closes the frame with its receipt. The
``provider_absent_zero`` basis is accepted only there, and only with absence evidence or
for a frame cancelled before any create intent. ``settle_attempt`` stays for unframed
callers. Late charges never reopen a settlement.

Evidence-based Salad settlement (schema 97) extends the single-writer rule, it does not
break it. ``record_evidence`` stores an evidence bound beside a settlement and moves no money.
``release_to_trueup`` is the only code that lowers a settled amount: after an accepted
true-up it lowers a provisional bounded-hold settlement from its hold to the allocated
amount, by compare and swap, never below the attempt's evidence bound, and lowers the
campaign's ``settled_cents`` by exactly the same difference without touching its
``updated_at`` (the monthly cap reads it). ``apply_trueup_excess`` adds a billed excess with
the effect of a late charge, basis unchanged. None of the three is called while the
settlement policy is off, so with the policy off no ledger column differs from before.

Every function runs in the caller's transaction and never commits. Provider bookkeeping
that must commit with a settlement is passed as ``on_settled``.
"""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation
from typing import Any, get_args

from . import execution_frames as frames
from . import salad_trueup_schema as trueup_schema
from .campaign_models import TERMINAL_CAMPAIGN
from .campaign_providers import SettlementBasis
from .experiment_budgets import RELEASE_BASES, release_hold
from .store import Conflict, NotFound, canonical_digest

# The closed core enum: a provider cannot invent a basis, and nothing unknown is stored.
BASES = frozenset(get_args(SettlementBasis))
# Bases that prove nothing was spent: they can only settle zero.
ZERO_ONLY_BASES = frozenset({"local_zero", "unclaimed_zero", "provider_absent_zero"})
# Only a provisional bounded hold is non-final; every other basis is a final amount.
NON_FINAL_BASES = frozenset({"guardian_bounded_hold"})
# Proven absence: settled only through settle_frame, with its evidence (ADR 0041 Q2).
ABSENCE_BASIS = "provider_absent_zero"
# Bases that rest on a provider or guardian estimate, not on proof of zero or a human's
# recorded charge. On an ambiguous billable frame they need the guardian verdict (ADR 0041).
VERDICT_BASES = frozenset({"guardian_bounded_hold", "provider_billed"})
# Frame states whose provider outcome is not a clean, verified terminal.
UNVERIFIED_STATES = frozenset({"lost", "failed"})


class SettlementRefused(ValueError):
    """The settlement itself is invalid (unknown basis, or a nonzero amount on a zero basis)."""


class VerdictRequired(SettlementRefused):
    """An ambiguous billable frame has no guardian verdict read: nothing settles, the frame
    stays open with its exposure held."""


def validate_amount(basis: str, cents: int) -> None:
    """The closed basis enum and the zero-only rule, checked before anything is read."""
    if basis not in BASES:
        raise SettlementRefused("unknown settlement basis")
    if basis in ZERO_ONLY_BASES and cents != 0:
        raise SettlementRefused(f"{basis} cannot settle {cents}")


def _attempt(connection: sqlite3.Connection, attempt_id: str) -> sqlite3.Row:
    row = connection.execute(
        """SELECT campaign_id, hold_cents, settled_cents, settlement_basis,
        settlement_request_digest FROM campaign_stage_attempts WHERE id=?""",
        (attempt_id,),
    ).fetchone()
    if row is None:
        raise NotFound(f"campaign attempt {attempt_id} not found")
    return row


def _stored(attempt_id: str, row: sqlite3.Row, *, replayed: bool) -> dict[str, Any]:
    return {
        "attempt_id": attempt_id,
        "settled_cents": row["settled_cents"],
        "settlement_basis": row["settlement_basis"],
        "request_digest": row["settlement_request_digest"],
        "replayed": replayed,
    }


def settle_attempt(
    connection: sqlite3.Connection,
    attempt_id: str,
    *,
    cents: int,
    basis: str,
    request_digest: str,
    now: str,
    on_settled: Callable[[sqlite3.Connection, str, int, str], None] | None = None,
) -> dict[str, Any]:
    """Move one attempt's hold to settled, exactly once, in the caller's transaction."""
    if basis == ABSENCE_BASIS:
        raise SettlementRefused(f"{ABSENCE_BASIS} settles only through settle_frame")
    return _settle_attempt(
        connection,
        attempt_id,
        cents=cents,
        basis=basis,
        request_digest=request_digest,
        now=now,
        on_settled=on_settled,
    )


def _settle_attempt(
    connection: sqlite3.Connection,
    attempt_id: str,
    *,
    cents: int,
    basis: str,
    request_digest: str,
    now: str,
    on_settled: Callable[[sqlite3.Connection, str, int, str], None] | None = None,
) -> dict[str, Any]:
    validate_amount(basis, cents)
    attempt = _attempt(connection, attempt_id)
    if attempt["settled_cents"] is not None:
        stored = attempt["settlement_request_digest"]
        same = (
            stored == request_digest
            if stored is not None
            # A settlement written before the digest was stored: compare what was recorded.
            else attempt["settlement_basis"] == basis
        )
        if not same:
            raise Conflict("attempt is already settled by a different request")
        return _stored(attempt_id, attempt, replayed=True)
    claimed = connection.execute(
        """UPDATE campaign_stage_attempts SET settled_cents=?, settlement_basis=?,
        settlement_request_digest=?, revision=revision+1, updated_at=?
        WHERE id=? AND settled_cents IS NULL""",
        (cents, basis, request_digest, now, attempt_id),
    )
    if not claimed.rowcount:  # lost a race inside the transaction: the other writer's wins
        raise Conflict("attempt was settled concurrently")
    connection.execute(
        """UPDATE campaigns SET held_cents=held_cents-?, settled_cents=settled_cents+?
        WHERE id=?""",
        (attempt["hold_cents"], cents, attempt["campaign_id"]),
    )
    if on_settled is not None:
        on_settled(connection, attempt_id, cents, now)
    return _stored(attempt_id, _attempt(connection, attempt_id), replayed=False)


# Bases a late charge relabels ``human_charge``: the provisional hold, and every zero-only
# basis (a charge contradicts its proof of zero). Sorted for a stable statement.
_LATE_CHARGE_RELABEL = tuple(sorted(NON_FINAL_BASES | ZERO_ONLY_BASES))


def apply_late_charge(
    connection: sqlite3.Connection,
    attempt_id: str,
    *,
    delta_cents: int,
    charged_total: int,
    now: str,
) -> None:
    """Add a charge beyond the settled amount to an existing settlement.

    The settlement is never reopened: its request digest and the hold already moved stay as
    they are, and a provisional bounded-hold basis becomes ``human_charge``. A charge is never
    refused for its basis (real money must always be recordable): a zero-only basis
    (``ZERO_ONLY_BASES``) is relabelled ``human_charge`` in the same write, so an attempt
    that carried a charge is never again read as proven zero (ADR 0044 amendment)."""
    if delta_cents <= 0 or charged_total < delta_cents:
        raise SettlementRefused("a late charge must be positive and within the charged total")
    attempt = _attempt(connection, attempt_id)
    if attempt["settled_cents"] is None:
        raise Conflict("a late charge needs a settled attempt")
    relabel = ",".join("?" * len(_LATE_CHARGE_RELABEL))
    connection.execute(
        f"""UPDATE campaign_stage_attempts SET settled_cents=settled_cents+?,
        settlement_basis=CASE WHEN settlement_basis IN ({relabel})
        THEN 'human_charge' ELSE settlement_basis END,
        revision=revision+1, updated_at=? WHERE id=?""",
        (delta_cents, *_LATE_CHARGE_RELABEL, now, attempt_id),
    )
    connection.execute(
        "UPDATE campaigns SET settled_cents=settled_cents+? WHERE id=?",
        (delta_cents, attempt["campaign_id"]),
    )


def confirm_settlement(
    connection: sqlite3.Connection, attempt_id: str, *, charged_total: int, now: str
) -> bool:
    """Relabel a provisional bounded-hold settlement as a human charge (amount unchanged).

    Returns whether a label changed. Any other basis is left alone."""
    if charged_total < 0:
        raise SettlementRefused("charged total cannot be negative")
    return bool(
        connection.execute(
            """UPDATE campaign_stage_attempts SET settlement_basis='human_charge',
            revision=revision+1, updated_at=?
            WHERE id=? AND settled_cents IS NOT NULL
            AND settlement_basis='guardian_bounded_hold'""",
            (now, attempt_id),
        ).rowcount
    )


# -- evidence-based Salad settlement and true-up (schema 97) ------------------------------

# The only basis a true-up may lower: a provisional settlement at exactly its hold.
TRUEUP_BASIS = "guardian_bounded_hold"
# (connection, campaign_id, event_type, payload): the caller's event writer, run inside the
# same transaction so the ledger change and its event commit together.
TrueupEmit = Callable[[sqlite3.Connection, str, str, dict[str, Any]], None]


class TrueupRefused(SettlementRefused):
    """A true-up write is invalid or its compare and swap lost. Nothing of the call is kept."""


def _cents(value: Any, what: str) -> int:
    """An exact integer number of cents. A float or a bool is refused, never rounded."""
    if isinstance(value, bool) or not isinstance(value, int):
        raise TrueupRefused(f"{what} must be an integer number of cents")
    return value


def _decimal_text(value: Any, what: str) -> str | None:
    """Decimal evidence (an estimate or a rate) as text; a float is refused."""
    if value is None:
        return None
    if isinstance(value, (bool, float)):
        raise TrueupRefused(f"{what} must be a Decimal or decimal text, never a float")
    try:
        number = Decimal(str(value))
    except InvalidOperation as error:
        raise TrueupRefused(f"{what} is not a decimal number") from error
    if not number.is_finite() or number < 0:
        raise TrueupRefused(f"{what} must be finite and not negative")
    return format(number, "f")


def _evidence_row(connection: sqlite3.Connection, attempt_id: str) -> sqlite3.Row | None:
    return connection.execute(
        f"SELECT * FROM {trueup_schema.EVIDENCE_TABLE} WHERE attempt_id=?", (attempt_id,)
    ).fetchone()


def _stored_evidence(row: sqlite3.Row, *, replayed: bool) -> dict[str, Any]:
    return {
        "attempt_id": row["attempt_id"],
        "hold_cents": row["hold_cents"],
        "bound_cents": row["bound_cents"],
        "refusal_code": row["refusal_code"],
        "evidence_digest": row["evidence_digest"],
        "replayed": replayed,
    }


def record_evidence(
    connection: sqlite3.Connection,
    attempt_id: str,
    *,
    bound_cents: int | None,
    refusal_code: str | None,
    estimate_cents: Decimal | str | None,
    rate_usd: Decimal | str | None,
    uplift_percent: int,
    tail_seconds: int,
    stop_observed_at: str | None,
    billing_scope: str | None,
    evidence_digest: str,
    now: str,
) -> dict[str, Any]:
    """Store one attempt's evidence bound, or the closed code saying why it has none.

    Moves no money: the settlement beside it is unchanged. Exactly one of ``bound_cents``
    and ``refusal_code`` is given. A bound is accepted only for an attempt already settled
    as a bounded hold at exactly its hold, and only within ``1..hold``. The row is written
    once: the same digest again returns the stored row and writes nothing, a different one
    raises ``Conflict``."""
    if (bound_cents is None) == (refusal_code is None):
        raise TrueupRefused("evidence needs either a bound or a refusal code, not both")
    attempt = _attempt(connection, attempt_id)
    stored = _evidence_row(connection, attempt_id)
    if stored is not None:
        if stored["evidence_digest"] != evidence_digest:
            raise Conflict("attempt already has different settlement evidence")
        return _stored_evidence(stored, replayed=True)
    hold = int(attempt["hold_cents"])
    if bound_cents is not None:
        bound = _cents(bound_cents, "evidence bound")
        if attempt["settlement_basis"] != TRUEUP_BASIS or attempt["settled_cents"] != hold:
            raise TrueupRefused("an evidence bound needs a bounded-hold settlement at the hold")
        if hold < 1 or not 1 <= bound <= hold:
            raise TrueupRefused("an evidence bound must be between 1 and the hold")
    campaign = connection.execute(
        "SELECT org_id FROM campaigns WHERE id=?", (attempt["campaign_id"],)
    ).fetchone()
    if campaign is None:
        raise NotFound(f"campaign of attempt {attempt_id} not found")
    connection.execute(
        f"""INSERT INTO {trueup_schema.EVIDENCE_TABLE} (attempt_id, org_id, hold_cents,
        bound_cents, refusal_code, estimate_cents, rate_usd, uplift_percent, tail_seconds,
        stop_observed_at, billing_scope, evidence_digest, created_at)
        VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)""",
        (
            attempt_id,
            campaign["org_id"],
            hold,
            bound_cents,
            refusal_code,
            _decimal_text(estimate_cents, "estimate"),
            _decimal_text(rate_usd, "rate"),
            _cents(uplift_percent, "uplift percent"),
            _cents(tail_seconds, "tail seconds"),
            stop_observed_at,
            billing_scope,
            evidence_digest,
            now,
        ),
    )
    return _stored_evidence(_evidence_row(connection, attempt_id), replayed=False)


def compute_charge_entries(connection: sqlite3.Connection, attempt_id: str) -> int:
    """How many compute charge entries are recorded for the attempt's admitted attempt."""
    return int(
        connection.execute(
            """SELECT COUNT(*) FROM campaign_stage_attempts a
            JOIN campaign_stages st ON st.campaign_id = a.campaign_id
              AND st.stage_key = a.stage_key
            JOIN experiment_budget_entries e ON e.experiment_id = st.experiment_id
              AND e.admitted_attempt_id = a.admitted_attempt_id AND e.category='compute'
            WHERE a.id=?""",
            (attempt_id,),
        ).fetchone()[0]
    )


# A campaign that failed only by a metrics miss can be moved back to running by an owner
# re-measure, which records this event. No other path leaves a finished status.
_REMEASURE_EVENT = "campaign.remeasure_requested"
_REMEASURABLE_STOP = "stage_failed:%:metrics_incomplete%"


def campaign_reopenable(connection: sqlite3.Connection, campaign_id: str) -> bool:
    """Whether the campaign was ever reopened by a re-measure, or still can be.

    A release relies on a finished campaign staying finished (its own cap then needs no
    room back). Reopened once, or failed by the one cause a re-measure accepts, it is not
    released; an unreadable campaign counts as reopenable."""
    campaign = connection.execute(
        "SELECT org_id, project_id, status, stop_reason FROM campaigns WHERE id=?",
        (campaign_id,),
    ).fetchone()
    if campaign is None:
        return True
    still = connection.execute(
        "SELECT ? = 'failed' AND COALESCE(?, '') LIKE ?",
        (campaign["status"], campaign["stop_reason"], _REMEASURABLE_STOP),
    ).fetchone()[0]
    if still:
        return True
    return (
        connection.execute(
            """SELECT 1 FROM events WHERE event_type=? AND org_id=? AND project_id=?
            AND json_extract(payload_json, '$.campaign_id')=? LIMIT 1""",
            (_REMEASURE_EVENT, campaign["org_id"], campaign["project_id"], campaign_id),
        ).fetchone()
        is not None
    )


def _bump_salad_revision(connection: sqlite3.Connection, attempt_id: str, now: str) -> None:
    """Every true-up write of an attempt's counted amount moves its Salad row revision, the
    one the late-charge pass swaps on (an attempt with no Salad row has no such pass)."""
    connection.execute(
        "UPDATE campaign_salad_attempts SET revision=revision+1, updated_at=? WHERE attempt_id=?",
        (now, attempt_id),
    )


def _release_one(
    connection: sqlite3.Connection,
    period: Mapping[str, Any],
    attempt_id: str,
    released_to: int,
    now: str,
) -> dict[str, Any]:
    """Checks and writes for one attempt of a release. Raises on any doubt."""
    attempt = connection.execute(
        """SELECT a.campaign_id, a.hold_cents, a.settled_cents, a.settlement_basis,
        c.org_id, c.status, c.settled_cents AS campaign_settled
        FROM campaign_stage_attempts a JOIN campaigns c ON c.id = a.campaign_id
        WHERE a.id=?""",
        (attempt_id,),
    ).fetchone()
    # Tenant check at data access: another organization's attempt reads as absent.
    if attempt is None or attempt["org_id"] != period["org_id"]:
        raise NotFound(f"campaign attempt {attempt_id} not found")
    hold = int(attempt["hold_cents"])
    if attempt["settlement_basis"] != TRUEUP_BASIS or attempt["settled_cents"] != hold:
        raise TrueupRefused(f"{attempt_id} is no longer a bounded-hold settlement at its hold")
    if attempt["status"] not in TERMINAL_CAMPAIGN:
        raise TrueupRefused(f"{attempt_id} belongs to a campaign that is not finished")
    if campaign_reopenable(connection, attempt["campaign_id"]):
        raise TrueupRefused(f"{attempt_id} belongs to a campaign a re-measure reopened or can")
    evidence = _evidence_row(connection, attempt_id)
    if evidence is None or evidence["refusal_code"] is not None or evidence["bound_cents"] is None:
        raise TrueupRefused(f"{attempt_id} has no evidence bound")
    if evidence["billing_scope"] != period["billing_scope"] or evidence["hold_cents"] != hold:
        raise TrueupRefused(f"{attempt_id} evidence does not match the period or the hold")
    bound = int(evidence["bound_cents"])
    if hold < 1 or not bound <= released_to <= hold:
        raise TrueupRefused(f"{attempt_id} release must stay between its bound and its hold")
    charge = connection.execute(
        """SELECT charged_cents, settlement_confirmed_at FROM campaign_salad_attempts
        WHERE attempt_id=?""",
        (attempt_id,),
    ).fetchone()
    if charge is None or charge[0] is not None or charge[1] is not None:
        raise TrueupRefused(f"{attempt_id} has absorbed a human charge or has no Salad record")
    # A recorded compute charge the late-charge pass has not absorbed yet is still a human
    # charge: the attempt is never lowered under it, whatever the Salad row says.
    if compute_charge_entries(connection, attempt_id):
        raise TrueupRefused(f"{attempt_id} has a recorded compute charge")
    lowered = hold - released_to
    if lowered:
        # The late-charge pass reads outside its write transaction and guards on this
        # revision, so a pass that read the attempt before it was lowered loses its write
        # and reads again. (Released at the hold, the attempt counts what that pass read.)
        _bump_salad_revision(connection, attempt_id, now)
        swapped = connection.execute(
            """UPDATE campaign_stage_attempts SET settled_cents=?, revision=revision+1,
            updated_at=? WHERE id=? AND settled_cents=? AND settled_cents=hold_cents
            AND settlement_basis='guardian_bounded_hold'""",
            (released_to, now, attempt_id, hold),
        ).rowcount
        if swapped != 1:
            raise Conflict(f"{attempt_id} settlement changed during the release")
        # The campaign total drops by exactly the same difference. ``updated_at`` is left
        # alone on purpose: the monthly cap window reads it.
        moved = connection.execute(
            """UPDATE campaigns SET settled_cents=settled_cents-?
            WHERE id=? AND settled_cents>=?""",
            (lowered, attempt["campaign_id"], lowered),
        ).rowcount
        if moved != 1:
            raise Conflict(f"campaign of {attempt_id} holds less than the release would free")
    connection.execute(
        f"""INSERT INTO {trueup_schema.RELEASES_TABLE} (attempt_id, period_id, hold_cents,
        bound_cents, released_to_cents, created_at) VALUES (?,?,?,?,?,?)""",
        (attempt_id, period["period_id"], hold, bound, released_to, now),
    )
    return {
        "attempt_id": attempt_id,
        "campaign_id": attempt["campaign_id"],
        "hold_cents": hold,
        "bound_cents": bound,
        "released_to_cents": released_to,
        "lowered_cents": lowered,
    }


def release_to_trueup(
    connection: sqlite3.Connection,
    period: Mapping[str, Any],
    allocations: Sequence[Mapping[str, Any]],
    now: str,
    *,
    emit: TrueupEmit | None = None,
) -> dict[str, Any]:
    """Record one accepted period and lower its released attempts, all or nothing.

    ``period`` carries the ``salad_trueup_periods`` columns (outcome ``released`` or
    ``released_mismatch``); each allocation is ``{"attempt_id", "released_to_cents"}``. The
    caller has already checked the policy mode, the principal, the period and the release
    set; this function re-checks what the ledger itself can prove and refuses on any doubt:

    - an owner enablement is recorded and the mismatch latch is clear;
    - every attempt belongs to the period's organization and a finished campaign, is still
      ``guardian_bounded_hold`` at exactly its hold, has an evidence bound of the period's
      billing scope, has absorbed no human charge and was not released before;
    - ``bound <= released_to <= hold`` for every attempt, and the released attempts together
      still count at least ``min(sum of holds, target_cents)``.

    The whole call runs inside a savepoint: any failure undoes the period row and every
    attempt already written, then re-raises. ``released_mismatch`` sets the latch in the
    same transaction. Never commits."""
    if not connection.in_transaction:
        raise TrueupRefused("a true-up release needs the caller's open transaction")
    if period["outcome"] not in trueup_schema.RELEASE_OUTCOMES:
        raise TrueupRefused("a release period must be released or released_mismatch")
    gross = _cents(period["gross_usage_cents"], "gross usage")
    target = _cents(period["target_cents"], "target")
    if gross < 0 or target < gross:
        raise TrueupRefused("the target cannot be below the billed total")
    wanted: dict[str, int] = {}
    for entry in allocations:
        attempt_id = entry["attempt_id"]
        if attempt_id in wanted:
            raise TrueupRefused(f"{attempt_id} is allocated twice")
        wanted[attempt_id] = _cents(entry["released_to_cents"], "released amount")
    state = trueup_schema.read_state(connection)
    if not trueup_schema.release_enabled(state):
        raise TrueupRefused("no owner enablement is recorded for true-up release")
    if trueup_schema.latched(state):
        raise TrueupRefused("the true-up mismatch latch is set")
    connection.execute("SAVEPOINT salad_trueup_release")
    try:
        trueup_schema.insert_period(connection, period, now)
        released = [
            # Sorted: the write order, and so the event order, never depends on the caller.
            _release_one(connection, period, attempt_id, wanted[attempt_id], now)
            for attempt_id in sorted(wanted)
        ]
        holds = sum(entry["hold_cents"] for entry in released)
        counted = sum(entry["released_to_cents"] for entry in released)
        if counted < min(holds, target):
            raise TrueupRefused("the release would count less than the billed target")
        if period["outcome"] == "released_mismatch":
            trueup_schema.set_latch(
                connection, reason="billed_above_bounds", period_id=period["period_id"]
            )
        if emit is not None:
            for entry in released:
                emit(
                    connection,
                    entry["campaign_id"],
                    "campaign.settlement_trueup",
                    {
                        "attempt_id": entry["attempt_id"],
                        "period_id": period["period_id"],
                        "hold_cents": entry["hold_cents"],
                        "bound_cents": entry["bound_cents"],
                        "released_to_cents": entry["released_to_cents"],
                    },
                )
    except BaseException:
        connection.execute("ROLLBACK TO SAVEPOINT salad_trueup_release")
        connection.execute("RELEASE SAVEPOINT salad_trueup_release")
        raise
    connection.execute("RELEASE SAVEPOINT salad_trueup_release")
    return {
        "period_id": period["period_id"],
        "outcome": period["outcome"],
        "target_cents": target,
        "hold_cents": holds,
        "counted_cents": counted,
        "freed_cents": holds - counted,
        "released": released,
    }


def apply_trueup_excess(
    connection: sqlite3.Connection,
    attempt_id: str,
    delta_cents: int,
    now: str,
    *,
    emit: TrueupEmit | None = None,
) -> dict[str, Any]:
    """Add a billed excess to a settled attempt: the effect of a late charge, basis unchanged.

    The attempt, its campaign and the project's spend limit ledger all rise by
    ``delta_cents``; the settlement is not reopened and the campaign's ``updated_at`` is not
    touched. It can only add. A zero-only
    basis is refused (it is proof that nothing was spent), as is an unsettled attempt. The
    caller writes the period row and applies the ``campaign.late_overrun`` rule."""
    delta = _cents(delta_cents, "excess")
    if delta <= 0:
        raise TrueupRefused("a true-up excess must be positive")
    attempt = _attempt(connection, attempt_id)
    if attempt["settled_cents"] is None:
        raise Conflict("a true-up excess needs a settled attempt")
    if attempt["settlement_basis"] in ZERO_ONLY_BASES:
        raise TrueupRefused(f"{attempt['settlement_basis']} cannot carry a true-up excess")
    added = connection.execute(
        """UPDATE campaign_stage_attempts SET settled_cents=settled_cents+?,
        revision=revision+1, updated_at=? WHERE id=? AND settled_cents IS NOT NULL""",
        (delta, now, attempt_id),
    ).rowcount
    if added != 1:
        raise Conflict("attempt changed during the true-up excess")
    connection.execute(
        "UPDATE campaigns SET settled_cents=settled_cents+? WHERE id=?",
        (delta, attempt["campaign_id"]),
    )
    # The project's spend limit ledger counts a Salad attempt at its grant settlement (the
    # hold), so a bill above the holds is added there too; a project with no limit row has
    # no such ledger. The experiment budget is not written: it counts the reservation's
    # hold and the charges a person recorded, and a true-up total is not such a charge.
    connection.execute(
        """UPDATE execution_project_limits SET settled_cents=settled_cents+?, updated_at=?
        WHERE project_id=(SELECT project_id FROM campaigns WHERE id=?)""",
        (delta, now, attempt["campaign_id"]),
    )
    _bump_salad_revision(connection, attempt_id, now)
    settled = _attempt(connection, attempt_id)["settled_cents"]
    if emit is not None:
        emit(
            connection,
            attempt["campaign_id"],
            "campaign.trueup_excess",
            {"attempt_id": attempt_id, "delta_cents": delta, "settled_cents": settled},
        )
    return {
        "attempt_id": attempt_id,
        "campaign_id": attempt["campaign_id"],
        "delta_cents": delta,
        "settled_cents": settled,
        "settlement_basis": attempt["settlement_basis"],
    }


@dataclass(frozen=True)
class FrameSettlement:
    """One settlement request for a frame (ADR 0041 section 3).

    ``absence_evidence_digest`` is the digest of the absence reads (an exact-name miss and a
    complete list) that ``provider_absent_zero`` needs unless the frame was cancelled before
    any create intent. ``evidence`` lands on the receipt."""

    tenant: frames.Tenant
    cents: int
    basis: str
    request_digest: str
    now: str
    actor: frames.Actor
    final: bool | None = None  # None: derived from the basis
    absence_evidence_digest: str | None = None
    verdict_digest: str | None = None
    estimate_cents: int | None = None
    evidence: Mapping[str, Any] = field(default_factory=dict)
    on_settled: Callable[[sqlite3.Connection, str, int, str], None] | None = None


def _final(settlement: FrameSettlement) -> bool:
    derived = settlement.basis not in NON_FINAL_BASES
    if settlement.final is not None and settlement.final != derived:
        raise SettlementRefused(f"{settlement.basis} cannot settle with final={settlement.final}")
    return derived


def _unverified(frame: Mapping[str, Any]) -> bool:
    """A billable frame whose provider outcome is not a clean verified terminal."""
    if int(frame["hold_cents"]) < 1 or frame["state"] == "settling":
        return False
    return (
        frame["state"] in UNVERIFIED_STATES or frame["ambiguous_reason"] in frames.OUTCOME_AMBIGUITY
    )


def _stored_frame(frame: Mapping[str, Any], row: sqlite3.Row, *, replayed: bool) -> dict:
    return {
        "frame_id": frame["frame_id"],
        "settlement_id": row["settlement_id"],
        "attempt_id": row["campaign_attempt_id"],
        "settled_cents": row["cents"],
        "settlement_basis": row["basis"],
        "final": bool(row["final"]),
        "request_digest": row["request_digest"],
        "receipt_digest": row["receipt_digest"],
        "replayed": replayed,
    }


def settle_frame(
    connection: sqlite3.Connection, frame_id: str, settlement: FrameSettlement
) -> dict[str, Any]:
    """Settle and close one frame, exactly once, in the caller's transaction.

    The frame must be terminal (or already ``settling``). A second call with the same
    request digest returns the stored settlement and writes nothing; a different digest
    raises ``Conflict``. The caller holds the runner lease."""
    frame = frames.get_frame(connection, frame_id, settlement.tenant)
    stored = connection.execute(
        "SELECT * FROM execution_frame_settlements WHERE frame_id=?", (frame_id,)
    ).fetchone()
    if stored is not None:
        if stored["request_digest"] != settlement.request_digest:
            raise Conflict("frame is already settled by a different request")
        return _stored_frame(frame, stored, replayed=True)
    if frame["state"] not in frames.TERMINAL_STATES and frame["state"] != "settling":
        raise frames.FrameRefused(f"a {frame['state']} frame cannot settle")
    basis, cents = settlement.basis, settlement.cents
    validate_amount(basis, cents)
    final = _final(settlement)
    if basis == ABSENCE_BASIS:
        cancelled_unsent = frame["outcome"] == "cancelled" and frame["create_intent_id"] is None
        if not settlement.absence_evidence_digest and not cancelled_unsent:
            raise SettlementRefused(
                f"{ABSENCE_BASIS} needs absence reads or a cancel before any create intent"
            )
    verdict_digest = settlement.verdict_digest or frame["guardian_verdict_digest"]
    if basis in VERDICT_BASES and _unverified(frame):
        if not verdict_digest:
            raise VerdictRequired(
                f"{basis} on a {frame['state']} billable frame needs a guardian verdict read"
            )
        if cents > int(frame["hold_cents"]):
            raise SettlementRefused(f"{basis} cannot settle above the hold")
    if frame["state"] != "settling":
        frame = frames.transition(
            connection,
            frame_id,
            settlement.tenant,
            to_state="settling",
            expected_revision=frame["revision"],
            trigger="settle",
            actor=settlement.actor,
            now=settlement.now,
            evidence_digest=verdict_digest,
            fields={"guardian_verdict_digest": verdict_digest},
        )
    attempt_id = frame["campaign_attempt_id"]
    if attempt_id is not None:
        # The parent ledger: the campaign attempt and campaign move in this transaction.
        _settle_attempt(
            connection,
            attempt_id,
            cents=cents,
            basis=basis,
            request_digest=settlement.request_digest,
            now=settlement.now,
            on_settled=settlement.on_settled,
        )
    evidence_digest = settlement.absence_evidence_digest or frame["outcome_evidence_digest"]
    release = None
    admitted = frame["admitted_attempt_id"]
    if admitted is not None and basis in RELEASE_BASES and final and evidence_digest:
        release = release_hold(
            connection,
            admitted_attempt_id=admitted,
            frame_id=frame_id,
            basis=basis,
            evidence_digest=evidence_digest,
            now=settlement.now,
        )
    receipt = frames.build_receipt(
        frame,
        cents=cents,
        basis=basis,
        final=final,
        request_digest=settlement.request_digest,
        evidence={
            **settlement.evidence,
            "absence_evidence_digest": settlement.absence_evidence_digest,
            "experiment_release": None
            if release is None
            else {"admitted_attempt_id": admitted, "released_cents": release["released_cents"]},
        },
        estimate_cents=settlement.estimate_cents,
        guardian_record=None
        if frame["campaign_attempt_id"] is None
        else frames.latest_guardian_record(connection, frame["campaign_attempt_id"]),
    )
    receipt_digest = canonical_digest(receipt)
    settlement_id = "frame_settlement_" + canonical_digest([frame_id, settlement.request_digest])
    connection.execute(
        """INSERT INTO execution_frame_settlements (frame_id, settlement_id, org_id,
        project_id, campaign_attempt_id, cents, basis, final, request_digest, receipt_digest,
        receipt_json, created_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)""",
        (
            frame_id,
            settlement_id,
            frame["org_id"],
            frame["project_id"],
            attempt_id,
            cents,
            basis,
            int(final),
            settlement.request_digest,
            receipt_digest,
            json.dumps(receipt, sort_keys=True, separators=(",", ":")),
            settlement.now,
        ),
    )
    frames.note_event(
        connection,
        frame,
        "frame.settled",
        {
            "settlement_id": settlement_id,
            "settled_cents": cents,
            "basis": basis,
            "final": final,
            "receipt_digest": receipt_digest,
            "experiment_release": release is not None,
        },
        actor=settlement.actor,
        now=settlement.now,
    )
    frame = frames.transition(
        connection,
        frame_id,
        settlement.tenant,
        to_state="closed",
        expected_revision=frame["revision"],
        trigger=f"settled:{basis}",
        actor=settlement.actor,
        now=settlement.now,
        evidence_digest=receipt_digest,
        fields={
            "settlement_id": settlement_id,
            "receipt_digest": receipt_digest,
            "closed_at": settlement.now,
        },
        event_type="frame.closed",
    )
    row = connection.execute(
        "SELECT * FROM execution_frame_settlements WHERE frame_id=?", (frame_id,)
    ).fetchone()
    return _stored_frame(frame, row, replayed=False)

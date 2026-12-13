"""A person's reconcile of an unknown Salad attempt as retryable infrastructure (ADR 0216).

The ordinary human grant reconcile (``POST /execution-grants/{id}/reconcile``) needs the caller
to name a settlement and always fails the attempt's stage permanently. This route is the other
option: the person asks only that the attempt be treated as an infrastructure failure. The
amount is never the caller's: it is the guardian's bound on the attempt (its hold), and the route
refuses unless control's own records show the guardian's frame closed and no output kept
(``salad_guardian_bound``). The grant is reconciled at that bound with the shared accounting
(ADR 0048) and one ``execution.grant_reconciled_retryable_infra`` event; the runner then settles
the attempt at it and retries the stage within ``retry.infra_retries`` (never a scientific
retry), or, with none left, fails that stage only.
"""

from __future__ import annotations

import json
import sqlite3
from decimal import Decimal, InvalidOperation
from typing import Any

from pydantic import ValidationError

from .campaign_infra_retry import RETRYABLE_RECONCILE_EVENT
from .execution import ExecutionStore, reconcile_grant_row
from .execution_models import ExecutionRequest, Revision
from .guardian_record_reader import validate_frame_record
from .route_state_lookup import ROUTE_LATEST_STATE_SQL
from .salad_control_evidence import CREATE_ACKNOWLEDGED, acknowledged_create
from .salad_guardian import HELD_REASONS
from .salad_guardian_bound import _final, guardian_bound_refusal, output_kept
from .salad_settled_absent import REFUSALS as SETTLED_ABSENT_REFUSALS
from .salad_settled_absent import (
    SETTLED_ABSENT_BASIS,
    frame_open,
    prior_absent_read,
    provider_read,
    settled_absent_refusal,
)
from .store import Conflict, StoreError, _connect, canonical_digest, utc_now

PATH = "/execution-grants/{grant_id}/reconcile-retryable-salad"

REFUSALS = {
    "no_unknown_attempt": "Only the grant of an unsettled, unknown Salad campaign attempt "
    "can be reconciled as retryable infrastructure.",
    "no_guardian_final": "No guardian final is recorded for this attempt; use the ordinary "
    "reconcile.",
    "guardian_final_unreadable": "The recorded guardian final cannot be read.",
    "guardian_frame_not_closed": "The guardian has not closed this frame (stopped, or "
    "reconciled by its provider-confirmed close).",
    "guardian_final_not_clean": "The guardian final records an orphan or a pending escalation.",
    "no_hold": "The attempt holds nothing to settle at.",
    "estimate_unreadable": "The guardian's cost estimate cannot be read.",
    "estimate_above_hold": "The guardian's estimate is above the hold; use the ordinary "
    "reconcile with the recorded charge.",
    "billed_above_hold": "The recorded bill is above the hold; use the ordinary reconcile.",
    "hold_above_grant": "The attempt's hold is above the grant's exposure.",
    "output_retained": "An output of this attempt was retained; it is not retried as "
    "infrastructure.",
    "output_collected": "An output of this attempt was collected; it is not retried as "
    "infrastructure.",
    "live_receipt_unreadable": "The attempt's live receipt cannot be read.",
    "allocation_uncertain": "The allocation was uncertain and the guardian never confirmed "
    "its close with the provider.",
    "guardian_unreadable": "Control could not read the guardian's own record of this frame; "
    "nothing was reconciled.",
    "absent_accrual_unproven": "The guardian reads the frame absent but its final shows accrued "
    "cost, an orphan or a pending escalation; nothing was reconciled.",
    "absent_fresh_final_unproven": "The guardian reads the frame absent, but its fresh final or "
    "control's records do not prove a closed, billing-free create of a cancelled campaign; "
    "nothing was reconciled.",
    "absent_fresh_final_unreadable": "The guardian reads the frame absent, but its fresh final "
    "cannot be read; nothing was reconciled.",
    "absent_fresh_final_moved": "The guardian's frame record changed while its fresh final was "
    "read; nothing was reconciled.",
    "guardian_frame_open": "Control's own read of the guardian record shows the frame still "
    "open; nothing was reconciled.",
    # ADR 0233: the guardian reads the frame absent, but control's own records name a provider
    # group, allocation or machine for the attempt, its operations or its routes.
    CREATE_ACKNOWLEDGED: "The guardian reads the frame absent, but control's own records show a "
    "provider resource for this attempt; nothing was reconciled.",
    # ADR 0294: an ended run whose group is gone and whose guardian final is settled.
    **SETTLED_ABSENT_REFUSALS,
}
# Guardian record verdicts that mean the frame is closed (control's own read, ADR 0041 s7.1).
_CLOSED_VERDICTS = frozenset({"stopped", "reconciled"})
# q-2768/q-2767: the guardian's own "absent" verdict (a frame it never reserved: no create was
# ever acknowledged) is also closed, and settles at 0 only with no output and no accrued cost.
_ABSENT_VERDICT = "absent"
# ADR 0294: the 0-cent absent refusals the settled-absent path (at the hold, never 0) may lift.
_SETTLED_ABSENT_ENTRY = frozenset({"absent_accrual_unproven", CREATE_ACKNOWLEDGED})
# The settlement basis of an absent attempt settled at its hold on the guardian's fresh final.
FRESH_FINAL_BASIS = "guardian_absent_fresh_final_bound"
# Fresh-final reasons that prove absence by the guardian's own reads (never an operator's).
_FRESH_ABSENT_REASONS = frozenset(
    {"lost_create_absent", "create_rejected_absent", "never_ready_absent"}
)


def hold_floor(guardian_final_json: str | None) -> bool:
    """ADR 0238 (sent-create rule): True when the recorded guardian final carries the
    never-0-cent marker (an operator's partial-list lost-create attestation after a ``ready``, or
    ADR 0288's guardian-held close of an unconfirmed frame past its deadline).
    Such an attempt is settled at its hold or refused, never at 0 cents, whatever verdict the
    guardian record reads. An unreadable final is not proof of the marker; it is refused on the
    paths that read it."""
    try:
        final = json.loads(guardian_final_json or "null")
    except ValueError:
        return False
    return type(final) is dict and final.get("reason") in HELD_REASONS


def _guardian_reader() -> Any:
    """Control's own read-only guardian client, the one the Salad provider holds; None when
    this process has none (then the route refuses: fail closed)."""
    from .campaign_providers import get_provider

    try:
        return getattr(get_provider("salad"), "guardian_reader", None)
    except KeyError:
        return None


def guardian_read(reader: Any, reservation: str) -> tuple[str | None, dict[str, Any] | None]:
    """``(refusal, record)`` from control's own read of the guardian's frame record: None and
    the record when it reads closed; otherwise the closed refusal code (fail closed)."""
    if reader is None:
        return "guardian_unreadable", None
    try:
        record = validate_frame_record(reader.read(reservation), reservation)
    except Exception:  # noqa: BLE001 - an unreachable guardian refuses, never passes
        record = None
    if record is None:
        return "guardian_unreadable", None
    if record["verdict"] not in _CLOSED_VERDICTS | {_ABSENT_VERDICT}:
        return "guardian_frame_open", None
    return None, record


class ReconcileRetryableSalad(ExecutionRequest):
    """Only the revision: the settlement is the guardian's bound, never the caller's."""

    expected_revision: Revision
    # ADR 0294: judge only; report what would happen and change nothing.
    dry_run: bool = False


def retryable_refusal(
    connection: sqlite3.Connection, grant_id: str, *, absent: bool = False
) -> tuple[str | None, dict[str, Any] | None, int]:
    """``(refusal, attempt, bound)``: ``refusal`` is None when the grant may be reconciled as
    retryable infrastructure at ``bound`` cents (0 for an ``absent`` guardian verdict). A pure
    read."""
    found = connection.execute(
        """SELECT a.*, sa.guardian_final_json, sa.live_receipt_json,
        sa.manifest_id AS salad_manifest_id FROM campaign_stage_attempts a
        JOIN campaign_salad_attempts sa ON sa.attempt_id = a.id
        WHERE a.grant_id=? AND a.status='unknown' AND a.settled_cents IS NULL""",
        (grant_id,),
    ).fetchall()
    if len(found) != 1:
        return "no_unknown_attempt", None, 0
    attempt = dict(found[0])
    row = {
        "guardian_final_json": attempt["guardian_final_json"],
        "live_receipt_json": attempt["live_receipt_json"],
        "manifest_id": attempt["salad_manifest_id"],
    }
    # A person's route: an operator-attested guardian reconcile closes the frame too.
    # ADR 0238: an attempt carrying the never-0-cent marker never takes the 0-cent path; it
    # settles at its hold through the bound checks (``no_hold`` refuses a 0 hold) or is refused.
    if absent and not hold_floor(attempt["guardian_final_json"]):
        return absent_refusal(connection, attempt, row), attempt, 0
    refusal = guardian_bound_refusal(attempt, row, attested=True) or output_kept(
        connection, attempt, row
    )
    bound = int(attempt.get("hold_cents") or 0)
    if refusal is None and bound < 1:
        refusal = "no_hold"
    return refusal, attempt, bound


def absent_refusal(
    connection: sqlite3.Connection, attempt: dict[str, Any], row: dict[str, Any]
) -> str | None:
    """None when an ``absent`` guardian verdict may settle the attempt at 0: no output was kept
    or collected, and the recorded guardian final (if any) shows no accrued cost, orphan or
    pending escalation and is not an open frame, and control's own records name no provider
    group, allocation or machine for the attempt, its operations or its routes (ADR 0233,
    ``salad_control_evidence``), whether or not a final is stored. Fail closed otherwise."""
    kept = output_kept(connection, attempt, row)
    if kept is not None:
        return kept
    acknowledged = acknowledged_create(connection, attempt["id"])
    if acknowledged is not None:
        return acknowledged
    if row.get("guardian_final_json") is None:
        return None
    final, code = _final(row)
    if final is None:
        return code
    try:
        accrued = (
            final.estimated_exposure_cents is not None
            and Decimal(final.estimated_exposure_cents) != 0
        )
    except InvalidOperation:
        return "absent_accrual_unproven"
    if (
        accrued
        or final.actual_billed_cost_cents not in (None, 0)
        or final.orphan
        or final.escalation_pending
        or final.status in ("armed", "unknown")
    ):
        return "absent_accrual_unproven"
    return None


def _stored_final_stale_only(row: dict[str, Any]) -> bool:
    """True when the stored guardian final is readable, was captured while the frame was still
    ``armed`` or ``unknown``, and shows no accrual, bill, orphan or pending escalation: the one
    reason ``absent_refusal`` may refuse that a fresh guardian final can settle."""
    final, _ = _final(row)
    if final is None or final.status not in ("armed", "unknown"):
        return False
    try:
        accrued = (
            final.estimated_exposure_cents is not None
            and Decimal(final.estimated_exposure_cents) != 0
        )
    except InvalidOperation:
        return False
    return not (
        accrued
        or final.actual_billed_cost_cents not in (None, 0)
        or final.orphan
        or final.escalation_pending
    )


def _route_effect_actions(connection: sqlite3.Connection, route_id: Any) -> list[str] | None:
    """The actions of the route's latest recorded state effects; None when unreadable."""
    if route_id is None:
        return None
    found = connection.execute(ROUTE_LATEST_STATE_SQL, (route_id,)).fetchone()
    if found is None:
        return []
    try:
        state = json.loads(found["payload_json"])
        effects = state["effects"]
        if type(effects) is not list or state.get("effects_collapsed"):
            return None
        return [str(effect["action"]) for effect in effects]
    except (TypeError, ValueError, KeyError):
        return None


def absent_fresh_bound_refusal(
    *,
    campaign_status: str | None,
    floor: bool,
    kept: str | None,
    acknowledged: str | None,
    effects: list[str] | None,
    fresh: dict[str, Any] | None,
    hold: int,
    grant_max_cents: int,
) -> str | None:
    """None when an ``absent`` attempt whose stored final is stale may settle at its hold on the
    guardian's fresh final (ADR 0233 addendum 2); otherwise a closed refusal code. Pure.

    All must hold: a cancelled campaign, no never-0-cent marker, no output kept, no provider
    resource in control's records, exactly one ``create`` effect on the route, a fresh final that is
    ``reconciled`` for a guardian-proved absent reason with no orphan, escalation, uncertain
    allocation, estimate or bill, and a hold of at least 1 cent within the grant's exposure."""
    if kept is not None:
        return kept
    if acknowledged is not None:
        return acknowledged
    if fresh is None:
        return "absent_fresh_final_unreadable"
    if (
        campaign_status != "cancelled"
        or floor
        or effects != ["create"]
        or fresh.get("status") != "reconciled"
        or fresh.get("reason") not in _FRESH_ABSENT_REASONS
        or fresh.get("orphan") is not False
        or fresh.get("escalation_pending") is not False
        or fresh.get("allocation_uncertain") is not False
    ):
        return "absent_fresh_final_unproven"
    try:
        estimate = fresh.get("estimated_exposure_cents")
        if estimate is not None and Decimal(estimate) != 0:
            return "absent_fresh_final_unproven"
    except (InvalidOperation, TypeError):
        return "absent_fresh_final_unproven"
    billed = fresh.get("actual_billed_cost_cents")
    if billed is not None and not (type(billed) is int and billed == 0):
        return "absent_fresh_final_unproven"
    if hold < 1:
        return "no_hold"
    if hold > grant_max_cents:
        return "hold_above_grant"
    return None


class SaladRetryableReconcileStore(ExecutionStore):
    def reconcile_retryable(
        self,
        principal: dict[str, Any],
        grant_id: str,
        key: str,
        digest: str,
        payload: dict[str, Any],
    ) -> tuple[int, dict[str, Any]]:
        try:
            payload = ReconcileRetryableSalad.model_validate(payload).model_dump(mode="json")
        except ValidationError:
            raise StoreError("Invalid retryable Salad reconcile request.") from None
        path = PATH.format(grant_id=grant_id)
        # ADR 0216 item 3 (review F2): control's own read of the guardian record, before the
        # write transaction (a network read never holds the database). The person's request and
        # an operator's attestation never replace it.
        reservation = self._reservation(grant_id)
        read_refusal, record = (
            ("no_unknown_attempt", None)
            if reservation is None
            else guardian_read(_guardian_reader(), reservation)
        )

        fresh = self._fresh_final(grant_id, reservation, record)
        provider = self._provider_absence(grant_id, reservation, record, fresh)

        def command(
            connection: sqlite3.Connection, actor: dict[str, Any]
        ) -> tuple[int, dict[str, Any]]:
            self._require_human(actor)
            grant = self._grant(connection, actor, grant_id)
            if grant["revision"] != payload["expected_revision"]:
                raise Conflict("Execution grant revision is no longer current.")
            if grant["status"] not in ("active", "cancel_requested"):
                raise Conflict("Only an unresolved grant can be reconciled.")
            absent = record is not None and record["verdict"] == _ABSENT_VERDICT
            refusal, attempt, bound = retryable_refusal(connection, grant_id, absent=absent)
            if attempt is not None and hold_floor(attempt["guardian_final_json"]):
                absent = False  # ADR 0238: settled at the hold (or refused), never 0
            fresh_basis = False
            if (
                refusal == "absent_accrual_unproven"
                and absent
                and attempt is not None
                and fresh is not None
                and _stored_final_stale_only(
                    {"guardian_final_json": attempt["guardian_final_json"]}
                )
            ):
                refusal = fresh["refusal"] or self._fresh_bound_refusal(
                    connection, grant, attempt, fresh
                )
                if refusal is None:
                    fresh_basis = True
                    bound = int(attempt.get("hold_cents") or 0)
            settled_basis = False
            if (
                refusal in _SETTLED_ABSENT_ENTRY
                and absent
                and not fresh_basis
                and attempt is not None
                and provider is not None
            ):
                settled = self._settled_absent_refusal(
                    connection, actor, grant, attempt, provider, entry=refusal
                )
                if settled is None:
                    settled_basis = True
                    bound = int(attempt.get("hold_cents") or 0)
                    refusal = None
                elif settled != "campaign_not_terminal":
                    refusal = settled
            if refusal is None and bound > int(grant["max_exposure_cents"]):
                refusal = "hold_above_grant"
            if refusal is None and (
                read_refusal is not None or self._reservation(grant_id, connection) != reservation
            ):
                refusal = read_refusal or "guardian_unreadable"
            if payload.get("dry_run"):
                code = refusal or ("no_unknown_attempt" if attempt is None else None)
                return 200, {
                    "dry_run": True,
                    "grant_id": grant_id,
                    "would_reconcile": code is None,
                    "refusal": code,
                    "message": None if code is None else REFUSALS[code],
                    "settlement_cents": None if code is not None else bound,
                    "settlement_basis": None
                    if code is not None
                    else self._basis(fresh_basis, settled_basis, absent),
                    "provider_read": provider,
                }
            if refusal is not None or attempt is None:
                raise Conflict(REFUSALS[refusal or "no_unknown_attempt"])
            limits = self._limit(connection, actor, grant["project_id"])
            now = utc_now()
            if (
                reconcile_grant_row(
                    connection, grant, settlement_cents=bound, principal_id=actor["id"], now=now
                )
                is None
            ):
                raise Conflict("Execution reservation ledger is inconsistent; authority held.")
            final = json.loads(attempt["guardian_final_json"] or "{}")
            next_revision = grant["revision"] + 1
            updated = dict(grant)
            updated.update(
                status="reconciled",
                revision=next_revision,
                updated_at=now,
                reconciled_at=now,
                reconciled_by_principal_id=actor["id"],
                settlement_cents=bound,
            )
            self._event(
                connection,
                actor,
                grant["project_id"],
                grant["task_id"],
                RETRYABLE_RECONCILE_EVENT,
                next_revision,
                {
                    "grant_id": grant_id,
                    "campaign_id": attempt["campaign_id"],
                    "stage_key": attempt["stage_key"],
                    "attempt": attempt["attempt"],
                    "attempt_id": attempt["id"],
                    "settlement_cents": bound,
                    "settlement_basis": self._basis(fresh_basis, settled_basis, absent),
                    "settlement_supplied_by_caller": False,
                    "currency": limits["currency"],
                    "termination_evidence": {
                        "guardian_status": final.get("status"),
                        "guardian_reason": str(final.get("reason") or "")[:80],
                    },
                    "output_kept": False,
                    "guardian_read": {
                        "verdict": None if record is None else record["verdict"],
                        "record_digest": None if record is None else record["record_digest"],
                        "sequence": None if record is None else record["sequence"],
                    },
                    "operational_only": True,
                    **(self._fresh_evidence(final, fresh) if fresh_basis and fresh else {}),
                    **(
                        {
                            "provider_absence": provider,
                            "guardian_final_estimate_cents": final.get("estimated_exposure_cents"),
                            "guardian_final_billed_cents": final.get("actual_billed_cost_cents"),
                        }
                        if settled_basis
                        else {}
                    ),
                },
            )
            return 200, self._grant_response(connection, updated)

        return self._mutate(principal, key, "POST", path, digest, command)

    @staticmethod
    def _basis(fresh_basis: bool, settled_basis: bool, absent: bool) -> str:
        if fresh_basis:
            return FRESH_FINAL_BASIS
        if settled_basis:
            return SETTLED_ABSENT_BASIS
        return "guardian_absent_zero" if absent else "guardian_bound"

    def _provider_absence(
        self,
        grant_id: str,
        reservation: str | None,
        record: dict[str, Any] | None,
        fresh: dict[str, Any] | None,
    ) -> dict[str, Any] | None:
        """ADR 0294, before the write transaction: control's fresh provider read of the group,
        only when the guardian reads absent, the 0-cent path refuses on accrued cost and the
        stale-final path does not apply. None when no read applies."""
        if (
            reservation is None
            or record is None
            or record["verdict"] != _ABSENT_VERDICT
            or fresh is not None
        ):
            return None
        connection = _connect(self.database_path)
        try:
            refusal, attempt, _ = retryable_refusal(connection, grant_id, absent=True)
        finally:
            connection.close()
        if refusal not in _SETTLED_ABSENT_ENTRY or attempt is None:
            return None
        return provider_read(reservation)

    def _settled_absent_refusal(
        self,
        connection: sqlite3.Connection,
        actor: dict[str, Any],
        grant: dict[str, Any],
        attempt: dict[str, Any],
        provider: dict[str, Any],
        *,
        entry: str | None,
    ) -> str | None:
        """The in-transaction half of ADR 0294's settled-absent path (``settled_absent_refusal``),
        read from control's own records in the write transaction. ``entry`` is the 0-cent
        refusal being lifted: after ``create_acknowledged`` (control's records show a provider
        resource ran) only the guardian's own close bounds it, never an operator's attested
        reconcile."""
        from datetime import UTC, datetime

        row = {
            "guardian_final_json": attempt["guardian_final_json"],
            "live_receipt_json": attempt["live_receipt_json"],
            "manifest_id": attempt["salad_manifest_id"],
        }
        campaign = connection.execute(
            "SELECT status FROM campaigns WHERE id=? AND project_id=?",
            (attempt["campaign_id"], grant["project_id"]),
        ).fetchone()
        refusal = settled_absent_refusal(
            campaign_status=None if campaign is None else campaign["status"],
            bound_refusal=guardian_bound_refusal(
                attempt, row, attested=entry != CREATE_ACKNOWLEDGED
            ),
            kept=output_kept(connection, attempt, row),
            open_frame=frame_open(connection, attempt["id"]),
            fresh_outcome=provider.get("outcome"),
            prior_read_at=prior_absent_read(
                connection, actor["org_id"], attempt["id"], datetime.now(UTC)
            ),
        )
        if refusal is None and int(attempt.get("hold_cents") or 0) > int(
            grant["max_exposure_cents"]
        ):
            return "hold_above_grant"
        return refusal

    def _fresh_final(
        self, grant_id: str, reservation: str | None, record: dict[str, Any] | None
    ) -> dict[str, Any] | None:
        """Before the write transaction: when the guardian reads absent and the only thing that
        refuses the 0-cent path is a stale stored final, the guardian's fresh final and a second
        read of its frame record (read-only calls; a network read never holds the database).
        ``{"final", "record", "refusal"}``, or None when no fresh read applies."""
        if reservation is None or record is None or record["verdict"] != _ABSENT_VERDICT:
            return None
        connection = _connect(self.database_path)
        try:
            refusal, attempt, _ = retryable_refusal(connection, grant_id, absent=True)
        finally:
            connection.close()
        if (
            refusal != "absent_accrual_unproven"
            or attempt is None
            or hold_floor(attempt["guardian_final_json"])
            or not _stored_final_stale_only({"guardian_final_json": attempt["guardian_final_json"]})
        ):
            return None
        reader = _guardian_reader()
        try:
            final = reader.read_final(reservation)  # type: ignore[union-attr]
        except Exception:  # noqa: BLE001 - an unreachable guardian refuses
            final = None
        if final is not None:
            # the reader already projects the final as the executor records it; anything that
            # is not exactly that shape is unreadable, not merely unproven
            from .campaign_store import _GuardianFinal

            try:
                _GuardianFinal.model_validate(final)
            except ValidationError:
                final = None
        second_refusal, second = guardian_read(reader, reservation)
        code: str | None = None
        if type(final) is not dict or second_refusal is not None or second is None:
            code = "absent_fresh_final_unreadable"
        elif (
            second["verdict"] != _ABSENT_VERDICT
            or second["sequence"] != record["sequence"]
            or second["record_digest"] != record["record_digest"]
        ):
            code = "absent_fresh_final_moved"
        return {"final": final if type(final) is dict else None, "record": second, "refusal": code}

    def _fresh_bound_refusal(
        self,
        connection: sqlite3.Connection,
        grant: dict[str, Any],
        attempt: dict[str, Any],
        fresh: dict[str, Any],
    ) -> str | None:
        """The in-transaction half of the fresh-final settlement: control's own records, read
        in the write transaction, judged with ``absent_fresh_bound_refusal``."""
        row = {
            "guardian_final_json": attempt["guardian_final_json"],
            "live_receipt_json": attempt["live_receipt_json"],
            "manifest_id": attempt["salad_manifest_id"],
        }
        campaign = connection.execute(
            "SELECT status FROM campaigns WHERE id=? AND project_id=?",
            (attempt["campaign_id"], grant["project_id"]),
        ).fetchone()
        route = connection.execute(
            "SELECT route_id FROM campaign_salad_attempts WHERE attempt_id=?", (attempt["id"],)
        ).fetchone()
        return absent_fresh_bound_refusal(
            campaign_status=None if campaign is None else campaign["status"],
            floor=hold_floor(attempt["guardian_final_json"]),
            kept=output_kept(connection, attempt, row),
            acknowledged=acknowledged_create(connection, attempt["id"]),
            effects=_route_effect_actions(connection, None if route is None else route["route_id"]),
            fresh=fresh["final"],
            hold=int(attempt.get("hold_cents") or 0),
            grant_max_cents=int(grant["max_exposure_cents"]),
        )

    @staticmethod
    def _fresh_evidence(stored: dict[str, Any], fresh: dict[str, Any]) -> dict[str, Any]:
        final = fresh["final"]
        record = fresh["record"]
        return {
            "stored_final": {"status": stored.get("status"), "reason": stored.get("reason")},
            "fresh_final": {
                "status": final.get("status"),
                "reason": final.get("reason"),
                "estimated_exposure_cents": final.get("estimated_exposure_cents"),
                "digest": canonical_digest(final),
            },
            "fresh_read": {
                "sequence": record["sequence"],
                "record_digest": record["record_digest"],
            },
        }

    def _reservation(
        self, grant_id: str, connection: sqlite3.Connection | None = None
    ) -> str | None:
        """The guardian reservation of the grant's one unknown Salad attempt (its route and
        proposal digest), or None."""
        own = connection is None
        connection = connection or _connect(self.database_path)
        try:
            rows = connection.execute(
                """SELECT sa.route_id, sa.proposal_digest FROM campaign_stage_attempts a
                JOIN campaign_salad_attempts sa ON sa.attempt_id = a.id
                WHERE a.grant_id=? AND a.status='unknown' AND a.settled_cents IS NULL""",
                (grant_id,),
            ).fetchall()
        finally:
            if own:
                connection.close()
        if len(rows) != 1 or rows[0]["route_id"] is None or rows[0]["proposal_digest"] is None:
            return None
        return canonical_digest([rows[0]["route_id"], rows[0]["proposal_digest"]])

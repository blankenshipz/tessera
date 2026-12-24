"""Operator route: the Salad provider's read of one campaign attempt's container group.

``POST /campaign-attempts/{attempt_id}/salad-group-state`` (owner) looks up the attempt in the
caller's organization, derives its guardian reservation from control's own records (the route
and its proposal digest), and asks the one guardian that holds that reservation for its
read-only ``group_state`` answer (``salad_group_state``): ``exists`` / ``stopped`` / ``absent``
/ ``unreadable``, the instance count, the last provider status, the read time and which
identity was used (the recorded group id, or the deterministic group name when the frame was
never bound: ``group_identity_unrecorded``). Control never holds the provider credential; the
guardian makes the provider GETs under its own read budget.

It changes no state: no grant, attempt, frame or hold moves. Every call, including refusals,
leaves one receipt, a ``salad.provider_group_state_read`` operator audit event (no secret, no
provider body). The guardian read happens before the write transaction (a network read never
holds the database); the attempt is looked up again with the live principal in the same
transaction as the receipt, so tenant scope is checked at both data access and write.
"""

from __future__ import annotations

import sqlite3
from typing import Annotated, Any

from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse

from .api import idempotency_key, principal
from .store import NotFound, Store, _connect, canonical_digest

PATH = "/campaign-attempts/{attempt_id}/salad-group-state"
EVENT = "salad.provider_group_state_read"
# Closed refusal codes (no guardian answer was given for the attempt's group).
REFUSALS = {
    "attempt_not_found": "No campaign attempt with this id in your organization.",
    "not_salad_attempt": "This attempt is not a Salad attempt.",
    "reservation_unrecorded": "Control recorded no guardian route for this attempt (no route "
    "was proposed), so no guardian holds a frame for it.",
    "guardian_unconfigured": "This control process has no guardian reader.",
    "guardian_unavailable": "The guardian did not answer.",
    "guardian_owner_unresolved": "No single guardian holds this attempt's reservation (or one "
    "did not answer).",
    "reservation_not_held": "The guardian does not hold this attempt's reservation.",
    "guardian_refused": "The guardian refused the read.",
    "group_state_rate_limited": "The guardian allows one group-state read every few seconds; "
    "retry shortly.",
}
_REFUSAL_STATUS = {"attempt_not_found": 404}
_GUARDIAN_CODES = {"reservation_missing": "reservation_not_held"}
_PASSED_CODES = frozenset({"group_state_rate_limited", "guardian_owner_unresolved"})


def _guardian_reader() -> Any:
    from .salad_retryable_reconcile import _guardian_reader as reader

    return reader()


def _attempt(
    connection: sqlite3.Connection, actor: dict[str, Any], attempt_id: str
) -> dict[str, Any] | None:
    """The attempt and its Salad route record in the actor's organization (and project scope),
    or None. A pure read."""
    row = connection.execute(
        """SELECT a.id, a.campaign_id, a.stage_key, a.attempt, a.status, c.project_id,
        sa.attempt_id AS salad_attempt, sa.route_id, sa.proposal_digest
        FROM campaign_stage_attempts a JOIN campaigns c ON c.id = a.campaign_id
        JOIN projects p ON p.id = c.project_id
        LEFT JOIN campaign_salad_attempts sa ON sa.attempt_id = a.id
        WHERE a.id = ? AND p.org_id = ?""",
        (attempt_id, actor["org_id"]),
    ).fetchone()
    if row is None:
        return None
    try:
        Store._project(connection, actor, row["project_id"])
    except NotFound:
        return None
    return dict(row)


def _reservation(found: dict[str, Any] | None) -> tuple[str | None, str | None]:
    """``(refusal, reservation)`` from control's own records."""
    if found is None:
        return "attempt_not_found", None
    if found["salad_attempt"] is None:
        return "not_salad_attempt", None
    if found["route_id"] is None or found["proposal_digest"] is None:
        return "reservation_unrecorded", None
    return None, canonical_digest([found["route_id"], found["proposal_digest"]])


def _ask_guardian(reservation: str) -> tuple[str | None, dict[str, Any] | None, str | None]:
    """``(refusal, reply, guardian_code)`` from the guardian's ``group_state`` answer."""
    reader = _guardian_reader()
    ask = getattr(reader, "group_state", None)
    if reader is None or not callable(ask):
        return "guardian_unconfigured", None, None
    try:
        answer = ask(reservation)
    except Exception:  # noqa: BLE001 - the reader never raises; be safe anyway
        answer = {"outcome": "unavailable", "code": None}
    outcome = answer.get("outcome") if type(answer) is dict else None
    code = answer.get("code") if type(answer) is dict else None
    if outcome == "answered":
        return None, answer["reply"], None
    if outcome == "malformed":
        # The guardian answered but not in the closed shape: an unreadable read, not a refusal.
        return None, None, "guardian_reply_malformed"
    if code in _GUARDIAN_CODES:
        return _GUARDIAN_CODES[code], None, code
    if code in _PASSED_CODES:
        return code, None, code
    if outcome == "refused":
        return "guardian_refused", None, code
    return "guardian_unavailable", None, code


class SaladGroupStateStore(Store):
    def read_group_state(
        self, principal: dict[str, Any], attempt_id: str, key: str
    ) -> tuple[int, dict[str, Any]]:
        attempt_id = attempt_id[:200]
        connection = _connect(self.database_path)
        try:
            actor = self._live_principal(connection, principal)
            refusal, reservation = _reservation(_attempt(connection, actor, attempt_id))
        finally:
            connection.close()
        reply: dict[str, Any] | None = None
        guardian_code: str | None = None
        if refusal is None and reservation is not None:
            refusal, reply, guardian_code = _ask_guardian(reservation)
        path = PATH.format(attempt_id=attempt_id)

        def command(connection: sqlite3.Connection, live: dict[str, Any]) -> tuple[int, dict]:
            # Tenant scope again, in the receipt's own transaction.
            found = _attempt(connection, live, attempt_id)
            again, current = _reservation(found)
            final = refusal
            if again is not None or current != reservation:
                final, answer = again or "attempt_not_found", None
            else:
                answer = reply
            body = _response(attempt_id, found, reservation, final, answer, guardian_code)
            self._audit(
                connection,
                live,
                EVENT,
                "denied" if final is not None else "allowed",
                {k: v for k, v in body.items() if k != "message"},
                project_id=found["project_id"] if found else None,
            )
            if final is None:
                return 200, body
            return _REFUSAL_STATUS.get(final, 409), body

        return self._mutate(principal, key, "POST", path, canonical_digest({}), command)


def _response(
    attempt_id: str,
    found: dict[str, Any] | None,
    reservation: str | None,
    refusal: str | None,
    reply: dict[str, Any] | None,
    guardian_code: str | None,
) -> dict[str, Any]:
    body: dict[str, Any] = {
        "attempt_id": attempt_id,
        "campaign_id": found["campaign_id"] if found else None,
        "stage_key": found["stage_key"] if found else None,
        "attempt": found["attempt"] if found else None,
        "attempt_status": found["status"] if found else None,
        "reservation": reservation,
        "refusal": refusal,
        "guardian_code": guardian_code,
    }
    if refusal is not None:
        return {**body, "outcome": "refused", "message": REFUSALS[refusal]}
    if reply is None:
        # The guardian answered outside its closed shape: fail closed.
        return {
            **body,
            "outcome": "unreadable",
            "identity_used": None,
            "group_identity_unrecorded": None,
            "provider_id": None,
            "group_name": None,
            "instance_count": None,
            "instance_counts_complete": None,
            "provider_status": None,
            "read_at": None,
            "provider_reads": None,
            "detail": guardian_code,
            "group_label": None,
        }
    return {
        **body,
        "outcome": reply["outcome"],
        "identity_used": reply["identity_used"],
        "group_identity_unrecorded": not reply["identity_recorded"],
        "provider_id": reply["provider_id"],
        "group_name": reply["group_name"],
        "instance_count": reply["instance_count"],
        "instance_counts_complete": reply["instance_counts_complete"],
        "provider_status": reply["provider_status"],
        "read_at": reply["read_at"],
        "provider_reads": reply["provider_reads"],
        "detail": reply["detail"],
        "group_label": reply["group_label"],
    }


router = APIRouter()
Actor = Annotated[dict[str, Any], Depends(principal)]
Key = Annotated[str, Depends(idempotency_key)]


def group_states(request: Request) -> SaladGroupStateStore:
    return request.app.state.salad_group_state


GroupStates = Annotated[SaladGroupStateStore, Depends(group_states)]


@router.post(PATH)
def salad_group_state(attempt_id: str, actor: Actor, key: Key, store: GroupStates) -> JSONResponse:
    status, content = store.read_group_state(actor, attempt_id, key)
    if content.get("refusal") is not None:
        content = {**content, "detail": content["message"]}  # the API-wide refusal field
    return JSONResponse(status_code=status, content=content)
